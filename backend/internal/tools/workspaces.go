package tools

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"agent-hub/internal/store"
)

var (
	workspaceIDRe = regexp.MustCompile(`^ws-[a-f0-9]{16}$`)
	branchABRe    = regexp.MustCompile(`# branch\.ab \+(\d+) -(\d+)`)
)

func (e *Executor) workspaceRoot() string {
	if e.cfg.WorkspaceRoot != "" {
		abs, err := filepath.Abs(e.cfg.WorkspaceRoot)
		if err == nil {
			if r, rerr := filepath.EvalSymlinks(abs); rerr == nil {
				return r
			}
			return abs
		}
	}
	return filepath.Join(e.homeDir(), "agent-worktrees")
}

func (e *Executor) resolveOwnedWorkspace(ctx context.Context, ident Identity, rawID any, requirePath bool) (*store.CodingWorkspace, []map[string]any, string, error) {
	if strings.TrimSpace(ident.UID) == "" {
		return nil, nil, "", &ToolError{Message: "An authenticated account is required", Status: http.StatusUnauthorized}
	}
	wsID, err := requiredString(rawID, "workspace_id", 40)
	if err != nil {
		return nil, nil, "", err
	}
	if !workspaceIDRe.MatchString(wsID) {
		return nil, nil, "", &ToolError{Message: "workspace_id is malformed", Status: http.StatusNotFound}
	}
	rec, audit, err := e.store.GetCodingWorkspace(ctx, ident.UID, wsID)
	if err != nil {
		return nil, nil, "", &ToolError{Message: "Unknown workspace", Status: http.StatusNotFound}
	}
	managedRoot := e.workspaceRoot()
	stored, err := filepath.EvalSymlinks(rec.Path)
	if err != nil {
		stored = filepath.Clean(rec.Path)
	}
	if !isRelativeInside(managedRoot, stored) {
		return nil, nil, "", &ToolError{Message: "Workspace path is outside the managed root", Status: http.StatusConflict}
	}
	if requirePath {
		info, serr := os.Stat(stored)
		if serr != nil || !info.IsDir() {
			return nil, nil, "", &ToolError{Message: "Workspace path is unavailable; it may have been removed", Status: http.StatusConflict}
		}
		if _, gerr := os.Stat(filepath.Join(stored, ".git")); gerr != nil {
			return nil, nil, "", &ToolError{Message: "Workspace is not a Git worktree", Status: http.StatusConflict}
		}
	}
	return rec, audit, stored, nil
}

