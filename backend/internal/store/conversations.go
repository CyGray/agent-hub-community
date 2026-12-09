package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"agent-hub/internal/redact"
)

var (
	ErrNotFound = errors.New("not found")

	codeFenceRe  = regexp.MustCompile("(?s)```.*?```")
	inlineCodeRe = regexp.MustCompile("`([^`]+)`")
	mdImgRe      = regexp.MustCompile(`!\[([^\]]*)\]\([^)]+\)`)
	mdLinkRe     = regexp.MustCompile(`\[([^\]]+)\]\([^)]+\)`)
	mdHeadingRe  = regexp.MustCompile(`(?m)^#{1,6}\s+`)
	mdBoldRe     = regexp.MustCompile(`[*_]{1,3}([^*_]+)[*_]{1,3}`)
	mdQuoteRe    = regexp.MustCompile(`(?m)^>\s+`)
	mdListRe     = regexp.MustCompile(`(?m)^[\s*+-]+\s+`)
	wsRe         = regexp.MustCompile(`\s+`)
	searchWordRe = regexp.MustCompile(`[^\W_]+`)
)

func stripXMLTag(s, openTag, closeTag string) string {
	idx := strings.Index(s, openTag)
	if idx < 0 {
		return s
	}
	var b strings.Builder
	b.Grow(len(s))
	pos := 0
	for idx >= 0 {
		b.WriteString(s[pos:pos+idx])
		rest := s[pos+idx+len(openTag):]
		end := strings.Index(rest, closeTag)
		if end < 0 {
			b.WriteString(s[pos+idx:])
			return b.String()
		}
		pos += idx + len(openTag) + end + len(closeTag)
		idx = strings.Index(s[pos:], openTag)
	}
	b.WriteString(s[pos:])
	return b.String()
}

