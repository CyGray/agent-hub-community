package tools

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"

	"agent-hub/internal/gitview"
	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

const maxInsightText = 4_000

func boundInsight(s string, limit int) string {
	if len(s) <= limit {
		return s
	}
	return s[:limit] + "\n[truncated]"
}

func cleanPromptLine(s string, limit int) string {
	if s == "" {
		return ""
	}
	flat := strings.Join(strings.Fields(s), " ")
	runes := []rune(flat)
	if len(runes) <= limit {
		return flat
	}
	return string(runes[:limit]) + "…"
}

func utcNowISO() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05Z")
}

func ageDaysFromISO(s string) any {
	if s == "" {
		return nil
	}
	t, err := time.Parse(time.RFC3339Nano, s)
	if err != nil {
		t, err = time.Parse(time.RFC3339, s)
	}
	if err != nil {
		return nil
	}
	d := time.Since(t).Hours() / 24.0
	return float64(int(d*10+0.5)) / 10.0
}

func (e *Executor) getProfile(_ map[string]any, ident Identity) (map[string]any, error) {
	return map[string]any{
		"id":       ident.UID,
		"email":    ident.Email,
		"nickname": "Agent Hub",
	}, nil
}

func (e *Executor) listProjects(ctx context.Context, _ map[string]any) (map[string]any, error) {
	projects, err := e.store.ListProjects(ctx, false)
	if err != nil {
		return nil, err
	}
	out := make([]map[string]any, 0, len(projects))
	for _, p := range projects {
		var dbBranch any
		if p.DefaultBranch != nil {
			dbBranch = *p.DefaultBranch
		}
		out = append(out, map[string]any{
			"id":             p.ID,
			"name":           p.Name,
			"path":           p.Path,
			"default_branch": dbBranch,
			"created_at":     p.CreatedAt,
		})
	}
	return map[string]any{"projects": out}, nil
}

func (e *Executor) listConversations(ctx context.Context, args map[string]any) (map[string]any, error) {
	limit, err := clampInt(args["limit"], 30, 1, 100)
	if err != nil {
		return nil, err
	}
	archived, _, err := optBool(args, "archived")
	if err != nil {
		return nil, err
	}
	needsAttn, _, err := optBool(args, "needs_attention")
	if err != nil {
		return nil, err
	}
	items, total, err := e.store.ListConversations(ctx, store.ListConversationsOpts{
		ProjectID:      optString(args, "project_id"),
		Archived:       archived,
		NeedsAttention: needsAttn,
		Query:          optString(args, "query"),
		Limit:          limit,
	})
	if err != nil {
		return nil, err
	}
	if items == nil {
		items = []map[string]any{}
	}
	return map[string]any{"conversations": items, "total": total}, nil
}

func (e *Executor) getConversation(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	detail, err := e.store.GetConversation(ctx, tid)
	if err != nil {
		if errors.Is(err, store.ErrNotFound) {
			return nil, &ToolError{Message: "Conversation not found: " + tid, Status: http.StatusNotFound}
		}
		return nil, err
	}
	return detail.Compact, nil
}

func (e *Executor) getMessages(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 20, 1, 100)
	if err != nil {
		return nil, err
	}
	var beforePtr, afterPtr *int64
	if rawB, exists := args["before"]; exists && rawB != nil {
		v, berr := parseStrictInt(rawB, "before must be an integer")
		if berr != nil {
			return nil, berr
		}
		bv := int64(v)
		beforePtr = &bv
	}
	if rawA, exists := args["after"]; exists && rawA != nil {
		v, aerr := parseStrictInt(rawA, "after must be an integer")
		if aerr != nil {
			return nil, aerr
		}
		av := int64(v)
		afterPtr = &av
	}
	if beforePtr != nil && afterPtr != nil {
		return nil, &ToolError{Message: "Choose before or after, not both", Status: http.StatusBadRequest}
	}
	page, err := e.store.GetMessages(ctx, store.GetMessagesOpts{
		TaskID: tid, Before: beforePtr, After: afterPtr, Limit: limit,
	})
	if err != nil {
		if errors.Is(err, store.ErrNotFound) {
			return nil, &ToolError{Message: "Conversation not found: " + tid, Status: http.StatusNotFound}
		}
		return nil, err
	}
	return map[string]any{
		"messages": page.Messages,
		"has_more": page.HasMore,
		"before":   page.Before,
		"cursor":   page.Cursor,
	}, nil
}