func runGitCommand(ctx context.Context, cwd string, argv []string, timeout time.Duration, maxBytes int) (string, string, int, bool, error) {
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.Command("git", append([]string{"-C", cwd}, argv...)...)
	cmd.Env = append(os.Environ(),
		"GIT_TERMINAL_PROMPT=0", "GIT_PAGER=cat", "PAGER=cat", "GIT_OPTIONAL_LOCKS=0", "LC_ALL=C", "LANG=C",
	)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	if err := cmd.Start(); err != nil {
		return "", "", -1, false, &ToolError{Message: "git is not installed on this host", Status: http.StatusInternalServerError}
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	timedOut := false
	var werr error
	select {
	case werr = <-done:
	case <-cctx.Done():
		timedOut = true
		if cmd.Process != nil {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
		werr = <-done
	}
	code := 0
	if werr != nil {
		if ee, ok := werr.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else {
			code = -1
		}
	}
	stdout := outBuf.String()
	truncated := len(stdout) > maxBytes
	if truncated {
		stdout = stdout[:maxBytes]
	}
	stderr := errBuf.String()
	if len(stderr) > 8_000 {
		stderr = stderr[len(stderr)-8_000:]
	}
	return redactSecretText(stdout), redactSecretText(stderr), code, truncated || timedOut, nil
}

func gitRev(ctx context.Context, cwd, ref string) string {
	out, _, code, _, err := runGitCommand(ctx, cwd, []string{"rev-parse", "--verify", ref + "^{commit}"}, 15*time.Second, 256)
	if err != nil || code != 0 {
		return ""
	}
	return strings.TrimSpace(out)
}

func workspaceSnapshot(ctx context.Context, root, baseCommit string) map[string]any {
	head := gitRev(ctx, root, "HEAD")
	brOut, _, brCode, _, _ := runGitCommand(ctx, root, []string{"rev-parse", "--abbrev-ref", "HEAD"}, 20*time.Second, 1000)
	var branch any
	var detached any
	if brCode == 0 {
		b := strings.TrimSpace(brOut)
		branch = b
		detached = b == "HEAD"
	}
	snap := map[string]any{
		"head_commit":   strOrNilAny(head),
		"branch":        branch,
		"detached":      detached,
		"clean":         nil,
		"changed_files": 0,
		"staged":        0,
		"modified":      0,
		"untracked":     0,
		"deleted":       0,
		"ahead":         nil,
		"behind":        nil,
		"upstream":      nil,
	}
	stOut, _, stCode, _, _ := runGitCommand(ctx, root, []string{"status", "--porcelain=v2", "--branch", "--untracked-files=normal", "-z"}, 30*time.Second, 200_000)
	if stCode == 0 {
		var staged, modified, untracked, deleted int
		for _, line := range strings.Split(stOut, "\x00") {
			if line == "" {
				continue
			}
			switch {
			case strings.HasPrefix(line, "# branch.upstream "):
				snap["upstream"] = strings.TrimPrefix(line, "# branch.upstream ")
			case strings.HasPrefix(line, "# branch.ab "):
				if m := branchABRe.FindStringSubmatch(line); m != nil {
					var a, b int
					fmt.Sscanf(m[1], "%d", &a)
					fmt.Sscanf(m[2], "%d", &b)
					snap["ahead"] = a
					snap["behind"] = b
				}
			case strings.HasPrefix(line, "1 ") || strings.HasPrefix(line, "2 "):
				fields := strings.Split(line, " ")
				xy := ".."
				if len(fields) > 1 && len(fields[1]) >= 2 {
					xy = fields[1]
				}
				if xy[0] != '.' && xy[0] != '?' {
					staged++
				}
				if xy[1] == 'D' || xy[1] == 'd' {
					deleted++
				} else if xy[1] != '.' && xy[1] != '?' {
					modified++
				}
			case strings.HasPrefix(line, "u "):
				modified++
			case strings.HasPrefix(line, "? "):
				untracked++
			}
		}
		changed := staged + modified + untracked + deleted
		snap["staged"] = staged
		snap["modified"] = modified
		snap["untracked"] = untracked
		snap["deleted"] = deleted
		snap["changed_files"] = changed
		snap["clean"] = changed == 0
	}
	if baseCommit != "" {
		cOut, _, cCode, _, _ := runGitCommand(ctx, root, []string{"rev-list", "--left-right", "--count", baseCommit + "...HEAD"}, 30*time.Second, 1000)
		if cCode == 0 {
			parts := strings.Fields(cOut)
			if len(parts) >= 2 {
				var l, r int
				if _, err1 := fmt.Sscanf(parts[0], "%d", &l); err1 == nil {
					if _, err2 := fmt.Sscanf(parts[1], "%d", &r); err2 == nil {
						snap["commits_behind_base"] = l
						snap["commits_ahead_of_base"] = r
					}
				}
			}
		}
	}
	return snap
}

func describeWorkspace(ctx context.Context, rec store.CodingWorkspace, checkGit bool) map[string]any {
	info, serr := os.Stat(rec.Path)
	_, gerr := os.Stat(filepath.Join(rec.Path, ".git"))
	exists := serr == nil && info.IsDir() && gerr == nil
	out := map[string]any{
		"workspace_id": rec.WorkspaceID,
		"owner_uid":    rec.OwnerUID,
		"project_id":   rec.ProjectID,
		"project_name": strPtrOrNilAny(rec.ProjectName),
		"path":         rec.Path,
		"branch":       rec.Branch,
		"base_ref":     rec.BaseRef,
		"base_commit":  rec.BaseCommit,
		"remote":       strPtrOrNilAny(rec.Remote),
		"status":       rec.Status,
		"exists":       exists,
		"created_at":   rec.CreatedAt,
		"updated_at":   rec.UpdatedAt,
	}
	if checkGit && exists {
		for k, v := range workspaceSnapshot(ctx, rec.Path, rec.BaseCommit) {
			out[k] = v
		}
	} else if !exists {
		out["clean"] = nil
	}
	return out
}

func (e *Executor) listCodingWorkspaces(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	if strings.TrimSpace(ident.UID) == "" {
		return nil, &ToolError{Message: "An authenticated account is required", Status: http.StatusUnauthorized}
	}
	pid := optString(args, "project_id")
	limit, err := clampInt(args["limit"], 20, 1, 50)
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
	includeMissing, _, err := optBool(args, "include_missing")
	if err != nil {
		return nil, err
	}
	records, err := e.store.ListCodingWorkspaces(ctx, ident.UID, pid, includeMissing, limit)
	if err != nil {
		return nil, err
	}
	items := make([]map[string]any, 0, len(records))
	for _, r := range records {
		items = append(items, describeWorkspace(ctx, r, checkDirty))
	}
	return map[string]any{
		"workspaces": items,
		"returned":   len(items),
		"limit":      limit,
		"note":       "Workspaces are never deleted automatically; removal is a deliberate human action.",
	}, nil
}

func (e *Executor) getCodingWorkspace(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, audit, _, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], false)
	if err != nil {
		return nil, err
	}
	desc := describeWorkspace(ctx, *rec, true)
	if len(audit) > 10 {
		audit = audit[:10]
	}
	if audit == nil {
		audit = []map[string]any{}
	}
	desc["recent_operations"] = audit
	return desc, nil
}