func truncateUTF8Bytes(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	n := maxBytes
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

func CleanTitle(prompt string) string {
	clean := stripXMLTag(prompt, "<PROJECT_RADAR>", "</PROJECT_RADAR>")
	clean = stripXMLTag(clean, "<task-notification>", "</task-notification>")
	clean = strings.TrimSpace(clean)
	if clean == "" {
		clean = strings.TrimSpace(prompt)
	}
	clean = truncateUTF8Bytes(clean, 1024)
	clean = strings.Join(strings.Fields(clean), " ")
	if clean == "" {
		clean = "New conversation"
	}
	runes := []rune(clean)
	if len(runes) > 120 {
		return string(runes[:120])
	}
	return clean
}

func CleanSummary(text string, limit int) string {
	if limit <= 0 {
		limit = 280
	}
	if strings.TrimSpace(text) == "" {
		return ""
	}
	c := stripXMLTag(text, "<PROJECT_RADAR>", "</PROJECT_RADAR>")
	c = stripXMLTag(c, "<task-notification>", "</task-notification>")
	c = stripXMLTag(c, "<subagent_notification>", "</subagent_notification>")
	c = truncateUTF8Bytes(strings.TrimSpace(c), 2048)
	if strings.Contains(c, "```") {
		c = codeFenceRe.ReplaceAllString(c, " ")
	}
	c = inlineCodeRe.ReplaceAllString(c, "$1")
	c = mdImgRe.ReplaceAllString(c, "$1")
	c = mdLinkRe.ReplaceAllString(c, "$1")
	c = mdHeadingRe.ReplaceAllString(c, "")
	c = mdBoldRe.ReplaceAllString(c, "$1")
	c = mdQuoteRe.ReplaceAllString(c, "")
	c = mdListRe.ReplaceAllString(c, "")
	c = strings.Join(strings.Fields(c), " ")
	runes := []rune(c)
	if len(runes) <= limit {
		return c
	}
	return strings.TrimRightFunc(string(runes[:limit-1]), unicode.IsSpace) + "…"
}

type TaskRecord struct {
	ID              string  `json:"id"`
	ProjectID       string  `json:"project_id"`
	ProjectPath     string  `json:"project_path"`
	Agent           string  `json:"agent"`
	NativeSessionID *string `json:"native_session_id,omitempty"`
	Prompt          string  `json:"prompt"`
	Title           string  `json:"title"`
	CreatedAt       string  `json:"created_at"`
	StartedAt       *string `json:"started_at"`
	FinishedAt      *string `json:"finished_at"`
	Status          string  `json:"status"`
	PID             *int64  `json:"pid,omitempty"`
	ExitCode        *int64  `json:"exit_code"`
	Branch          *string `json:"branch"`
	Worktree        *string `json:"worktree"`
	CommitSHA       *string `json:"commit_sha"`
	PRURL           *string `json:"pr_url"`
	ReadOnly        bool    `json:"read_only"`
	Model           *string `json:"model"`
	PermissionMode  string  `json:"permission_mode"`
	Error           *string `json:"error"`
	ArchivedAt      *string `json:"archived_at"`
	ReasoningEffort *string `json:"reasoning_effort,omitempty"`
	ServiceTier     *string `json:"service_tier,omitempty"`
}

func (s *Store) ListTasks(ctx context.Context) ([]TaskRecord, error) {
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	rows, err := db.QueryContext(ctx, `
		SELECT id, project_id, project_path, agent, native_session_id, prompt,
		       created_at, started_at, finished_at, status, exit_code, branch,
		       worktree, commit_sha, pr_url, read_only, model, permission_mode,
		       error, archived_at, reasoning_effort, service_tier
		FROM tasks
		ORDER BY created_at DESC`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []TaskRecord
	for rows.Next() {
		var t TaskRecord
		var ro int
		var natID, start, fin, br, wt, sha, pr, mod, errTxt, arch, reff, tier sql.NullString
		var ec sql.NullInt64
		if err := rows.Scan(
			&t.ID, &t.ProjectID, &t.ProjectPath, &t.Agent, &natID, &t.Prompt,
			&t.CreatedAt, &start, &fin, &t.Status, &ec, &br,
			&wt, &sha, &pr, &ro, &mod, &t.PermissionMode,
			&errTxt, &arch, &reff, &tier,
		); err != nil {
			return nil, err
		}
		t.ReadOnly = ro != 0
		t.Title = CleanTitle(t.Prompt)
		t.NativeSessionID = nullStrPtr(natID)
		t.StartedAt = nullStrPtr(start)
		t.FinishedAt = nullStrPtr(fin)
		t.ExitCode = nullIntPtr(ec)
		t.Branch = nullStrPtr(br)
		t.Worktree = nullStrPtr(wt)
		t.CommitSHA = nullStrPtr(sha)
		t.PRURL = nullStrPtr(pr)
		t.Model = nullStrPtr(mod)
		t.Error = nullStrPtr(errTxt)
		t.ArchivedAt = nullStrPtr(arch)
		t.ReasoningEffort = nullStrPtr(reff)
		t.ServiceTier = nullStrPtr(tier)
		out = append(out, t)
	}
	return out, rows.Err()
}

func (s *Store) HubOverviewData(ctx context.Context) (map[string]int, []TaskRecord, error) {
	tasks, err := s.ListTasks(ctx)
	if err != nil {
		return nil, nil, err
	}
	counts := map[string]int{"running": 0, "waiting": 0, "finished": 0, "stopped": 0, "failed": 0}
	for _, t := range tasks {
		switch t.Status {
		case "running":
			counts["running"]++
		case "queued", "waiting":
			counts["waiting"]++
		case "finished", "archived":
			counts["finished"]++
		case "stopped":
			counts["stopped"]++
		case "failed":
			counts["failed"]++
		}
	}
	return counts, tasks, nil
}

type ProjectRadar struct {
	Project           Project          `json:"project"`
	ActiveSiblings    []map[string]any `json:"active_siblings"`
	Claims            []map[string]any `json:"claims"`
	RecentCompletions []map[string]any `json:"recent_completions"`
	Memories          []map[string]any `json:"memories"`
}

func (s *Store) GetProjectRadar(ctx context.Context, projectID string) (*ProjectRadar, error) {
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	proj, err := s.GetProject(ctx, projectID)
	if err != nil {
		proj = &Project{ID: projectID, Name: projectID}
	}

	radar := &ProjectRadar{
		Project:           *proj,
		ActiveSiblings:    []map[string]any{},
		Claims:            []map[string]any{},
		RecentCompletions: []map[string]any{},
		Memories:          []map[string]any{},
	}

	nowISO := time.Now().UTC().Format("2006-01-02T15:04:05Z")
	claimsByTask := make(map[string][]string)
	if s.tableExists(ctx, db, "file_claims") {
		cRows, err := db.QueryContext(ctx,
			"SELECT file_path, claim_type, task_id, intent, updated_at, expires_at FROM file_claims WHERE project_id=? AND expires_at>? ORDER BY updated_at DESC",
			projectID, nowISO)
		if err == nil {
			for cRows.Next() {
				var fp, ct, tid, ua, ea string
				var intent sql.NullString
				if cRows.Scan(&fp, &ct, &tid, &intent, &ua, &ea) == nil {
					claimsByTask[tid] = append(claimsByTask[tid], fp)
					radar.Claims = append(radar.Claims, map[string]any{
						"file_path":  fp,
						"claim_type": ct,
						"task_id":    tid,
						"intent":     nullStrAny(intent),
						"updated_at": ua,
						"expires_at": ea,
					})
				}
			}
			cRows.Close()
		}
	}

	if sRows, err := db.QueryContext(ctx, `
		SELECT id, agent, prompt, status, branch, worktree, created_at, started_at
		FROM tasks
		WHERE project_id=? AND status IN ('running','waiting','queued') AND archived_at IS NULL
		ORDER BY created_at DESC LIMIT 5`, projectID); err == nil {
		for sRows.Next() {
			var id, agent, prompt, status, created string
			var br, wt, started sql.NullString
			if sRows.Scan(&id, &agent, &prompt, &status, &br, &wt, &created, &started) == nil {
				firstLine := strings.SplitN(prompt, "\n", 2)[0]
				if len(firstLine) > 120 {
					firstLine = firstLine[:120]
				}
				claims := claimsByTask[id]
				if claims == nil {
					claims = []string{}
				}
				radar.ActiveSiblings = append(radar.ActiveSiblings, map[string]any{
					"id":         id,
					"agent":      agent,
					"status":     status,
					"branch":     nullStrAny(br),
					"worktree":   nullStrAny(wt),
					"created_at": created,
					"started_at": nullStrAny(started),
					"claims":     claims,
					"intent":     firstLine,
				})
			}
		}
		sRows.Close()
	}

	cutoff := time.Now().UTC().Add(-24 * time.Hour).Format("2006-01-02T15:04:05Z")
	if rRows, err := db.QueryContext(ctx, `
		SELECT id, agent, prompt, finished_at, commit_sha
		FROM tasks WHERE project_id=? AND status='finished' AND finished_at>=?
		ORDER BY finished_at DESC LIMIT 3`, projectID, cutoff); err == nil {
		for rRows.Next() {
			var id, agent, prompt, fin string
			var sha sql.NullString
			if rRows.Scan(&id, &agent, &prompt, &fin, &sha) == nil {
				radar.RecentCompletions = append(radar.RecentCompletions, map[string]any{
					"id":          id,
					"agent":       agent,
					"prompt":      prompt,
					"finished_at": fin,
					"commit_sha":  nullStrAny(sha),
				})
			}
		}
		rRows.Close()
	}

	if s.tableExists(ctx, db, "project_memories") {
		if mRows, err := db.QueryContext(ctx,
			"SELECT id, project_id, category, key, content, source_task_id, created_at, updated_at FROM project_memories WHERE project_id=? ORDER BY updated_at DESC, id DESC LIMIT 5",
			projectID); err == nil {
			for mRows.Next() {
				var id int64
				var pid, cat, content, ca, ua string
				var key, src sql.NullString
				if mRows.Scan(&id, &pid, &cat, &key, &content, &src, &ca, &ua) == nil {
					radar.Memories = append(radar.Memories, map[string]any{
						"id":             id,
						"project_id":     pid,
						"category":       cat,
						"key":            nullStrAny(key),
						"content":        content,
						"source_task_id": nullStrAny(src),
						"created_at":     ca,
						"updated_at":     ua,
					})
				}
			}
			mRows.Close()
		}
	}
	return radar, nil
}

type ConversationDetail struct {
	Compact          map[string]any
	CheckpointText   string
	CheckpointAt     *string
	CheckpointSource *string
	ExitCode         *int64
	Branch           *string
	CommitSHA        *string
	PRURL            *string
	Worktree         *string
	QueuedMessages   []map[string]any
}

type ListConversationsOpts struct {
	ProjectID      string
	Archived       bool
	NeedsAttention bool
	Query          string
	Limit          int
}

func (s *Store) ListConversations(ctx context.Context, opts ListConversationsOpts) ([]map[string]any, int, error) {
	db, err := s.TasksDB()
	if err != nil {
		return nil, 0, err
	}
	if opts.Limit <= 0 {
		opts.Limit = 30
	}
	if opts.Limit > 100 {
		opts.Limit = 100
	}

	hasMeta := s.tableExists(ctx, db, "conversation_meta")
	hasQueue := s.tableExists(ctx, db, "conversation_queue")

	var queryStr string
	if hasMeta {
		qJoin := ""
		qCol := "0 AS qcount"
		if hasQueue {
			qJoin = "LEFT JOIN (SELECT task_id, COUNT(*) AS qcount FROM conversation_queue WHERE status IN ('queued','dispatching') GROUP BY task_id) q ON q.task_id=t.id"
			qCol = "COALESCE(q.qcount, 0) AS qcount"
		}
		queryStr = fmt.Sprintf(`
			SELECT t.id, t.prompt, t.agent, t.status, t.created_at, t.started_at, t.finished_at,
			       t.model, t.reasoning_effort, t.service_tier, t.permission_mode, t.read_only,
			       t.error, t.archived_at, t.project_id, t.project_path,
			       m.title, m.archived_at, m.scx_name, m.session_name, m.native_activity,
			       m.import_error, m.last_activity_at, m.attention_reason, m.last_summary,
			       m.pending_prompt, m.agent_done_at, m.agent_done_summary, m.completion_stamp_unused,
			       m.reviewed_completion_stamp, m.resolved_error, m.dismissed_prompt,
			       COALESCE(NULLIF(m.project_id,''), t.project_id) AS eff_pid,
			       COALESCE(p.name, '') AS p_name,
			       %s
			FROM tasks t
			LEFT JOIN conversation_meta m ON m.task_id=t.id
			LEFT JOIN projects p ON p.id=COALESCE(NULLIF(m.project_id,''), t.project_id)
			%s
			ORDER BY COALESCE(NULLIF(m.last_activity_at,''), NULLIF(t.finished_at,''), NULLIF(t.started_at,''), t.created_at) DESC
		`, qCol, qJoin)
		// Avoid referencing non-existent column m.completion_stamp_unused
		queryStr = strings.ReplaceAll(queryStr, "m.completion_stamp_unused,", "m.checkpoint_text,")
	} else {
		queryStr = `
			SELECT t.id, t.prompt, t.agent, t.status, t.created_at, t.started_at, t.finished_at,
			       t.model, t.reasoning_effort, t.service_tier, t.permission_mode, t.read_only,
			       t.error, t.archived_at, t.project_id, t.project_path,
			       NULL, NULL, NULL, NULL, NULL,
			       NULL, NULL, NULL, NULL,
			       NULL, NULL, NULL, NULL,
			       NULL, NULL, NULL,
			       t.project_id, COALESCE(p.name, ''), 0
			FROM tasks t
			LEFT JOIN projects p ON p.id=t.project_id
			ORDER BY COALESCE(NULLIF(t.finished_at,''), NULLIF(t.started_at,''), t.created_at) DESC
		`
	}

	rows, err := db.QueryContext(ctx, queryStr)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()

	// Preload projects to resolve terminal-* aliases onto canonical projects by path.
	projectsByPath := make(map[string]Project)
	if visible, perr := s.ListProjects(ctx, false); perr == nil {
		for _, p := range visible {
			if p.Path != "" {
				projectsByPath[p.Path] = p
			}
		}
	}

	needle := strings.ToLower(strings.TrimSpace(opts.Query))
	var results []map[string]any
	total := 0

	for rows.Next() {
		var id, prompt, agent, status, createdAt, permMode, taskPID, taskPPath, effPID, pName string
		var startedAt, finishedAt, model, reff, tier, taskErr, taskArch sql.NullString
		var mTitle, mArch, scxName, sessName, natAct, impErr, lastAct, attnRaw, lastSum sql.NullString
		var pendPromptRaw, doneAt, doneSum, chkTxt, revStamp, resErr, dismPrompt sql.NullString
		var readOnlyInt, qCount int

		if err := rows.Scan(
			&id, &prompt, &agent, &status, &createdAt, &startedAt, &finishedAt,
			&model, &reff, &tier, &permMode, &readOnlyInt,
			&taskErr, &taskArch, &taskPID, &taskPPath,
			&mTitle, &mArch, &scxName, &sessName, &natAct,
			&impErr, &lastAct, &attnRaw, &lastSum,
			&pendPromptRaw, &doneAt, &doneSum, &chkTxt,
			&revStamp, &resErr, &dismPrompt,
			&effPID, &pName, &qCount,
		); err != nil {
			return nil, 0, err
		}

		if effPID == "" {
			effPID = ExternalProjectID
		}
		if strings.HasPrefix(effPID, "terminal-") {
			if canon, ok := projectsByPath[taskPPath]; ok {
				effPID = canon.ID
				pName = canon.Name
			} else {
				effPID = ExternalProjectID
				pName = "External"
			}
		}
		if effPID == ExternalProjectID && pName == "" {
			pName = "External"
		} else if pName == "" {
			pName = effPID
		}

		archivedAt := firstNonEmpty(mArch.String, taskArch.String)
		isArchived := archivedAt != ""

		titleVal := mTitle.String
		if titleVal == "" {
			titleVal = firstNonEmpty(sessName.String, scxName.String)
		}
		if titleVal == "" {
			titleVal = CleanTitle(prompt)
		}
		sessVal := firstNonEmpty(scxName.String, sessName.String)
		updatedAt := firstNonEmpty(lastAct.String, finishedAt.String, startedAt.String, createdAt)

		var pendingPrompt any
		if pendPromptRaw.Valid && strings.TrimSpace(pendPromptRaw.String) != "" {
			var parsed map[string]any
			if json.Unmarshal([]byte(pendPromptRaw.String), &parsed) == nil && parsed != nil {
				compactPrompt := make(map[string]any)
				for _, k := range []string{"id", "kind", "text", "question", "options", "hosted", "blocked"} {
					if v, ok := parsed[k]; ok {
						compactPrompt[k] = v
					}
				}
				pendingPrompt = compactPrompt
			}
		}

		errText := firstNonEmpty(impErr.String, taskErr.String)
		actStatus := computeActivityStatus(status, natAct.String, pendingPrompt != nil, dismPrompt.String == "__attention__", impErr.String != "")
		attnReason := computeAttentionReason(attnRaw.String, actStatus, errText)

		var compStamp any
		var revReq bool
		if doneAt.Valid && doneAt.String != "" && actStatus != "working" && actStatus != "pending" && pendingPrompt == nil {
			cs := doneAt.String + ":0"
			compStamp = cs
			revReq = !revStamp.Valid || revStamp.String != cs
		}

		total++

		if opts.ProjectID != "" && effPID != opts.ProjectID {
			continue
		}
		if opts.Archived != isArchived {
			continue
		}
		if opts.NeedsAttention && pendingPrompt == nil && attnReason == nil && !revReq {
			continue
		}
		if needle != "" {
			hay := strings.ToLower(titleVal + " " + sessVal + " " + pName)
			if !strings.Contains(hay, needle) {
				continue
			}
		}
		if len(results) >= opts.Limit {
			continue
		}

		summary := strings.TrimSpace(lastSum.String)
		if summary == "" && chkTxt.String != "" {
			parts := strings.SplitN(chkTxt.String, "\n\n", 2)
			summary = CleanSummary(parts[len(parts)-1], 280)
		}
		if summary == "" && prompt != "" {
			summary = CleanSummary(prompt, 280)
		}

		source := "hub"
		if scxName.Valid && scxName.String != "" {
			source = "terminal"
		}
		results = append(results, map[string]any{
			"id":                        id,
			"title":                     titleVal,
			"project_id":                effPID,
			"project_name":              pName,
			"agent":                     agent,
			"source":                    source,
			"status":                    status,
			"activity_status":           actStatus,
			"archived_at":               strOrNil(archivedAt),
			"created_at":                createdAt,
			"updated_at":                updatedAt,
			"last_activity_at":          strOrNil(lastAct.String),
			"queued_count":              qCount,
			"pending_prompt":            pendingPrompt,
			"terminal_live":             false,
			"completion_stamp":          compStamp,
			"review_required":           revReq,
			"reviewed_completion_stamp": strOrNil(revStamp.String),
			"agent_done_at":             strOrNil(doneAt.String),
			"agent_done_summary":        strOrNil(doneSum.String),
			"error":                     strOrNil(errText),
			"model":                     strOrNil(model.String),
			"reasoning_effort":          strOrNil(reff.String),
			"service_tier":              strOrNil(tier.String),
			"permission_mode":           permMode,
			"read_only":                 readOnlyInt != 0,
			"session_name":              strOrNil(sessVal),
			"summary":                   strOrNil(summary),
			"attention_reason":          attnReason,
		})
	}
	return results, total, rows.Err()
}

func (s *Store) GetConversation(ctx context.Context, taskID string) (*ConversationDetail, error) {
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	hasMeta := s.tableExists(ctx, db, "conversation_meta")
	hasQueue := s.tableExists(ctx, db, "conversation_queue")

	var query string
	if hasMeta {
		qExpr := "0"
		if hasQueue {
			qExpr = "(SELECT COUNT(*) FROM conversation_queue WHERE task_id=t.id AND status IN ('queued','dispatching'))"
		}
		query = fmt.Sprintf(`
			SELECT t.id, t.prompt, t.agent, t.status, t.created_at, t.started_at, t.finished_at,
			       t.model, t.reasoning_effort, t.service_tier, t.permission_mode, t.read_only,
			       t.error, t.archived_at, t.exit_code, t.branch, t.commit_sha, t.pr_url, t.worktree,
			       t.project_id, t.project_path,
			       m.title, m.archived_at, m.scx_name, m.session_name, m.native_activity,
			       m.import_error, m.last_activity_at, m.attention_reason, m.last_summary,
			       m.pending_prompt, m.agent_done_at, m.agent_done_summary,
			       m.checkpoint_text, m.checkpoint_at, m.checkpoint_source,
			       m.reviewed_completion_stamp, m.dismissed_prompt,
			       COALESCE(NULLIF(m.project_id,''), t.project_id),
			       COALESCE(p.name, ''),
			       %s
			FROM tasks t
			LEFT JOIN conversation_meta m ON m.task_id=t.id
			LEFT JOIN projects p ON p.id=COALESCE(NULLIF(m.project_id,''), t.project_id)
			WHERE t.id=?`, qExpr)
	} else {
		query = `
			SELECT t.id, t.prompt, t.agent, t.status, t.created_at, t.started_at, t.finished_at,
			       t.model, t.reasoning_effort, t.service_tier, t.permission_mode, t.read_only,
			       t.error, t.archived_at, t.exit_code, t.branch, t.commit_sha, t.pr_url, t.worktree,
			       t.project_id, t.project_path,
			       NULL, NULL, NULL, NULL, NULL,
			       NULL, NULL, NULL, NULL,
			       NULL, NULL, NULL,
			       NULL, NULL, NULL,
			       NULL, NULL,
			       t.project_id, COALESCE(p.name, ''), 0
			FROM tasks t
			LEFT JOIN projects p ON p.id=t.project_id
			WHERE t.id=?`
	}

	var id, prompt, agent, status, createdAt, permMode, taskPID, taskPPath, effPID, pName string
	var startedAt, finishedAt, model, reff, tier, taskErr, taskArch, branch, commitSHA, prURL, worktree sql.NullString
	var mTitle, mArch, scxName, sessName, natAct, impErr, lastAct, attnRaw, lastSum sql.NullString
	var pendPromptRaw, doneAt, doneSum, chkTxt, chkAt, chkSrc, revStamp, dismPrompt sql.NullString
	var ec sql.NullInt64
	var readOnlyInt, qCount int

	err = db.QueryRowContext(ctx, query, taskID).Scan(
		&id, &prompt, &agent, &status, &createdAt, &startedAt, &finishedAt,
		&model, &reff, &tier, &permMode, &readOnlyInt,
		&taskErr, &taskArch, &ec, &branch, &commitSHA, &prURL, &worktree,
		&taskPID, &taskPPath,
		&mTitle, &mArch, &scxName, &sessName, &natAct,
		&impErr, &lastAct, &attnRaw, &lastSum,
		&pendPromptRaw, &doneAt, &doneSum,
		&chkTxt, &chkAt, &chkSrc,
		&revStamp, &dismPrompt,
		&effPID, &pName, &qCount,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: conversation %s", ErrNotFound, taskID)
	}
	if err != nil {
		return nil, err
	}

	if effPID == "" {
		effPID = ExternalProjectID
	}
	if strings.HasPrefix(effPID, "terminal-") {
		if visible, perr := s.ListProjects(ctx, false); perr == nil {
			resolved := false
			for _, p := range visible {
				if p.Path == taskPPath && taskPPath != "" {
					effPID = p.ID
					pName = p.Name
					resolved = true
					break
				}
			}
			if !resolved {
				effPID = ExternalProjectID
				pName = "External"
			}
		}
	}
	if pName == "" {
		if effPID == ExternalProjectID {
			pName = "External"
		} else {
			pName = effPID
		}
	}

	archivedAt := firstNonEmpty(mArch.String, taskArch.String)
	sessVal := firstNonEmpty(scxName.String, sessName.String)
	titleVal := firstNonEmpty(mTitle.String, sessVal, CleanTitle(prompt))

	var latestEventTS string
	_ = db.QueryRowContext(ctx, "SELECT COALESCE(MAX(created_at), '') FROM events WHERE task_id=?", id).Scan(&latestEventTS)
	updatedAt := firstNonEmpty(maxISO(latestEventTS, lastAct.String), finishedAt.String, startedAt.String, createdAt)

	var pendingPrompt any
	if pendPromptRaw.Valid && strings.TrimSpace(pendPromptRaw.String) != "" {
		var parsed map[string]any
		if json.Unmarshal([]byte(pendPromptRaw.String), &parsed) == nil && parsed != nil {
			compactPrompt := make(map[string]any)
			for _, k := range []string{"id", "kind", "text", "question", "options", "hosted", "blocked"} {
				if v, ok := parsed[k]; ok {
					compactPrompt[k] = v
				}
			}
			pendingPrompt = compactPrompt
		}
	}

	errText := firstNonEmpty(impErr.String, taskErr.String)
	actStatus := computeActivityStatus(status, natAct.String, pendingPrompt != nil, dismPrompt.String == "__attention__", impErr.String != "")
	attnReason := computeAttentionReason(attnRaw.String, actStatus, errText)

	summary := strings.TrimSpace(lastSum.String)
	if summary == "" && chkTxt.String != "" {
		parts := strings.SplitN(chkTxt.String, "\n\n", 2)
		summary = CleanSummary(parts[len(parts)-1], 280)
	}
	if summary == "" && prompt != "" {
		summary = CleanSummary(prompt, 280)
	}

	var compStamp any
	var revReq bool
	if doneAt.Valid && doneAt.String != "" && actStatus != "working" && actStatus != "pending" && pendingPrompt == nil {
		// Mirror completion_stamp format "<agent_done_at>:<answer_cursor>"
		var maxAssistantID int64
		_ = db.QueryRowContext(ctx, "SELECT COALESCE(MAX(id), 0) FROM events WHERE task_id=?", id).Scan(&maxAssistantID)
		cs := fmt.Sprintf("%s:%d", doneAt.String, maxAssistantID)
		compStamp = cs
		revReq = !revStamp.Valid || revStamp.String != cs
	}

	source := "hub"
	if scxName.Valid && scxName.String != "" {
		source = "terminal"
	}

	compact := map[string]any{
		"id":                        id,
		"title":                     titleVal,
		"project_id":                effPID,
		"project_name":              pName,
		"agent":                     agent,
		"source":                    source,
		"status":                    status,
		"activity_status":           actStatus,
		"archived_at":               strOrNil(archivedAt),
		"created_at":                createdAt,
		"updated_at":                updatedAt,
		"last_activity_at":          strOrNil(lastAct.String),
		"queued_count":              qCount,
		"pending_prompt":            pendingPrompt,
		"terminal_live":             false,
		"completion_stamp":          compStamp,
		"review_required":           revReq,
		"reviewed_completion_stamp": strOrNil(revStamp.String),
		"agent_done_at":             strOrNil(doneAt.String),
		"agent_done_summary":        strOrNil(doneSum.String),
		"error":                     strOrNil(errText),
		"model":                     strOrNil(model.String),
		"reasoning_effort":          strOrNil(reff.String),
		"service_tier":              strOrNil(tier.String),
		"permission_mode":           permMode,
		"read_only":                 readOnlyInt != 0,
		"session_name":              strOrNil(sessVal),
		"summary":                   strOrNil(summary),
		"attention_reason":          attnReason,
	}

	return &ConversationDetail{
		Compact:          compact,
		CheckpointText:   chkTxt.String,
		CheckpointAt:     nullStrPtr(chkAt),
		CheckpointSource: nullStrPtr(chkSrc),
		ExitCode:         nullIntPtr(ec),
		Branch:           nullStrPtr(branch),
		CommitSHA:        nullStrPtr(commitSHA),
		PRURL:            nullStrPtr(prURL),
		Worktree:         nullStrPtr(worktree),
	}, nil
}

type GetMessagesOpts struct {
	TaskID string
	Before *int64
	After  *int64
	Limit  int
}

type MessagesPage struct {
	Messages []map[string]any `json:"messages"`
	HasMore  bool             `json:"has_more"`
	Before   *int64           `json:"before"`
	Cursor   int64            `json:"cursor"`
}

func (s *Store) GetMessages(ctx context.Context, opts GetMessagesOpts) (*MessagesPage, error) {
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	var one int
	if err := db.QueryRowContext(ctx, "SELECT 1 FROM tasks WHERE id=?", opts.TaskID).Scan(&one); err != nil {
		if errors.Is(err, sql.ErrNoRows) {
			return nil, fmt.Errorf("%w: conversation %s", ErrNotFound, opts.TaskID)
		}
		return nil, err
	}

	imported := false
	if s.tableExists(ctx, db, "conversation_meta") {
		var np sql.NullString
		_ = db.QueryRowContext(ctx, "SELECT native_path FROM conversation_meta WHERE task_id=?", opts.TaskID).Scan(&np)
		imported = np.Valid
	}

	limit := opts.Limit
	if limit <= 0 {
		limit = 20
	}
	if limit > 100 {
		limit = 100
	}

	where := "task_id=?"
	args := []any{opts.TaskID}
	if opts.Before != nil {
		where += " AND id<?"
		args = append(args, *opts.Before)
	}
	if opts.After != nil {
		where += " AND id>?"
		args = append(args, *opts.After)
	}
	order := "DESC"
	if opts.After != nil {
		order = "ASC"
	}

	q := fmt.Sprintf("SELECT id, created_at, stream, text FROM events WHERE %s ORDER BY id %s LIMIT 101", where, order)
	rows, err := db.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	type rawEv struct {
		id        int64
		createdAt string
		stream    string
		text      string
	}
	var fetched []rawEv
	for rows.Next() {
		var r rawEv
		if err := rows.Scan(&r.id, &r.createdAt, &r.stream, &r.text); err != nil {
			return nil, err
		}
		fetched = append(fetched, r)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}

	hasMore := len(fetched) > 100
	if hasMore {
		fetched = fetched[:100]
	}
	if opts.After == nil {
		// Reverse descending order back to chronological ascending
		for i, j := 0, len(fetched)-1; i < j; i, j = i+1, j-1 {
			fetched[i], fetched[j] = fetched[j], fetched[i]
		}
	}

	msgs := make([]map[string]any, 0, len(fetched))
	for _, ev := range fetched {
		item := presentEvent(ev.stream, ev.text, imported)
		if item == nil {
			continue
		}
		txt, _ := item["text"].(string)
		if txt == "" {
			continue
		}
		if len(txt) > 12000 {
			txt = txt[:12000] + "\n[truncated]"
		}
		msgs = append(msgs, map[string]any{
			"id":         ev.id,
			"role":       item["role"],
			"text":       txt,
			"created_at": ev.createdAt,
			"kind":       item["kind"],
		})
	}
	if opts.Before == nil && opts.After == nil && len(msgs) > limit {
		msgs = msgs[len(msgs)-limit:]
	}

	var beforePtr *int64
	if len(fetched) > 0 && hasMore {
		b := fetched[0].id
		beforePtr = &b
	}
	var cursor int64
	if len(fetched) > 0 {
		cursor = fetched[len(fetched)-1].id
	} else if opts.After != nil {
		cursor = *opts.After
	}

	return &MessagesPage{
		Messages: msgs,
		HasMore:  hasMore,
		Before:   beforePtr,
		Cursor:   cursor,
	}, nil
}

// PresentEvent normalizes one raw event row for transcript display and search.
func PresentEvent(stream, text string, imported bool) map[string]any {
	return presentEvent(stream, text, imported)
}

func presentEvent(stream, text string, imported bool) map[string]any {
	if stream == "native" {
		var val map[string]any
		if err := json.Unmarshal([]byte(text), &val); err != nil || val == nil {
			return map[string]any{"role": "error", "text": "A saved activity event could not be read."}
		}
		role, _ := val["role"].(string)
		txt := strings.TrimSpace(fmt.Sprint(val["text"]))
		if (role == "user" || role == "assistant") && (txt == "SCX_READY" ||
			txt == "SCX bootstrap: reply exactly SCX_READY. Do not use tools or modify files." ||
			txt == "SAGENT_READY" ||
			txt == "SAGENT bootstrap: reply exactly SAGENT_READY. Do not use tools or modify files.") {
			return nil
		}
		return val
	}
	if imported && stream != "system" {
		return nil
	}
	if stream == "input" {
		return map[string]any{"role": "user", "text": text}
	}
	if stream == "system" {
		low := strings.ToLower(text)
		role := "activity"
		if strings.Contains(low, "error") || strings.Contains(low, "failed") {
			role = "error"
		}
		return map[string]any{"role": role, "text": text}
	}
	var val map[string]any
	if err := json.Unmarshal([]byte(text), &val); err != nil || val == nil {
		return map[string]any{"role": "activity", "text": text}
	}
	typ, _ := val["type"].(string)
	if typ == "item.completed" {
		if item, ok := val["item"].(map[string]any); ok {
			if item["type"] == "agent_message" {
				t, _ := item["text"].(string)
				return map[string]any{"role": "assistant", "text": t}
			}
		}
	}
	if val["event"] == "result" {
		res, _ := val["result"].(map[string]any)
		st := strings.ToUpper(strings.TrimSpace(strVal(res["status"])))
		resp := strVal(res["response"])
		if st != "" && st != "SUCCESS" && st != "COMPLETED" && st != "OK" {
			msg := strings.TrimSpace(resp)
			if msg == "" {
				msg = "Agent reported status " + st
			}
			return map[string]any{"role": "error", "text": msg}
		}
		if strings.TrimSpace(resp) != "" {
			return map[string]any{"role": "assistant", "text": resp}
		}
		return nil
	}
	if typ == "result" {
		_, hasErr := val["is_error"]
		_, hasSess := val["session_id"]
		if hasErr || hasSess {
			sub := strVal(val["subtype"])
			isErr, _ := val["is_error"].(bool)
			if isErr || strings.HasPrefix(sub, "error") {
				r := strVal(val["result"])
				if r == "" {
					r = "Agent error"
				}
				return map[string]any{"role": "error", "text": r}
			}
			return nil
		}
	}
	if val["error"] != nil || val["subtype"] == "error" {
		e := strVal(val["error"])
		if e == "" {
			e = "Agent error"
		}
		return map[string]any{"role": "error", "text": e}
	}
	for _, k := range []string{"finalText", "response", "result"} {
		if s, ok := val[k].(string); ok && strings.TrimSpace(s) != "" {
			return map[string]any{"role": "assistant", "text": s}
		}
	}
	if typ == "assistant" {
		if msg, ok := val["message"].(map[string]any); ok {
			if content, ok := msg["content"].([]any); ok {
				var texts []string
				for _, block := range content {
					if m, ok := block.(map[string]any); ok && m["type"] == "text" {
						if t, ok := m["text"].(string); ok && t != "" {
							texts = append(texts, t)
						}
					}
				}
				joined := strings.TrimSpace(strings.Join(texts, "\n"))
				if joined != "" {
					return map[string]any{"role": "assistant", "text": joined}
				}
			}
		}
	}
	return nil
}

func SearchWords(value string) []string {
	low := strings.ToLower(value)
	matches := searchWordRe.FindAllString(low, -1)
	seen := make(map[string]bool, len(matches))
	out := make([]string, 0, len(matches))
	for _, w := range matches {
		if !seen[w] {
			seen[w] = true
			out = append(out, w)
		}
	}
	return out
}

func searchSnippet(value string, terms []string, limit int) string {
	if limit <= 0 {
		limit = 280
	}
	cleaned := strings.TrimSpace(wsRe.ReplaceAllString(redact.Text(value), " "))
	termSet := make(map[string]bool, len(terms))
	for _, t := range terms {
		termSet[t] = true
	}
	startIdx := 0
	for _, loc := range searchWordRe.FindAllStringIndex(cleaned, -1) {
		word := strings.ToLower(cleaned[loc[0]:loc[1]])
		if termSet[word] {
			startIdx = loc[0]
			break
		}
	}
	start := max(0, startIdx-limit/3)
	end := min(len(cleaned), start+limit)
	prefix := ""
	if start > 0 {
		prefix = "…"
	}
	suffix := ""
	if end < len(cleaned) {
		suffix = "…"
	}
	return prefix + strings.TrimSpace(cleaned[start:end]) + suffix
}

func (s *Store) SearchConversations(ctx context.Context, q, projectID string, limit int) ([]map[string]any, error) {
	q = strings.TrimSpace(q)
	if q == "" || len(q) > 256 {
		return nil, fmt.Errorf("Search text must contain 1–256 characters")
	}
	projectID = strings.TrimSpace(projectID)
	if len(projectID) > 160 {
		return nil, fmt.Errorf("Invalid project filter")
	}
	if limit <= 0 {
		limit = 20
	}
	if limit > 50 {
		limit = 50
	}
	terms := SearchWords(q)
	if len(terms) == 0 || len(terms) > 12 {
		return nil, fmt.Errorf("Search text must contain 1–12 words")
	}

	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}

	quoted := make([]string, len(terms))
	for i, t := range terms {
		quoted[i] = `"` + strings.ReplaceAll(t, `"`, `""`) + `"`
	}
	matchQuery := strings.Join(quoted, " AND ")

	hasMeta := s.tableExists(ctx, db, "conversation_meta")
	hasEvFTS := s.tableExists(ctx, db, "conversation_events_fts")
	hasChkFTS := s.tableExists(ctx, db, "conversation_checkpoints_fts")

	projectExpr := "COALESCE(base_project.id, t.project_id, 'external')"
	projectNameExpr := "COALESCE(base_project.name, 'External')"
	if hasMeta {
		projectExpr = "CASE WHEN base_project.id LIKE 'terminal-%' THEN COALESCE(path_project.id,'external') ELSE COALESCE(base_project.id,NULLIF(m.project_id,''),t.project_id,'external') END"
		projectNameExpr = "CASE WHEN base_project.id LIKE 'terminal-%' THEN COALESCE(path_project.name,'External') ELSE COALESCE(base_project.name,'External') END"
	}

	var results []map[string]any
	if hasEvFTS && hasMeta {
		args := []any{matchQuery}
		filterSQL := projectExpr + " != 'harness-test'"
		if projectID != "" {
			filterSQL += " AND " + projectExpr + "=?"
			args = append(args, projectID)
		}
		sqlQuery := fmt.Sprintf(`
			SELECT e.id AS message_id, e.task_id, e.created_at, e.stream, e.text,
			       t.prompt, m.title, m.session_name, m.scx_name, m.native_path,
			       %s AS project_id, %s AS project_name
			FROM conversation_events_fts
			JOIN events e ON e.id=conversation_events_fts.rowid
			JOIN tasks t ON t.id=e.task_id
			LEFT JOIN conversation_meta m ON m.task_id=t.id
			LEFT JOIN projects base_project ON base_project.id=COALESCE(NULLIF(m.project_id,''),t.project_id)
			LEFT JOIN projects path_project ON base_project.id LIKE 'terminal-%%' AND path_project.path=t.project_path AND path_project.id NOT LIKE 'terminal-%%'
			WHERE conversation_events_fts MATCH ? AND %s
			ORDER BY e.id DESC LIMIT 200`, projectExpr, projectNameExpr, filterSQL)

		rows, qerr := db.QueryContext(ctx, sqlQuery, args...)
		if qerr == nil {
			for rows.Next() {
				var msgID int64
				var taskID, createdAt, stream, rawText, prompt, pid, pname string
				var mTitle, sessName, scxName, natPath sql.NullString
				if rows.Scan(&msgID, &taskID, &createdAt, &stream, &rawText, &prompt, &mTitle, &sessName, &scxName, &natPath, &pid, &pname) != nil {
					continue
				}
				item := presentEvent(stream, rawText, natPath.Valid)
				if item == nil {
					continue
				}
				role, _ := item["role"].(string)
				if role != "user" && role != "assistant" {
					continue
				}
				redacted := strings.TrimSpace(redact.Text(strVal(item["text"])))
				if !allTermsPresent(redacted, terms) {
					continue
				}
				results = append(results, map[string]any{
					"task_id":      taskID,
					"title":        firstNonEmpty(mTitle.String, sessName.String, scxName.String, CleanTitle(prompt)),
					"project_id":   pid,
					"project_name": pname,
					"source":       "message",
					"message_id":   msgID,
					"created_at":   createdAt,
					"role":         role,
					"snippet":      searchSnippet(redacted, terms, 280),
				})
				if len(results) >= limit {
					break
				}
			}
			rows.Close()
		}
	} else {
		// Fallback for minimal test databases without FTS5 tables
		likeArg := "%" + terms[0] + "%"
		args := []any{likeArg}
		where := "e.text LIKE ? AND COALESCE(t.project_id,'') != 'harness-test'"
		if projectID != "" {
			where += " AND t.project_id=?"
			args = append(args, projectID)
		}
		rows, qerr := db.QueryContext(ctx, `
			SELECT e.id, e.task_id, e.created_at, e.stream, e.text, t.prompt, COALESCE(t.project_id,'external'), COALESCE(p.name,'External')
			FROM events e
			JOIN tasks t ON t.id=e.task_id
			LEFT JOIN projects p ON p.id=t.project_id
			WHERE `+where+`
			ORDER BY e.id DESC LIMIT 200`, args...)
		if qerr == nil {
			for rows.Next() {
				var msgID int64
				var taskID, createdAt, stream, rawText, prompt, pid, pname string
				if rows.Scan(&msgID, &taskID, &createdAt, &stream, &rawText, &prompt, &pid, &pname) != nil {
					continue
				}
				item := presentEvent(stream, rawText, false)
				if item == nil {
					continue
				}
				role, _ := item["role"].(string)
				if role != "user" && role != "assistant" {
					continue
				}
				redacted := strings.TrimSpace(redact.Text(strVal(item["text"])))
				if !allTermsPresent(redacted, terms) {
					continue
				}
				results = append(results, map[string]any{
					"task_id":      taskID,
					"title":        CleanTitle(prompt),
					"project_id":   pid,
					"project_name": pname,
					"source":       "message",
					"message_id":   msgID,
					"created_at":   createdAt,
					"role":         role,
					"snippet":      searchSnippet(redacted, terms, 280),
				})
				if len(results) >= limit {
					break
				}
			}
			rows.Close()
		}
	}

	if hasChkFTS && hasMeta {
		args := []any{matchQuery}
		filterSQL := projectExpr + " != 'harness-test'"
		if projectID != "" {
			filterSQL += " AND " + projectExpr + "=?"
			args = append(args, projectID)
		}
		sqlQuery := fmt.Sprintf(`
			SELECT m.task_id, m.checkpoint_text, m.checkpoint_at, m.checkpoint_source_id, m.title, m.session_name, m.scx_name,
			       t.prompt, %s AS project_id, %s AS project_name
			FROM conversation_checkpoints_fts
			JOIN conversation_meta m ON m.rowid=conversation_checkpoints_fts.rowid
			JOIN tasks t ON t.id=m.task_id
			LEFT JOIN projects base_project ON base_project.id=COALESCE(NULLIF(m.project_id,''),t.project_id)
			LEFT JOIN projects path_project ON base_project.id LIKE 'terminal-%%' AND path_project.path=t.project_path AND path_project.id NOT LIKE 'terminal-%%'
			WHERE conversation_checkpoints_fts MATCH ? AND %s
			ORDER BY m.checkpoint_at DESC LIMIT 200`, projectExpr, projectNameExpr, filterSQL)

		if rows, qerr := db.QueryContext(ctx, sqlQuery, args...); qerr == nil {
			for rows.Next() {
				var taskID, chkTxt, prompt, pid, pname string
				var chkAt, mTitle, sessName, scxName sql.NullString
				var srcID sql.NullInt64
				if rows.Scan(&taskID, &chkTxt, &chkAt, &srcID, &mTitle, &sessName, &scxName, &prompt, &pid, &pname) != nil {
					continue
				}
				parts := strings.SplitN(chkTxt, "\n\n", 2)
				report := parts[len(parts)-1]
				if !allTermsPresent(report, terms) {
					continue
				}
				results = append(results, map[string]any{
					"task_id":      taskID,
					"title":        firstNonEmpty(mTitle.String, sessName.String, scxName.String, CleanTitle(prompt)),
					"project_id":   pid,
					"project_name": pname,
					"source":       "checkpoint",
					"message_id":   nullIntAny(srcID),
					"created_at":   chkAt.String,
					"role":         "assistant",
					"snippet":      searchSnippet(report, terms, 280),
				})
			}
			rows.Close()
		}
	}

	sort.Slice(results, func(i, j int) bool {
		return strVal(results[i]["created_at"]) > strVal(results[j]["created_at"])
	})
	unique := make([]map[string]any, 0, min(limit, len(results)))
	seen := make(map[string]bool)
	for _, hit := range results {
		key := fmt.Sprintf("%v|%v", hit["task_id"], hit["message_id"])
		if hit["message_id"] == nil {
			key = fmt.Sprintf("%v|%v", hit["task_id"], hit["source"])
		}
		if seen[key] {
			continue
		}
		seen[key] = true
		unique = append(unique, hit)
		if len(unique) >= limit {
			break
		}
	}
	return unique, nil
}

type AgentTreeOpts struct {
	RootTaskID      string
	IncludeFinished bool
	MaxDepth        int
	Limit           int
}

type treeNode struct {
	id             string
	parent         string
	title          string
	agent          string
	model          any
	status         string
	activityStatus any
	role           any
	kind           any
	done           bool
	summary        string
	updatedAt      string
	sessionName    any
	archived       bool
	err            any
}

func (s *Store) GetAgentTree(ctx context.Context, opts AgentTreeOpts) (map[string]any, error) {
	if opts.MaxDepth <= 0 {
		opts.MaxDepth = 6
	}
	if opts.Limit <= 0 {
		opts.Limit = 100
	}
	if opts.Limit > 200 {
		opts.Limit = 200
	}
	tasks, err := s.ListTasks(ctx)
	if err != nil {
		return nil, err
	}
	taskMap := make(map[string]TaskRecord, len(tasks))
	for _, t := range tasks {
		taskMap[t.ID] = t
	}

	nodes := make(map[string]*treeNode)
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	if s.tableExists(ctx, db, "conversation_meta") {
		rows, qerr := db.QueryContext(ctx, `
			SELECT m.task_id, m.parent_task_id, m.title, m.spawn_role, m.spawn_kind,
			       m.agent_done_at, m.agent_done_summary, m.last_summary, m.native_activity,
			       m.archived_at, m.session_name
			FROM conversation_meta m
			WHERE m.parent_task_id IS NOT NULL AND m.parent_task_id != ''`)
		if qerr == nil {
			for rows.Next() {
				var tid, parentID string
				var mTitle, role, kind, doneAt, doneSum, lastSum, natAct, mArch, sess sql.NullString
				if rows.Scan(&tid, &parentID, &mTitle, &role, &kind, &doneAt, &doneSum, &lastSum, &natAct, &mArch, &sess) != nil {
					continue
				}
				t, ok := taskMap[tid]
				if !ok {
					continue
				}
				done := isFinishedStatus(t.Status) || (doneAt.Valid && doneAt.String != "")
				sum := boundText(firstNonEmpty(doneSum.String, lastSum.String), 300)
				updated := firstNonEmpty(doneAt.String, ptrStr(t.FinishedAt), ptrStr(t.StartedAt), t.CreatedAt)
				archived := (t.ArchivedAt != nil && *t.ArchivedAt != "") || mArch.String != ""
				var errVal any
				if t.Error != nil && *t.Error != "" {
					errVal = boundText(*t.Error, 300)
				}
				nodes[tid] = &treeNode{
					id:             tid,
					parent:         parentID,
					title:          firstNonEmpty(mTitle.String, t.Title),
					agent:          t.Agent,
					model:          strPtrAny(t.Model),
					status:         t.Status,
					activityStatus: strOrNil(natAct.String),
					role:           strOrNil(role.String),
					kind:           strOrNil(kind.String),
					done:           done,
					summary:        sum,
					updatedAt:      updated,
					sessionName:    strOrNil(sess.String),
					archived:       archived,
					err:            errVal,
				}
			}
			rows.Close()
		}
	}

	taskNode := func(tid string) *treeNode {
		t, ok := taskMap[tid]
		if !ok {
			return &treeNode{id: tid, done: false}
		}
		var errVal any
		if t.Error != nil && *t.Error != "" {
			errVal = boundText(*t.Error, 300)
		}
		return &treeNode{
			id:        tid,
			title:     t.Title,
			agent:     t.Agent,
			model:     strPtrAny(t.Model),
			status:    t.Status,
			done:      isFinishedStatus(t.Status),
			updatedAt: firstNonEmpty(ptrStr(t.FinishedAt), ptrStr(t.StartedAt), t.CreatedAt),
			archived:  t.ArchivedAt != nil && *t.ArchivedAt != "",
			err:       errVal,
		}
	}

	children := make(map[string][]*treeNode)
	for _, n := range nodes {
		if n.parent != "" {
			children[n.parent] = append(children[n.parent], n)
		}
	}
	for k := range children {
		sort.Slice(children[k], func(i, j int) bool {
			return children[k][i].updatedAt < children[k][j].updatedAt
		})
	}

	hidden := func(n *treeNode) bool {
		return !opts.IncludeFinished && (n.archived || n.done)
	}
	var activeBelow func(string, int, map[string]bool) bool
	activeBelow = func(nid string, depth int, seen map[string]bool) bool {
		if seen[nid] || depth > opts.MaxDepth {
			return false
		}
		seen[nid] = true
		for _, c := range children[nid] {
			if !hidden(c) || activeBelow(c.id, depth+1, seen) {
				return true
			}
		}
		return false
	}

	nodeCount := 0
	truncated := false
	var build func(*treeNode, int) map[string]any
	build = func(n *treeNode, depth int) map[string]any {
		nodeCount++
		entry := map[string]any{
			"id":              n.id,
			"title":           n.title,
			"agent":           n.agent,
			"model":           n.model,
			"status":          n.status,
			"activity_status": n.activityStatus,
			"role":            n.role,
			"kind":            n.kind,
			"done":            n.done,
			"summary":         n.summary,
			"updated_at":      n.updatedAt,
			"session_name":    n.sessionName,
			"depth":           depth,
		}
		if n.err != nil {
			entry["error"] = n.err
		}
		var kids []*treeNode
		for _, c := range children[n.id] {
			if opts.IncludeFinished || !hidden(c) || activeBelow(c.id, 0, map[string]bool{}) {
				kids = append(kids, c)
			}
		}
		if len(kids) > 0 && depth < opts.MaxDepth {
			if nodeCount >= opts.Limit {
				truncated = true
			} else {
				builtKids := make([]map[string]any, 0, len(kids))
				for _, c := range kids {
					if nodeCount >= opts.Limit {
						truncated = true
						break
					}
					builtKids = append(builtKids, build(c, depth+1))
				}
				entry["children"] = builtKids
			}
		}
		return entry
	}

	var roots []*treeNode
	if opts.RootTaskID != "" {
		if n, ok := nodes[opts.RootTaskID]; ok {
			roots = []*treeNode{n}
		} else if _, ok := taskMap[opts.RootTaskID]; ok {
			roots = []*treeNode{taskNode(opts.RootTaskID)}
		} else {
			return nil, fmt.Errorf("%w: Unknown conversation: %s", ErrNotFound, opts.RootTaskID)
		}
	} else {
		parentSet := make(map[string]bool)
		var rootIDs []string
		for _, n := range nodes {
			if n.parent != "" && nodes[n.parent] == nil && !parentSet[n.parent] {
				parentSet[n.parent] = true
				rootIDs = append(rootIDs, n.parent)
			}
		}
		sort.Slice(rootIDs, func(i, j int) bool {
			ti, tj := taskMap[rootIDs[i]], taskMap[rootIDs[j]]
			return firstNonEmpty(ptrStr(ti.FinishedAt), ptrStr(ti.StartedAt), ti.CreatedAt) >
				firstNonEmpty(ptrStr(tj.FinishedAt), ptrStr(tj.StartedAt), tj.CreatedAt)
		})
		for _, rid := range rootIDs {
			roots = append(roots, taskNode(rid))
		}
	}

	trees := make([]map[string]any, 0, len(roots))
	for _, r := range roots {
		if nodeCount >= opts.Limit {
			truncated = true
			break
		}
		trees = append(trees, build(r, 0))
	}

	vis := "finished subagents without active descendants are hidden; set include_finished=true for an audit"
	if opts.IncludeFinished {
		vis = "finished and archived subagents included (explicit audit)"
	}
	return map[string]any{
		"trees":            trees,
		"roots":            len(trees),
		"nodes":            nodeCount,
		"truncated":        truncated,
		"include_finished": opts.IncludeFinished,
		"visibility":       vis,
		"collected_at":     utcNow(),
	}, nil
}

func (s *Store) ListWorktrees(ctx context.Context, includeFinished bool, limit int) ([]TaskRecord, int, error) {
	if limit <= 0 {
		limit = 10
	}
	if limit > 25 {
		limit = 25
	}
	tasks, err := s.ListTasks(ctx)
	if err != nil {
		return nil, 0, err
	}
	seen := make(map[string]bool)
	var candidates []TaskRecord
	for _, t := range tasks {
		if t.Worktree == nil || *t.Worktree == "" || seen[*t.Worktree] {
			continue
		}
		if !includeFinished && (isFinishedStatus(t.Status) || (t.ArchivedAt != nil && *t.ArchivedAt != "")) {
			continue
		}
		seen[*t.Worktree] = true
		candidates = append(candidates, t)
	}
	sort.Slice(candidates, func(i, j int) bool {
		ti := firstNonEmpty(ptrStr(candidates[i].FinishedAt), ptrStr(candidates[i].StartedAt), candidates[i].CreatedAt)
		tj := firstNonEmpty(ptrStr(candidates[j].FinishedAt), ptrStr(candidates[j].StartedAt), candidates[j].CreatedAt)
		return ti > tj
	})
	total := len(candidates)
	if len(candidates) > limit {
		candidates = candidates[:limit]
	}
	return candidates, total, nil
}

func computeActivityStatus(status, nativeAct string, hasHostedPrompt, dismissedAttn, hasImportErr bool) string {
	if hasHostedPrompt {
		return "pending"
	}
	switch status {
	case "running":
		if nativeAct == "pending" && !dismissedAttn {
			return "pending"
		}
		return "working"
	case "queued", "waiting":
		return "pending"
	case "failed", "blocked":
		return "blocked"
	}
	if hasImportErr {
		return "blocked"
	}
	if nativeAct == "pending" && !dismissedAttn {
		return "pending"
	}
	return "idle"
}

func computeAttentionReason(raw, actStatus, errText string) any {
	if raw != "" {
		var parsed map[string]any
		if json.Unmarshal([]byte(raw), &parsed) == nil && parsed != nil {
			return parsed
		}
		return map[string]any{"type": "attention", "text": raw}
	}
	if actStatus == "pending" {
		return map[string]any{"type": "pending", "text": "Agent is waiting for input."}
	}
	if actStatus == "blocked" {
		msg := errText
		if msg == "" {
			msg = "Agent is blocked."
		}
		return map[string]any{"type": "error", "text": msg}
	}
	return nil
}

func allTermsPresent(text string, terms []string) bool {
	if len(terms) == 0 {
		return true
	}
	words := SearchWords(text)
	have := make(map[string]bool, len(words))
	for _, w := range words {
		have[w] = true
	}
	for _, t := range terms {
		if !have[t] {
			return false
		}
	}
	return true
}

func isFinishedStatus(s string) bool {
	switch s {
	case "finished", "archived", "stopped", "failed":
		return true
	}
	return false
}

func utcNow() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05Z")
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func maxISO(a, b string) string {
	if a >= b {
		return a
	}
	return b
}

func strOrNil(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func nullStrPtr(ns sql.NullString) *string {
	if !ns.Valid {
		return nil
	}
	v := ns.String
	return &v
}

func nullStrAny(ns sql.NullString) any {
	if !ns.Valid {
		return nil
	}
	return ns.String
}

func nullIntPtr(ni sql.NullInt64) *int64 {
	if !ni.Valid {
		return nil
	}
	v := ni.Int64
	return &v
}

func nullIntAny(ni sql.NullInt64) any {
	if !ni.Valid {
		return nil
	}
	return ni.Int64
}

func ptrStr(p *string) string {
	if p == nil {
		return ""
	}
	return *p
}

func strPtrAny(p *string) any {
	if p == nil {
		return nil
	}
	return *p
}

func strVal(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	if n, ok := v.(int64); ok {
		return strconv.FormatInt(n, 10)
	}
	return fmt.Sprint(v)
}

func boundText(s string, limit int) string {
	if len(s) <= limit {
		return s
	}
	return s[:limit] + "\n[truncated]"
}