func (e *Executor) searchConversations(ctx context.Context, args map[string]any) (map[string]any, error) {
	q, err := requiredString(args["query"], "query", 256)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 20, 1, 50)
	if err != nil {
		return nil, err
	}
	hits, err := e.store.SearchConversations(ctx, q, optString(args, "project_id"), limit)
	if err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusBadRequest}
	}
	if hits == nil {
		hits = []map[string]any{}
	}
	return map[string]any{"results": hits, "query": q}, nil
}

func (e *Executor) getHubOverview(ctx context.Context, args map[string]any) (map[string]any, error) {
	incAttn, _, err := optBool(args, "include_attention")
	if err != nil {
		return nil, err
	}
	counts, tasks, err := e.store.HubOverviewData(ctx)
	if err != nil {
		return nil, err
	}
	projNames := make(map[string]string)
	if projs, perr := e.store.ListProjects(ctx, false); perr == nil {
		for _, p := range projs {
			projNames[p.ID] = p.Name
		}
	}

	runtimes := make(map[string]int)
	projAct := make(map[string]int)
	active := make([]map[string]any, 0)
	recentTasks := make([]map[string]any, 0, min(10, len(tasks)))
	for _, t := range tasks {
		if len(recentTasks) < 10 {
			recentTasks = append(recentTasks, map[string]any{
				"id":         t.ID,
				"title":      t.Title,
				"agent":      t.Agent,
				"status":     t.Status,
				"project_id": t.ProjectID,
				"updated_at": firstTaskTime(t),
			})
		}
		if t.ArchivedAt != nil && *t.ArchivedAt != "" {
			continue
		}
		ag := t.Agent
		if ag == "" {
			ag = "unknown"
		}
		runtimes[ag]++
		pn := projNames[t.ProjectID]
		if pn == "" {
			pn = t.ProjectID
		}
		if pn == "" {
			pn = "unknown"
		}
		projAct[pn]++
		if isActiveTaskStatus(t.Status) && !incAttn {
			active = append(active, map[string]any{
				"id":              t.ID,
				"title":           boundInsight(t.Title, 120),
				"project_name":    pn,
				"agent":           ag,
				"model":           strPtrOrNilAny(t.Model),
				"status":          t.Status,
				"activity_status": nil,
				"session_name":    nil,
				"updated_at":      firstTaskTime(t),
				"read_only":       t.ReadOnly,
			})
		}
	}

	var attention map[string]any
	if incAttn {
		convs, _, cerr := e.store.ListConversations(ctx, store.ListConversationsOpts{Limit: 100})
		if cerr == nil {
			qWait, revReq := 0, 0
			active = active[:0]
			for _, item := range convs {
				if item["pending_prompt"] != nil {
					qWait++
				}
				if rr, _ := item["review_required"].(bool); rr {
					revReq++
				}
				st := strVal(item["status"])
				as := strVal(item["activity_status"])
				if isActiveTaskStatus(st) || as == "working" || as == "waiting" {
					active = append(active, map[string]any{
						"id":              item["id"],
						"title":           item["title"],
						"project_name":    item["project_name"],
						"agent":           item["agent"],
						"model":           item["model"],
						"status":          item["status"],
						"activity_status": item["activity_status"],
						"session_name":    item["session_name"],
						"updated_at":      item["updated_at"],
						"read_only":       item["read_only"],
					})
				}
			}
			attention = map[string]any{
				"question_waiting": qWait,
				"review_required":  revReq,
				"with_errors":      counts["failed"],
			}
		}
	}
	if attention == nil {
		attention = map[string]any{
			"question_waiting": nil,
			"review_required":  nil,
			"with_errors":      counts["failed"],
			"hint":             "pass include_attention=true for waiting questions and review counts (slower)",
		}
	}

	sort.Slice(active, func(i, j int) bool {
		return strVal(active[i]["updated_at"]) > strVal(active[j]["updated_at"])
	})
	activeTotal := len(active)
	if len(active) > 50 {
		active = active[:50]
	}

	type kv struct {
		Name  string
		Count int
	}
	var pairs []kv
	for k, v := range projAct {
		pairs = append(pairs, kv{k, v})
	}
	sort.Slice(pairs, func(i, j int) bool {
		if pairs[i].Count != pairs[j].Count {
			return pairs[i].Count > pairs[j].Count
		}
		return pairs[i].Name < pairs[j].Name
	})
	if len(pairs) > 20 {
		pairs = pairs[:20]
	}
	projPairs := make([][]any, len(pairs))
	for i, p := range pairs {
		projPairs[i] = []any{p.Name, p.Count}
	}

	return map[string]any{
		"counts":        counts,
		"attention":     attention,
		"active_agents": active,
		"active_total":  activeTotal,
		"truncated":     activeTotal > 50,
		"runtimes":      runtimes,
		"recent_tasks":  recentTasks,
		"projects":      projPairs,
		"collected_at":  utcNowISO(),
	}, nil
}