func (e *Executor) workspaceGitStatus(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	filesLimit, err := clampInt(args["files_limit"], 50, 0, 200)
	if err != nil {
		return nil, err
	}
	snap := workspaceSnapshot(ctx, root, rec.BaseCommit)
	files := []map[string]any{}
	if filesLimit > 0 {
		out, _, code, _, gerr := runGitCommand(ctx, root, []string{"status", "--porcelain=v2", "--untracked-files=normal", "-z"}, 30*time.Second, 200_000)
		if gerr == nil && code == 0 {
			for _, line := range strings.Split(out, "\x00") {
				if line == "" {
					continue
				}
				switch {
				case strings.HasPrefix(line, "1 "):
					fields := strings.SplitN(line, " ", 9)
					if len(fields) >= 9 {
						files = append(files, map[string]any{"status": fields[1], "path": fields[8]})
					}
				case strings.HasPrefix(line, "2 "):
					fields := strings.SplitN(line, " ", 10)
					if len(fields) >= 10 {
						files = append(files, map[string]any{"status": fields[1], "path": fields[9]})
					}
				case strings.HasPrefix(line, "u "):
					fields := strings.SplitN(line, " ", 11)
					files = append(files, map[string]any{"status": "unmerged", "path": fields[len(fields)-1]})
				case strings.HasPrefix(line, "? "):
					files = append(files, map[string]any{"status": "untracked", "path": line[2:]})
				}
				if len(files) >= filesLimit {
					break
				}
			}
		}
	}
	snap["workspace_id"] = rec.WorkspaceID
	snap["base_commit"] = rec.BaseCommit
	snap["files"] = files
	snap["files_truncated"] = len(files) >= filesLimit && filesLimit > 0
	return snap, nil
}

func (e *Executor) workspaceGitDiff(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	p := strings.TrimSpace(optString(args, "path"))
	staged, _, err := optBool(args, "staged")
	if err != nil {
		return nil, err
	}
	unified, err := clampInt(args["unified"], 3, 0, 20)
	if err != nil {
		return nil, err
	}
	base := strings.TrimSpace(optString(args, "base"))
	argv := []string{"diff", "--no-color", "--no-ext-diff", fmt.Sprintf("--unified=%d", unified)}
	if staged {
		argv = append(argv, "--staged")
	}
	if base != "" {
		ref := base
		if base == "@base" {
			ref = rec.BaseCommit
		}
		commit := gitRev(ctx, root, ref)
		if commit == "" {
			return nil, &ToolError{Message: "base does not resolve to a commit: " + base, Status: http.StatusConflict}
		}
		argv = append(argv, commit)
	}
	if p != "" {
		target, cerr := resolveConfinedPath(root, p, false, "workspace")
		if cerr != nil {
			return nil, cerr
		}
		rel := relSlash(root, target)
		if isSecretPath(rel) {
			return nil, &ToolError{Message: "Credential-shaped files are not exposed by workspace tools", Status: http.StatusForbidden}
		}
		argv = append(argv, "--", rel)
	}
	out, stderr, code, cut, gerr := runGitCommand(ctx, root, argv, 60*time.Second, 200_000)
	if gerr != nil {
		return nil, gerr
	}
	if code != 0 && code != 1 {
		return nil, &ToolError{Message: "git diff failed: " + stderr, Status: http.StatusConflict}
	}
	return map[string]any{
		"workspace_id": rec.WorkspaceID,
		"path":         p,
		"staged":       staged,
		"base_commit":  rec.BaseCommit,
		"diff":         out,
		"truncated":    cut,
		"empty":        strings.TrimSpace(out) == "",
	}, nil
}