func (e *Executor) getProjectOverview(ctx context.Context, args map[string]any) (map[string]any, error) {
	projects, err := e.store.ListProjects(ctx, false)
	if err != nil {
		return nil, err
	}
	tasks, err := e.store.ListTasks(ctx)
	if err != nil {
		return nil, err
	}
	pid := strings.TrimSpace(optString(args, "project_id"))
	limit, err := clampInt(args["limit"], 20, 1, 50)
	if err != nil {
		return nil, err
	}

	var selected []store.Project
	if pid != "" {
		found := false
		for _, p := range projects {
			if p.ID == pid {
				selected = []store.Project{p}
				found = true
				break
			}
		}
		if !found {
			return nil, &ToolError{Message: "Unknown project: " + pid, Status: http.StatusNotFound}
		}
	} else {
		selected = projects
	}

	output := make([]map[string]any, 0, min(len(selected), limit))
	for _, proj := range selected {
		if len(output) >= limit {
			break
		}
		var related []store.TaskRecord
		working := 0
		for _, t := range tasks {
			if t.ProjectID == proj.ID && (t.ArchivedAt == nil || *t.ArchivedAt == "") {
				related = append(related, t)
				if isActiveTaskStatus(t.Status) {
					working++
				}
			}
		}
		sort.Slice(related, func(i, j int) bool { return firstTaskTime(related[i]) > firstTaskTime(related[j]) })
		recent := make([]map[string]any, 0, min(5, len(related)))
		for i := 0; i < min(5, len(related)); i++ {
			t := related[i]
			recent = append(recent, map[string]any{
				"id":              t.ID,
				"title":           t.Title,
				"agent":           t.Agent,
				"status":          t.Status,
				"activity_status": nil,
				"branch":          strPtrOrNilAny(t.Branch),
				"updated_at":      firstTaskTime(t),
			})
		}
		var defBranch any
		if proj.DefaultBranch != nil {
			defBranch = *proj.DefaultBranch
		}
		entry := map[string]any{
			"id":                   proj.ID,
			"name":                 proj.Name,
			"path":                 proj.Path,
			"default_branch":       defBranch,
			"active_conversations": len(related),
			"working":              working,
			"recent":               recent,
		}
		if pid != "" {
			if radar, rerr := e.store.GetProjectRadar(ctx, pid); rerr == nil && radar != nil {
				sibs := make([]map[string]any, 0, len(radar.ActiveSiblings))
				for _, s := range radar.ActiveSiblings {
					sibs = append(sibs, map[string]any{
						"id": s["id"], "agent": s["agent"], "status": s["status"],
						"branch": s["branch"], "worktree": s["worktree"],
						"intent": cleanPromptLine(strVal(s["intent"]), 200),
					})
				}
				claims := make([]map[string]any, 0, len(radar.Claims))
				for _, c := range radar.Claims {
					claims = append(claims, map[string]any{
						"file_path": c["file_path"], "claim_type": c["claim_type"],
						"task_id": c["task_id"], "expires_at": c["expires_at"],
					})
				}
				mems := make([]map[string]any, 0, len(radar.Memories))
				for _, m := range radar.Memories {
					mems = append(mems, map[string]any{
						"key": m["key"], "category": m["category"],
						"content": boundInsight(strVal(m["content"]), 600),
						"source_task_id": m["source_task_id"], "updated_at": m["updated_at"],
					})
				}
				comps := make([]map[string]any, 0, len(radar.RecentCompletions))
				for _, rc := range radar.RecentCompletions {
					comps = append(comps, map[string]any{
						"id": rc["id"], "agent": rc["agent"], "finished_at": rc["finished_at"],
						"commit_sha": rc["commit_sha"], "intent": cleanPromptLine(strVal(rc["prompt"]), 200),
					})
				}
				entry["active_siblings"] = sibs
				entry["claims"] = claims
				entry["memories"] = mems
				entry["recent_completions"] = comps
			}
		}
		output = append(output, entry)
	}
	return map[string]any{
		"projects":     output,
		"total":        len(selected),
		"truncated":    len(selected) > limit,
		"collected_at": utcNowISO(),
	}, nil
}

func (e *Executor) getProjectGitStatus(ctx context.Context, args map[string]any) (map[string]any, error) {
	pid, err := requiredString(args["project_id"], "project_id", 160)
	if err != nil {
		return nil, err
	}
	proj, err := e.store.GetProject(ctx, pid)
	if err != nil || proj == nil {
		return nil, &ToolError{Message: "Unknown project: " + pid, Status: http.StatusNotFound}
	}
	if proj.Path == "" {
		return nil, &ToolError{Message: "Project " + pid + " has no readable checkout path", Status: http.StatusConflict}
	}
	if info, serr := os.Stat(proj.Path); serr != nil || !info.IsDir() {
		return nil, &ToolError{Message: "Project " + pid + " has no readable checkout path", Status: http.StatusConflict}
	}

	logOut, logErr, logCode, _, gerr := runGitCommand(ctx, proj.Path, []string{"-c", "core.quotepath=false", "log", "-1", "--format=%H%x00%h%x00%cs%x00%s"}, 6*time.Second, 8192)
	if gerr != nil {
		return nil, gerr
	}
	if logCode != 0 {
		return nil, &ToolError{Message: "git failed in " + proj.Path + ": " + logErr, Status: http.StatusConflict}
	}
	stOut, stErr, stCode, _, gerr := runGitCommand(ctx, proj.Path, []string{"-c", "core.quotepath=false", "status", "--porcelain=v2", "--branch", "-unormal", "--no-renames"}, 6*time.Second, 200_000)
	if gerr != nil {
		return nil, gerr
	}
	if stCode != 0 {
		return nil, &ToolError{Message: "git failed in " + proj.Path + ": " + stErr, Status: http.StatusConflict}
	}

	logParts := strings.Split(strings.TrimRight(logOut, "\n"), "\x00")
	getLogPart := func(idx int) string {
		if idx < len(logParts) {
			return logParts[idx]
		}
		return ""
	}
	var branch, upstream string
	var ahead, behind, staged, modified, untracked, deleted int
	lines := strings.Split(stOut, "\n")
	for _, line := range lines {
		switch {
		case strings.HasPrefix(line, "# branch.head "):
			branch = strings.TrimPrefix(line, "# branch.head ")
		case strings.HasPrefix(line, "# branch.upstream "):
			upstream = strings.TrimPrefix(line, "# branch.upstream ")
		case strings.HasPrefix(line, "# branch.ab "):
			if m := branchABRe.FindStringSubmatch(line); m != nil {
				fmt.Sscanf(m[1], "%d", &ahead)
				fmt.Sscanf(m[2], "%d", &behind)
			}
		case strings.HasPrefix(line, "? "):
			untracked++
		case strings.HasPrefix(line, "u "):
			modified++
		case strings.HasPrefix(line, "1 ") || strings.HasPrefix(line, "2 "):
			fields := strings.Fields(line)
			if len(fields) > 1 && len(fields[1]) >= 2 {
				xy := fields[1]
				if xy[0] != '.' && xy[0] != '?' {
					staged++
				}
				if xy[1] != '.' && xy[1] != '?' {
					modified++
				}
				if strings.ContainsRune(xy, 'D') {
					deleted++
				}
			}
		}
	}
	changed := staged + modified + untracked
	divState := "unpublished"
	if upstream != "" {
		switch {
		case ahead > 0 && behind > 0:
			divState = "diverged"
		case ahead > 0:
			divState = "ahead"
		case behind > 0:
			divState = "behind"
		default:
			divState = "synced"
		}
	}
	var defBranch any
	if proj.DefaultBranch != nil {
		defBranch = *proj.DefaultBranch
	}
	return map[string]any{
		"project_id":     pid,
		"name":           proj.Name,
		"path":           proj.Path,
		"default_branch": defBranch,
		"branch":         branch,
		"detached":       branch == "(detached)" || branch == "",
		"head":           getLogPart(0),
		"short_head":     getLogPart(1),
		"head_date":      getLogPart(2),
		"head_subject":   boundInsight(getLogPart(3), 200),
		"upstream":       upstream,
		"ahead":          ahead,
		"behind":         behind,
		"divergence":     map[string]any{"state": divState, "upstream": upstream},
		"changed_files":  changed,
		"staged_files":   staged,
		"modified_files": modified,
		"untracked_files": untracked,
		"deleted_files":  deleted,
		"clean":          changed == 0,
		"truncated":      len(lines) > 5000,
		"collected_at":   utcNowISO(),
	}, nil
}