func (e *Executor) workspaceGitLog(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 20, 1, 100)
	if err != nil {
		return nil, err
	}
	p := strings.TrimSpace(optString(args, "path"))
	argv := []string{"log", fmt.Sprintf("-n%d", limit), "--no-color", "--format=%H%x00%h%x00%an%x00%ae%x00%aI%x00%s%x00"}
	if p != "" {
		target, cerr := resolveConfinedPath(root, p, false, "workspace")
		if cerr != nil {
			return nil, cerr
		}
		rel := relSlash(root, target)
		if isSecretPath(rel) {
			return nil, &ToolError{Message: "Credential-shaped files are not exposed by workspace tools", Status: http.StatusForbidden}
		}
		argv = append(argv, "--", rel)
	}
	out, stderr, code, cut, gerr := runGitCommand(ctx, root, argv, 45*time.Second, 200_000)
	if gerr != nil {
		return nil, gerr
	}
	if code != 0 {
		return nil, &ToolError{Message: "git log failed: " + stderr, Status: http.StatusConflict}
	}
	fields := strings.Split(out, "\x00")
	commits := []map[string]any{}
	for i := 0; i+5 < len(fields); i += 6 {
		sha := strings.TrimSpace(fields[i])
		if sha == "" {
			continue
		}
		commits = append(commits, map[string]any{
			"commit": sha, "short": strings.TrimSpace(fields[i+1]),
			"author": fields[i+2], "email": fields[i+3], "date": fields[i+4], "subject": fields[i+5],
		})
	}
	return map[string]any{
		"workspace_id": rec.WorkspaceID,
		"branch":       rec.Branch,
		"commits":      commits,
		"returned":     len(commits),
		"truncated":    cut || len(commits) >= limit,
	}, nil
}

func (e *Executor) workspaceGitBranch(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	out, stderr, code, _, gerr := runGitCommand(ctx, root, []string{"branch", "--list", "--format=%(refname:short)%00%(objectname)%00%(HEAD)"}, 20*time.Second, 40_000)
	if gerr != nil {
		return nil, gerr
	}
	if code != 0 {
		return nil, &ToolError{Message: "git branch failed: " + stderr, Status: http.StatusConflict}
	}
	branches := []map[string]any{}
	for _, line := range strings.Split(out, "\n") {
		parts := strings.Split(line, "\x00")
		if len(parts) < 3 || strings.TrimSpace(parts[0]) == "" {
			continue
		}
		branches = append(branches, map[string]any{
			"name":    parts[0],
			"commit":  parts[1],
			"current": parts[2] == "*",
		})
	}
	trunc := len(branches) > 200
	if trunc {
		branches = branches[:200]
	}
	return map[string]any{
		"workspace_id": rec.WorkspaceID,
		"branch":       rec.Branch,
		"branches":     branches,
		"truncated":    trunc,
	}, nil
}