func (e *Executor) getAgentTree(ctx context.Context, args map[string]any) (map[string]any, error) {
	incFin, _, err := optBool(args, "include_finished")
	if err != nil {
		return nil, err
	}
	maxDepth, err := clampInt(args["max_depth"], 6, 1, 10)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 100, 1, 200)
	if err != nil {
		return nil, err
	}
	tree, err := e.store.GetAgentTree(ctx, store.AgentTreeOpts{
		RootTaskID:      strings.TrimSpace(optString(args, "root_task_id")),
		IncludeFinished: incFin,
		MaxDepth:        maxDepth,
		Limit:           limit,
	})
	if err != nil {
		if errors.Is(err, store.ErrNotFound) {
			return nil, &ToolError{Message: err.Error(), Status: http.StatusNotFound}
		}
		return nil, err
	}
	return tree, nil
}

func (e *Executor) getAgentOutput(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	msgLimit, err := clampInt(args["messages"], 0, 0, 10)
	if err != nil {
		return nil, err
	}
	detail, err := e.store.GetConversation(ctx, tid)
	if err != nil {
		if errors.Is(err, store.ErrNotFound) {
			return nil, &ToolError{Message: "Conversation not found: " + tid, Status: http.StatusNotFound}
		}
		return nil, err
	}
	c := detail.Compact
	done := c["agent_done_at"] != nil || isFinishedTaskStatus(strVal(c["status"]))
	var checkpoint any
	if strings.TrimSpace(detail.CheckpointText) != "" {
		checkpoint = map[string]any{
			"text":      boundInsight(detail.CheckpointText, maxInsightText),
			"at":        strPtrOrNilAny(detail.CheckpointAt),
			"source":    strPtrOrNilAny(detail.CheckpointSource),
			"truncated": len(detail.CheckpointText) > maxInsightText,
		}
	}
	trailing := []map[string]any{}
	if msgLimit > 0 {
		page, merr := e.store.GetMessages(ctx, store.GetMessagesOpts{TaskID: tid, Limit: msgLimit})
		if merr == nil && page != nil {
			for _, m := range page.Messages {
				trailing = append(trailing, map[string]any{
					"id": m["id"], "role": m["role"], "kind": m["kind"],
					"created_at": m["created_at"], "text": boundInsight(strVal(m["text"]), maxInsightText),
				})
			}
		}
	}
	var ecVal any
	if detail.ExitCode != nil {
		ecVal = *detail.ExitCode
	}
	return map[string]any{
		"id":                 c["id"],
		"title":              c["title"],
		"project_id":         c["project_id"],
		"project_name":       c["project_name"],
		"agent":              c["agent"],
		"model":              c["model"],
		"status":             c["status"],
		"activity_status":    c["activity_status"],
		"done":               done,
		"agent_done_at":      c["agent_done_at"],
		"agent_done_summary": boundOptStr(c["agent_done_summary"], maxInsightText),
		"summary":            boundOptStr(c["summary"], maxInsightText),
		"error":              boundOptStr(c["error"], maxInsightText),
		"exit_code":          ecVal,
		"branch":             strPtrOrNilAny(detail.Branch),
		"commit_sha":         strPtrOrNilAny(detail.CommitSHA),
		"pr_url":             strPtrOrNilAny(detail.PRURL),
		"review_required":    c["review_required"],
		"completion_stamp":   c["completion_stamp"],
		"checkpoint":         checkpoint,
		"messages":           trailing,
		"collected_at":       utcNowISO(),
	}, nil
}

func (e *Executor) getAgentUsage(ctx context.Context, args map[string]any) (map[string]any, error) {
	only := strings.ToLower(strings.TrimSpace(optString(args, "agent")))
	e.usageMu.Lock()
	payload := e.usageCache
	fresh := payload != nil && time.Since(e.usageAt) < 15*time.Second
	e.usageMu.Unlock()
	if !fresh {
		fetched, err := e.workerRequest(ctx, http.MethodGet, "/api/usage", nil)
		if err != nil {
			return nil, err
		}
		e.usageMu.Lock()
		e.usageCache = fetched
		e.usageAt = time.Now()
		e.usageMu.Unlock()
		payload = fetched
	}

	rawAgents, _ := payload["agents"].([]any)
	out := make([]map[string]any, 0)
	for _, rawItem := range rawAgents {
		item, ok := rawItem.(map[string]any)
		if !ok {
			continue
		}
		ag := strings.ToLower(strVal(item["agent"]))
		if only != "" && ag != only {
			continue
		}
		var windows []map[string]any
		groups, _ := item["groups"].([]any)
		for gi, rawG := range groups {
			if gi >= 4 {
				break
			}
			g, _ := rawG.(map[string]any)
			wins, _ := g["windows"].([]any)
			for wi, rawW := range wins {
				if wi >= 4 || len(windows) >= 12 {
					break
				}
				w, _ := rawW.(map[string]any)
				ex, _ := w["exceeded"].(bool)
				windows = append(windows, map[string]any{
					"group": g["name"], "key": w["key"], "label": w["label"],
					"used_percent": w["usedPercent"], "remaining_percent": w["remainingPercent"],
					"resets_at": w["resetsAt"], "exceeded": ex,
				})
			}
		}
		out = append(out, map[string]any{
			"agent": item["agent"], "label": item["label"], "ok": item["ok"],
			"plan": item["plan"], "note": boundInsight(strVal(item["note"]), 200),
			"error": boundInsight(strVal(item["error"]), 300),
			"fetched_at": item["fetchedAt"], "windows": windows,
		})
	}
	if only != "" && len(out) == 0 {
		return nil, &ToolError{Message: "No usage data for agent: " + only, Status: http.StatusBadRequest}
	}
	return map[string]any{"agents": out, "fetched_at": payload["fetchedAt"], "collected_at": utcNowISO()}, nil
}

func (e *Executor) getAgentPerformance(ctx context.Context, args map[string]any) (map[string]any, error) {
	refresh, _, err := optBool(args, "refresh")
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 10, 1, 25)
	if err != nil {
		return nil, err
	}
	daysVal := 7
	var daysPtr *int
	if rawDays, exists := args["days"]; exists && rawDays != nil && rawDays != "" {
		d, derr := clampInt(rawDays, 7, 0, 365)
		if derr != nil {
			return nil, derr
		}
		if d > 0 {
			daysPtr = &d
		}
	} else {
		daysPtr = &daysVal
	}

	if refresh {
		q := url.Values{}
		if daysPtr == nil {
			q.Set("days", "all")
		} else {
			q.Set("days", strconv.Itoa(*daysPtr))
		}
		q.Set("refresh", "1")
		q.Set("limit", strconv.Itoa(limit))
		if ag := optString(args, "agent"); ag != "" {
			q.Set("agent", ag)
		}
		if mod := optString(args, "model"); mod != "" {
			q.Set("model", mod)
		}
		if pid := optString(args, "project_id"); pid != "" {
			q.Set("project_id", pid)
		}
		if _, werr := e.workerRequest(ctx, http.MethodGet, "/api/performance?"+q.Encode(), nil); werr != nil {
			return nil, werr
		}
	}

	var httpSnap *metrics.Snapshot
	if e.httpMetrics != nil {
		var live int64
		if e.liveStreams != nil {
			live = e.liveStreams()
		}
		snap := e.httpMetrics.Snapshot(live)
		httpSnap = &snap
	}
	return e.store.GetPerformance(ctx, store.PerfOpts{
		Days:      daysPtr,
		Agent:     optString(args, "agent"),
		Model:     optString(args, "model"),
		ProjectID: optString(args, "project_id"),
		Limit:     limit,
	}, httpSnap)
}

func (e *Executor) listWorktrees(ctx context.Context, args map[string]any) (map[string]any, error) {
	incFin, _, err := optBool(args, "include_finished")
	if err != nil {
		return nil, err
	}
	checkDirty, hasDirty, err := optBool(args, "check_dirty")
	if err != nil {
		return nil, err
	}
	if !hasDirty {
		checkDirty = true
	}
	limit, err := clampInt(args["limit"], 10, 1, 25)
	if err != nil {
		return nil, err
	}
	candidates, total, err := e.store.ListWorktrees(ctx, incFin, limit)
	if err != nil {
		return nil, err
	}
	projNames := make(map[string]string)
	if projs, perr := e.store.ListProjects(ctx, false); perr == nil {
		for _, p := range projs {
			projNames[p.ID] = p.Name
		}
	}
	out := make([]map[string]any, 0, len(candidates))
	for _, t := range candidates {
		wt := ptrStr(t.Worktree)
		stamp := firstTaskTime(t)
		age := ageDaysFromISO(stamp)
		info, serr := os.Stat(wt)
		exists := serr == nil && info.IsDir()
		stale := false
		if ageF, ok := age.(float64); ok && ageF > 7.0 && isFinishedTaskStatus(t.Status) {
			stale = true
		}
		pname := projNames[t.ProjectID]
		if pname == "" {
			pname = t.ProjectID
		}
		entry := map[string]any{
			"path":             wt,
			"task_id":          t.ID,
			"title":            t.Title,
			"project_name":     pname,
			"branch":           strPtrOrNilAny(t.Branch),
			"agent":            t.Agent,
			"status":           t.Status,
			"activity_status":  nil,
			"archived":         t.ArchivedAt != nil && *t.ArchivedAt != "",
			"last_activity_at": strOrNilAny(stamp),
			"age_days":         age,
			"stale_candidate":  stale,
			"exists":           exists,
			"dirty":            nil,
			"changed_files":    nil,
		}
		if checkDirty && exists {
			st, derr := gitview.Status(ctx, map[string]any{
				"worktree":     wt,
				"project_path": t.ProjectPath,
			})
			if derr != nil {
				entry["dirty_error"] = boundInsight(derr.Error(), 200)
			} else {
				files, _ := st["files"].([]map[string]any)
				entry["dirty"] = len(files) > 0
				entry["changed_files"] = len(files)
			}
		}
		out = append(out, entry)
	}
	return map[string]any{
		"worktrees":     out,
		"total":         total,
		"returned":      len(out),
		"truncated":     total > len(out),
		"checked_dirty": checkDirty,
		"read_only":     true,
		"note":          "Listing never deletes or mutates a worktree; cleanup is a human decision.",
		"collected_at":  utcNowISO(),
	}, nil
}