func (e *Executor) workspaceListFiles(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	base, err := resolveConfinedPath(root, optString(args, "path"), true, "workspace")
	if err != nil {
		return nil, err
	}
	if info, serr := os.Stat(base); serr != nil || !info.IsDir() {
		return nil, &ToolError{Message: "path must be a directory", Status: http.StatusBadRequest}
	}
	depth, err := clampInt(args["depth"], 1, 1, 10)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 200, 1, 500)
	if err != nil {
		return nil, err
	}
	offset, err := clampInt(args["offset"], 0, 0, 100_000)
	if err != nil {
		return nil, err
	}
	pattern := strings.TrimSpace(optString(args, "glob"))
	kind := optString(args, "kind")
	if kind == "" {
		kind = "all"
	}
	if kind != "all" && kind != "file" && kind != "directory" {
		return nil, &ToolError{Message: "kind must be all, file or directory", Status: http.StatusBadRequest}
	}
	incHidden, _, err := optBool(args, "include_hidden")
	if err != nil {
		return nil, err
	}
	incSym, hasSym, err := optBool(args, "include_symlinks")
	if err != nil {
		return nil, err
	}
	if !hasSym {
		incSym = true
	}
	entries, _, truncated := listDirEntries(root, base, depth, pattern, kind, incHidden, incSym, "symlink_target_inside_workspace")
	start := min(offset, len(entries))
	end := min(len(entries), start+limit)
	page := entries[start:end]
	if page == nil {
		page = []map[string]any{}
	}
	return map[string]any{
		"workspace_id": rec.WorkspaceID,
		"path":         relSlash(root, base),
		"depth":        depth,
		"kind":         kind,
		"entries":      page,
		"returned":     len(page),
		"offset":       offset,
		"limit":        limit,
		"truncated":    truncated || start+len(page) < len(entries),
	}, nil
}

func (e *Executor) workspaceReadFile(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File access is disabled for this gateway", Status: http.StatusForbidden}
	}
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	pStr, err := requiredString(args["path"], "path", 4096)
	if err != nil {
		return nil, err
	}
	target, err := resolveConfinedPath(root, pStr, true, "workspace")
	if err != nil {
		return nil, err
	}
	rel := relSlash(root, target)
	if isSecretPath(rel) {
		return nil, &ToolError{Message: "Credential-shaped files are not exposed by workspace tools", Status: http.StatusForbidden}
	}
	offset, err := clampInt(args["offset"], 1, 1, 10_000_000)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 2000, 1, 5000)
	if err != nil {
		return nil, err
	}
	res, err := e.readTextFile(target, offset, limit)
	if err != nil {
		return nil, err
	}
	raw, _ := os.ReadFile(target)
	sum := sha256.Sum256(raw)
	res["workspace_id"] = rec.WorkspaceID
	res["path"] = rel
	res["sha256"] = hex.EncodeToString(sum[:])
	res["sensitive"] = false
	return res, nil
}

func (e *Executor) workspaceSearchFiles(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	rgBin, err := exec.LookPath("rg")
	if err != nil {
		return nil, &ToolError{Message: "ripgrep is not installed on this host", Status: http.StatusInternalServerError}
	}
	base, err := resolveConfinedPath(root, optString(args, "path"), true, "workspace")
	if err != nil {
		return nil, err
	}
	if info, serr := os.Stat(base); serr != nil || !info.IsDir() {
		return nil, &ToolError{Message: "path must be a directory", Status: http.StatusBadRequest}
	}
	query := optString(args, "query")
	pattern := optString(args, "glob")
	caseSens, _, err := optBool(args, "case_sensitive")
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["max_results"], 50, 1, 200)
	if err != nil {
		return nil, err
	}
	res, err := runRipgrep(ctx, rgBin, base, query, pattern, caseSens, limit, root)
	if err != nil {
		return nil, err
	}
	res["workspace_id"] = rec.WorkspaceID
	res["query"] = nil
	if query != "" {
		res["query"] = query
	}
	res["path"] = relSlash(root, base)
	return res, nil
}

func (e *Executor) workspaceCodegraphStatus(ctx context.Context, args map[string]any, ident Identity) (map[string]any, error) {
	rec, _, root, err := e.resolveOwnedWorkspace(ctx, ident, args["workspace_id"], true)
	if err != nil {
		return nil, err
	}
	res, err := e.codegraphStatusForRoot(ctx, rec.ProjectID, root)
	if err != nil {
		return nil, err
	}
	res["workspace_id"] = rec.WorkspaceID
	res["head_commit"] = strOrNilAny(gitRev(ctx, root, "HEAD"))
	return res, nil
}