func (e *Executor) getWorktreeDiff(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	path := strings.TrimSpace(optString(args, "path"))
	staged, _, err := optBool(args, "staged")
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 20, 1, 200)
	if err != nil {
		return nil, err
	}
	tasks, err := e.store.ListTasks(ctx)
	if err != nil {
		return nil, err
	}
	var task *store.TaskRecord
	for i := range tasks {
		if tasks[i].ID == tid {
			task = &tasks[i]
			break
		}
	}
	if task == nil {
		return nil, &ToolError{Message: "Conversation not found: " + tid, Status: http.StatusNotFound}
	}
	taskMap := map[string]any{
		"worktree":     ptrStr(task.Worktree),
		"project_path": task.ProjectPath,
	}
	if path == "" {
		st, gerr := gitview.Status(ctx, taskMap)
		if gerr != nil {
			return nil, &ToolError{Message: gerr.Error(), Status: http.StatusConflict}
		}
		files, _ := st["files"].([]map[string]any)
		totalFiles := len(files)
		if len(files) > limit {
			files = files[:limit]
		}
		return map[string]any{
			"conversation_id": tid,
			"branch":          st["branch"],
			"files":           files,
			"total_files":     totalFiles,
			"truncated":       totalFiles > limit,
			"hint":            "Pass path with a repository-relative file name to read its diff.",
			"collected_at":    utcNowISO(),
		}, nil
	}
	d, gerr := gitview.Diff(ctx, taskMap, path, staged)
	if gerr != nil {
		return nil, &ToolError{Message: gerr.Error(), Status: http.StatusBadRequest}
	}
	diffStr := strVal(d["diff"])
	trunc, _ := d["truncated"].(bool)
	return map[string]any{
		"conversation_id": tid,
		"path":            d["path"],
		"staged":          staged,
		"diff":            boundInsight(diffStr, 60_000),
		"truncated":       trunc || len(diffStr) > 60_000,
		"collected_at":    utcNowISO(),
	}, nil
}

func (e *Executor) getHostHealth(ctx context.Context, _ map[string]any) (map[string]any, error) {
	readProc := func(name string) string {
		b, err := os.ReadFile(filepath.Join(e.cfg.ProcRoot, name))
		if err != nil {
			return ""
		}
		return string(b)
	}
	loadFields := strings.Fields(readProc("loadavg"))
	cpuCount := runtime.NumCPU()
	parseFloatIdx := func(fields []string, idx int) any {
		if idx >= len(fields) {
			return nil
		}
		v, err := strconv.ParseFloat(fields[idx], 64)
		if err != nil {
			return nil
		}
		return v
	}
	var loadPerCore any
	if l1, ok := parseFloatIdx(loadFields, 0).(float64); ok && cpuCount > 0 {
		loadPerCore = float64(int((l1/float64(cpuCount))*100+0.5)) / 100.0
	}

	memVals := make(map[string]int64)
	for _, line := range strings.Split(readProc("meminfo"), "\n") {
		k, rest, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		f := strings.Fields(rest)
		if len(f) > 0 {
			if n, err := strconv.ParseInt(f[0], 10, 64); err == nil {
				memVals[strings.TrimSpace(k)] = n * 1024
			}
		}
	}
	memTotal := memVals["MemTotal"]
	memAvail, ok := memVals["MemAvailable"]
	if !ok {
		memAvail = memVals["MemFree"]
	}
	memUsed := max(int64(0), memTotal-memAvail)
	var usedPct any
	if memTotal > 0 {
		usedPct = float64(int(float64(memUsed)/float64(memTotal)*1000+0.5)) / 10.0
	}

	uptimeFields := strings.Fields(readProc("uptime"))
	var uptimeSec any
	if up, ok := parseFloatIdx(uptimeFields, 0).(float64); ok {
		uptimeSec = int64(up + 0.5)
	}

	diskStat := func(p string) map[string]any {
		var st syscall.Statfs_t
		if err := syscall.Statfs(p, &st); err != nil {
			return map[string]any{"path": p, "error": err.Error()}
		}
		blk := int64(st.Frsize)
		if blk == 0 {
			blk = int64(st.Bsize)
		}
		total := int64(st.Blocks) * blk
		free := int64(st.Bavail) * blk
		used := total - int64(st.Bfree)*blk
		var pct, inoPct any
		if total > 0 {
			pct = float64(int(float64(used)/float64(total)*1000+0.5)) / 10.0
		}
		if st.Files > 0 {
			inoPct = float64(int(float64(st.Files-st.Ffree)/float64(st.Files)*1000+0.5)) / 10.0
		}
		return map[string]any{
			"path":                p,
			"total_bytes":         total,
			"used_bytes":          used,
			"free_bytes":          free,
			"used_percent":        pct,
			"inodes_total":        st.Files,
			"inodes_free":         st.Ffree,
			"inodes_used_percent": inoPct,
		}
	}

	units := []string{"agent-hub.service", "agent-hub-mcp.service", "agent-hub-mcp-tunnel.service"}
	svcInfo := map[string]any{"available": false, "units": map[string]string{}}
	if scBin, err := exec.LookPath("systemctl"); err == nil {
		cctx, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		argv := append([]string{"--user", "is-active"}, units...)
		out, _ := exec.CommandContext(cctx, scBin, argv...).Output()
		states := strings.Fields(string(out))
		uMap := make(map[string]string, len(units))
		for i, u := range units {
			if i < len(states) {
				uMap[u] = states[i]
			} else {
				uMap[u] = "unknown"
			}
		}
		svcInfo = map[string]any{"available": true, "units": uMap}
	}

	hubHealth := map[string]any{}
	if e.workerClient != nil {
		if h, err := e.workerRequest(ctx, http.MethodGet, "/internal/health", nil); err == nil {
			filtered := make(map[string]any)
			for _, k := range []string{"ok", "ready", "status", "queue_depth", "queue_failed", "queue_dispatcher_alive", "db_bytes", "release", "runtime"} {
				if v, exists := h[k]; exists {
					filtered[k] = v
				}
			}
			hubHealth["health"] = filtered
			hubHealth["ready"] = filtered
		}
	}

	return map[string]any{
		"cpu": map[string]any{
			"count":         cpuCount,
			"load_1m":       parseFloatIdx(loadFields, 0),
			"load_5m":       parseFloatIdx(loadFields, 1),
			"load_15m":      parseFloatIdx(loadFields, 2),
			"load_per_core": loadPerCore,
		},
		"memory": map[string]any{
			"total_bytes":      memTotal,
			"available_bytes":  memAvail,
			"used_bytes":       memUsed,
			"used_percent":     usedPct,
			"swap_total_bytes": memVals["SwapTotal"],
			"swap_free_bytes":  memVals["SwapFree"],
		},
		"uptime_seconds": uptimeSec,
		"disks":          []map[string]any{diskStat("/"), diskStat(e.homeDir())},
		"services":       svcInfo,
		"hub":            hubHealth,
		"collected_at":   utcNowISO(),
	}, nil
}

func firstTaskTime(t store.TaskRecord) string {
	if t.FinishedAt != nil && *t.FinishedAt != "" {
		return *t.FinishedAt
	}
	if t.StartedAt != nil && *t.StartedAt != "" {
		return *t.StartedAt
	}
	return t.CreatedAt
}

func isActiveTaskStatus(s string) bool {
	return s == "running" || s == "queued" || s == "waiting" || s == "dispatching"
}

func isFinishedTaskStatus(s string) bool {
	return s == "finished" || s == "archived" || s == "stopped" || s == "failed"
}

func ptrStr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func boundOptStr(v any, limit int) string {
	if v == nil {
		return ""
	}
	return boundInsight(strVal(v), limit)
}
