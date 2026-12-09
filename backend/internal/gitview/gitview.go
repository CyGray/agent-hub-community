// Package gitview provides bounded, read-only Git views for task worktrees.
package gitview

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"

	"agent-hub/internal/redact"
)

const (
	commandTimeout    = 5 * time.Second
	maxCommandOutput  = 512 << 10
	maxErrorOutput    = 16 << 10
	maxFiles          = 2000
	maxCommits        = 20
	maxUntrackedBytes = 1 << 20
	maxUntrackedTotal = 8 << 20
	maxTaskResponse   = 8 << 20
)

// ErrUnsupportedEncoding means Git returned a path or diff that cannot be
// represented by the JSON API. The legacy worker can encode these via surrogateescape.
var ErrUnsupportedEncoding = errors.New("Git output contains invalid UTF-8")

type gitError string

func (e gitError) Error() string { return string(e) }

type commandResult struct {
	stdout, stderr []byte
	code           int
	timedOut       bool
	truncated      bool
}

type commandChunk struct {
	stream int
	data   []byte
	err    error
}

func runGit(ctx context.Context, cwd string, args []string, limit int) (commandResult, error) {
	command := append([]string{"--no-optional-locks", "--literal-pathspecs", "-C", cwd}, args...)
	cmd := exec.Command("git", command...)
	cmd.Dir = cwd
	cmd.Stdin = nil
	if runtime.GOOS != "windows" {
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return commandResult{}, gitError("Git is unavailable")
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return commandResult{}, gitError("Git is unavailable")
	}
	if err := cmd.Start(); err != nil {
		return commandResult{}, gitError("Git is unavailable")
	}
	chunks := make(chan commandChunk, 4)
	readDone := make(chan struct{})
	read := func(stream int, r io.Reader) {
		buf := make([]byte, 32<<10)
		for {
			n, err := r.Read(buf)
			if n > 0 {
				data := append([]byte(nil), buf[:n]...)
				select {
				case chunks <- commandChunk{stream: stream, data: data}:
				case <-readDone:
					return
				}
			}
			if err != nil {
				select {
				case chunks <- commandChunk{stream: stream, err: err}:
				case <-readDone:
				}
				return
			}
		}
	}
	go read(0, stdout)
	go read(1, stderr)

	cmdCtx, cancel := context.WithTimeout(ctx, commandTimeout)
	defer cancel()
	ctxDone := cmdCtx.Done()
	result := commandResult{}
	var outDone, errDone bool
	kill := func() {
		if cmd.Process == nil {
			return
		}
		if runtime.GOOS == "windows" {
			_ = cmd.Process.Kill()
		} else {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
	}
	var drainTimer *time.Timer
	var drain <-chan time.Time
	stopping := false
	stop := func() {
		kill()
		if !stopping {
			stopping = true
			drainTimer = time.NewTimer(500 * time.Millisecond)
			drain = drainTimer.C
		}
	}
	for !(outDone && errDone) {
		select {
		case chunk := <-chunks:
			if chunk.err != nil {
				if chunk.stream == 0 {
					outDone = true
				} else {
					errDone = true
				}
				continue
			}
			if chunk.stream == 0 {
				room := limit - len(result.stdout)
				if room > 0 {
					result.stdout = append(result.stdout, chunk.data[:min(room, len(chunk.data))]...)
				}
				if len(chunk.data) > room {
					result.truncated = true
					stop()
				}
			} else if room := maxErrorOutput - len(result.stderr); room > 0 {
				result.stderr = append(result.stderr, chunk.data[:min(room, len(chunk.data))]...)
			}
		case <-ctxDone:
			result.timedOut = errors.Is(cmdCtx.Err(), context.DeadlineExceeded)
			stop()
			ctxDone = nil
		case <-drain:
			_ = stdout.Close()
			_ = stderr.Close()
			outDone, errDone = true, true
			drain = nil
		}
	}
	if drainTimer != nil {
		drainTimer.Stop()
	}
	close(readDone)
	_ = stdout.Close()
	_ = stderr.Close()
	wait := make(chan error, 1)
	go func() { wait <- cmd.Wait() }()
	var waitErr error
	waitFinished := false
	select {
	case waitErr = <-wait:
		waitFinished = true
	case <-ctxDone:
		result.timedOut = errors.Is(cmdCtx.Err(), context.DeadlineExceeded)
		ctxDone = nil
		stop()
		select {
		case waitErr = <-wait:
			waitFinished = true
		case <-time.After(time.Second):
		}
	case <-time.After(time.Second):
		stop()
		select {
		case waitErr = <-wait:
			waitFinished = true
		case <-time.After(time.Second):
		}
	}
	if !waitFinished {
		result.code = 1
	} else if waitErr == nil {
		result.code = 0
	} else if exit, ok := waitErr.(*exec.ExitError); ok {
		result.code = exit.ExitCode()
	} else {
		result.code = 1
	}
	return result, nil
}

func validText(data []byte) (string, error) {
	if !utf8.Valid(data) {
		return "", ErrUnsupportedEncoding
	}
	return string(data), nil
}

func taskCWD(task map[string]any) (string, error) {
	for _, key := range []string{"cwd", "worktree", "project_path"} {
		value, ok := task[key]
		if !ok || value == nil || value == "" {
			continue
		}
		path, ok := value.(string)
		if !ok {
			return "", gitError(fmt.Sprintf("Invalid Git cwd in task field %q", key))
		}
		if path == "~" || strings.HasPrefix(path, "~/") {
			base, err := os.UserHomeDir()
			if err != nil {
				return "", gitError("Invalid Git cwd")
			}
			if path == "~" {
				path = base
			} else {
				path = filepath.Join(base, path[2:])
			}
		}
		abs, err := filepath.Abs(path)
		if err != nil {
			return "", gitError("Invalid Git cwd")
		}
		abs, err = filepath.EvalSymlinks(abs)
		if err != nil {
			abs = filepath.Clean(path)
			if !filepath.IsAbs(abs) {
				abs, _ = filepath.Abs(abs)
			}
		}
		info, err := os.Stat(abs)
		if err != nil || !info.IsDir() {
			return "", gitError("Invalid Git cwd")
		}
		return abs, nil
	}
	return "", gitError("Task has no cwd, worktree, or project_path")
}

func repoRoot(ctx context.Context, task map[string]any) (string, error) {
	cwd, err := taskCWD(task)
	if err != nil {
		return "", err
	}
	r, err := runGit(ctx, cwd, []string{"rev-parse", "--show-toplevel", "--is-inside-work-tree"}, 8<<10)
	if err != nil {
		return "", err
	}
	if r.timedOut {
		return "", gitError("Git validation timed out")
	}
	if r.code != 0 {
		detail, err := validText(r.stderr)
		if err != nil {
			return "", err
		}
		detail = strings.TrimSpace(detail)
		suffix := ""
		if detail != "" {
			suffix = ": " + detail
		}
		return "", gitError("Not a Git worktree: " + cwd + suffix)
	}
	text, err := validText(r.stdout)
	if err != nil {
		return "", err
	}
	lines := strings.Split(strings.TrimRight(text, "\n"), "\n")
	if len(lines) < 2 || strings.ToLower(strings.TrimSpace(lines[len(lines)-1])) != "true" {
		return "", gitError("Not a Git worktree")
	}
	root, err := filepath.Abs(lines[0])
	if err != nil {
		return "", gitError("Not a Git worktree: " + cwd)
	}
	if info, err := os.Stat(root); err != nil || !info.IsDir() {
		return "", gitError("Git worktree does not exist")
	}
	return root, nil
}

func check(r commandResult, action string, allowed ...int) error {
	if r.timedOut {
		return gitError("Git " + action + " timed out")
	}
	if r.truncated {
		return nil
	}
	if r.code == 0 {
		return nil
	}
	for _, code := range allowed {
		if r.code == code {
			return nil
		}
	}
	detail, err := validText(r.stderr)
	if err != nil {
		return err
	}
	detail = strings.TrimSpace(detail)
	suffix := fmt.Sprintf(" (exit %d)", r.code)
	if detail != "" {
		suffix = ": " + detail
	}
	return gitError("Git " + action + " failed" + suffix)
}

type statusEntry struct {
	path, code       string
	staged, unstaged bool
	oldPath          *string
}

func parseStatus(data []byte) ([]statusEntry, bool, error) {
	if !utf8.Valid(data) {
		return nil, false, ErrUnsupportedEncoding
	}
	records := bytes.Split(data, []byte{0})
	entries := make([]statusEntry, 0)
	truncated := false
	for i := 0; i < len(records)-1; {
		record := records[i]
		i++
		if len(record) == 0 {
			continue
		}
		if len(record) < 3 {
			truncated = true
			continue
		}
		code := string(record[:2])
		path := string(record[3:])
		var old *string
		if strings.ContainsAny(code, "RC") {
			if i >= len(records)-1 {
				truncated = true
				break
			}
			value := string(records[i])
			old = &value
			i++
		}
		entries = append(entries, statusEntry{path: path, code: code, staged: code[0] != '?' && code[0] != '!' && code[0] != ' ', unstaged: code[1] != '!' && code[1] != ' ', oldPath: old})
		if len(entries) >= maxFiles {
			for _, rest := range records[i : len(records)-1] {
				if len(rest) > 0 {
					truncated = true
					break
				}
			}
			break
		}
	}
	return entries, truncated, nil
}

type numstat struct {
	additions, deletions int
	binary               bool
}

func parseNumstat(data []byte) (map[string]numstat, error) {
	if !utf8.Valid(data) {
		return nil, ErrUnsupportedEncoding
	}
	out := make(map[string]numstat)
	for _, record := range bytes.Split(data, []byte{0}) {
		if len(record) == 0 {
			continue
		}
		fields := bytes.SplitN(record, []byte{'\t'}, 3)
		if len(fields) != 3 {
			continue
		}
		v := numstat{}
		v.binary = bytes.Equal(fields[0], []byte("-")) || bytes.Equal(fields[1], []byte("-"))
		if !v.binary {
			var err error
			v.additions, err = strconv.Atoi(string(fields[0]))
			if err != nil {
				return nil, gitError("invalid Git numstat output")
			}
			v.deletions, err = strconv.Atoi(string(fields[1]))
			if err != nil {
				return nil, gitError("invalid Git numstat output")
			}
		}
		out[string(fields[2])] = v
	}
	return out, nil
}

func numstats(ctx context.Context, root string, staged bool) (map[string]numstat, bool, error) {
	args := []string{"diff"}
	if staged {
		args = append(args, "--cached")
	}
	args = append(args, "--no-ext-diff", "--no-textconv", "--no-color", "--numstat", "--no-renames", "-z", "--")
	r, err := runGit(ctx, root, args, maxCommandOutput)
	if err != nil {
		return nil, true, err
	}
	if r.timedOut || r.code != 0 {
		return map[string]numstat{}, true, nil
	}
	values, err := parseNumstat(r.stdout)
	return values, r.truncated, err
}

func untrackedStats(root, path string, budget *int) (int, int, bool, bool, error) {
	limit := min(maxUntrackedBytes, *budget)
	if limit <= 0 {
		return 0, 0, false, true, nil
	}
	candidate := filepath.Join(root, filepath.FromSlash(path))
	resolved, err := filepath.EvalSymlinks(candidate)
	if os.IsNotExist(err) {
		return 0, 0, false, false, nil
	}
	if err != nil {
		return 0, 0, false, true, nil
	}
	relative, e := filepath.Rel(root, resolved)
	if e != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
		return 0, 0, false, true, nil
	}
	info, err := os.Stat(candidate)
	if err != nil {
		return 0, 0, false, true, nil
	}
	if !info.Mode().IsRegular() {
		return 0, 0, false, false, nil
	}
	f, err := os.Open(candidate)
	if err != nil {
		return 0, 0, false, true, nil
	}
	data, readErr := io.ReadAll(io.LimitReader(f, int64(limit+1)))
	_ = f.Close()
	*budget -= min(len(data), limit)
	if readErr != nil {
		return 0, 0, false, true, nil
	}
	truncated := len(data) > limit
	data = data[:min(len(data), limit)]
	if bytes.IndexByte(data[:min(8192, len(data))], 0) >= 0 {
		return 0, 0, true, truncated, nil
	}
	additions := bytes.Count(data, []byte{'\n'})
	if len(data) > 0 && data[len(data)-1] != '\n' {
		additions++
	}
	return additions, 0, false, truncated, nil
}

func kind(code string) string {
	if code == "??" {
		return "untracked"
	}
	if strings.Contains(code, "U") {
		return "unmerged"
	}
	if strings.Contains(code, "R") {
		return "renamed"
	}
	if strings.Contains(code, "C") {
		return "copied"
	}
	for _, v := range []struct{ code, name string }{{"A", "added"}, {"D", "deleted"}, {"T", "type_changed"}, {"M", "modified"}} {
		if strings.Contains(code, v.code) {
			return v.name
		}
	}
	return "changed"
}

func statusEntries(ctx context.Context, root string, path *string) ([]statusEntry, bool, error) {
	args := []string{"status", "--porcelain=v1", "-z", "--untracked-files=all"}
	if path != nil {
		args = append(args, "--", *path)
	}
	r, err := runGit(ctx, root, args, maxCommandOutput)
	if err != nil {
		return nil, false, err
	}
	if err = check(r, "status"); err != nil {
		return nil, false, err
	}
	entries, parsed, err := parseStatus(r.stdout)
	return entries, r.truncated || parsed, err
}

func branch(ctx context.Context, root string) (*string, error) {
	r, e := runGit(ctx, root, []string{"symbolic-ref", "--quiet", "--short", "HEAD"}, 1024)
	if e != nil {
		return nil, e
	}
	if r.timedOut {
		return nil, gitError("Git branch lookup timed out")
	}
	if r.code == 0 {
		s, e := validText(r.stdout)
		if e != nil {
			return nil, e
		}
		s = strings.TrimSpace(s)
		if s != "" {
			return &s, nil
		}
		return nil, nil
	}
	if r.code == 1 {
		return nil, nil
	}
	return nil, check(r, "branch lookup")
}
func head(ctx context.Context, root string) (*string, error) {
	r, e := runGit(ctx, root, []string{"rev-parse", "--verify", "HEAD"}, 1024)
	if e != nil {
		return nil, e
	}
	if r.timedOut {
		return nil, gitError("Git HEAD lookup timed out")
	}
	if r.code == 0 {
		s, e := validText(r.stdout)
		if e != nil {
			return nil, e
		}
		s = strings.TrimSpace(s)
		if s != "" {
			return &s, nil
		}
		return nil, nil
	}
	if r.code == 128 {
		return nil, nil
	}
	return nil, check(r, "HEAD lookup")
}

type commit struct {
	SHA      string `json:"sha"`
	ShortSHA string `json:"short_sha"`
	Subject  string `json:"subject"`
}

func commits(ctx context.Context, root string) ([]commit, bool, error) {
	r, e := runGit(ctx, root, []string{"log", fmt.Sprintf("--max-count=%d", maxCommits+1), "--no-decorate", "--no-color", "--format=%H%x00%h%x00%s%x00"}, maxCommandOutput)
	if e != nil {
		return nil, false, e
	}
	if r.timedOut || r.code != 0 {
		return []commit{}, r.timedOut, nil
	}
	if !utf8.Valid(r.stdout) {
		return nil, false, ErrUnsupportedEncoding
	}
	fields := bytes.Split(bytes.TrimRight(r.stdout, "\x00"), []byte{0})
	out := []commit{}
	for i := 0; i+2 < len(fields); i += 3 {
		out = append(out, commit{strings.TrimSpace(string(fields[i])), string(fields[i+1]), string(fields[i+2])})
	}
	truncated := r.truncated || len(out) > maxCommits
	if len(out) > maxCommits {
		out = out[:maxCommits]
	}
	return out, truncated, nil
}

func Status(ctx context.Context, task map[string]any) (map[string]any, error) {
	root, e := repoRoot(ctx, task)
	if e != nil {
		return nil, e
	}
	branch, e := branch(ctx, root)
	if e != nil {
		return nil, e
	}
	head, e := head(ctx, root)
	if e != nil {
		return nil, e
	}
	entries, truncated, e := statusEntries(ctx, root, nil)
	if e != nil {
		return nil, e
	}
	staged, st, e := numstats(ctx, root, true)
	if e != nil {
		return nil, e
	}
	unstaged, ut, e := numstats(ctx, root, false)
	if e != nil {
		return nil, e
	}
	truncated = truncated || st || ut
	files := make([]map[string]any, 0, len(entries))
	budget := maxUntrackedTotal
	for _, entry := range entries {
		adds, dels := 0, 0
		binary := false
		for _, stats := range []numstat{staged[entry.path], unstaged[entry.path]} {
			adds += stats.additions
			dels += stats.deletions
			binary = binary || stats.binary
		}
		if entry.oldPath != nil {
			for _, m := range []map[string]numstat{staged, unstaged} {
				v := m[*entry.oldPath]
				adds += v.additions
				dels += v.deletions
				binary = binary || v.binary
			}
		}
		if entry.code == "??" {
			var fileTruncated bool
			adds, dels, binary, fileTruncated, e = untrackedStats(root, entry.path, &budget)
			if e != nil {
				return nil, e
			}
			truncated = truncated || fileTruncated
		}
		files = append(files, map[string]any{"path": entry.path, "status": entry.code, "kind": kind(entry.code), "staged": entry.staged, "unstaged": entry.unstaged, "additions": adds, "deletions": dels, "binary": binary, "old_path": entry.oldPath})
	}
	commits, ct, e := commits(ctx, root)
	if e != nil {
		return nil, e
	}
	return map[string]any{"branch": branch, "head": head, "files": files, "commits": commits, "truncated": truncated || ct}, nil
}

func safePath(path string) error {
	if path == "" {
		return gitError("Git diff path must be a non-empty relative path")
	}
	if strings.IndexByte(path, 0) >= 0 || filepath.IsAbs(path) || filepath.VolumeName(path) != "" {
		return gitError("Git diff path must be a relative path")
	}
	for _, part := range strings.Split(path, "/") {
		if part == "" || part == "." || part == ".." {
			return gitError("Git diff path cannot contain traversal components")
		}
	}
	return nil
}

func Diff(ctx context.Context, task map[string]any, path string, staged bool) (map[string]any, error) {
	if e := safePath(path); e != nil {
		return nil, e
	}
	root, e := repoRoot(ctx, task)
	if e != nil {
		return nil, e
	}
	entries, _, e := statusEntries(ctx, root, &path)
	if e != nil {
		return nil, e
	}
	untracked := false
	for _, entry := range entries {
		if entry.path == path && entry.code == "??" {
			untracked = true
			break
		}
	}
	args := []string{"diff"}
	if staged {
		args = append(args, "--cached")
	}
	args = append(args, "--no-ext-diff", "--no-textconv", "--no-color", "--binary", "--", path)
	r, e := runGit(ctx, root, args, maxCommandOutput)
	if e != nil {
		return nil, e
	}
	if e = check(r, "diff"); e != nil {
		return nil, e
	}
	if !utf8.Valid(r.stdout) {
		return nil, ErrUnsupportedEncoding
	}
	if len(r.stdout) == 0 && untracked && !staged {
		r, e = runGit(ctx, root, []string{"diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color", "--binary", "--", "/dev/null", path}, maxCommandOutput)
		if e != nil {
			return nil, e
		}
		if e = check(r, "untracked diff", 1); e != nil {
			return nil, e
		}
		if !utf8.Valid(r.stdout) {
			return nil, ErrUnsupportedEncoding
		}
	}
	return map[string]any{"path": path, "staged": staged, "diff": string(r.stdout), "truncated": r.truncated || r.timedOut}, nil
}

type Handler struct {
	client   *http.Client
	fallback http.Handler
}

func New(client *http.Client, fallback http.Handler) *Handler {
	if client == nil {
		client = http.DefaultClient
	}
	return &Handler{client: client, fallback: fallback}
}
func Matches(r *http.Request) bool {
	if r == nil || r.Method != http.MethodGet {
		return false
	}
	p := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	return len(p) == 4 && p[0] == "api" && p[1] == "conversations" && p[2] != "" && p[3] == "git" || len(p) == 5 && p[0] == "api" && p[1] == "conversations" && p[2] != "" && p[3] == "git" && p[4] == "diff"
}
func (h *Handler) Matches(r *http.Request) bool { return Matches(r) }
func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !Matches(r) {
		http.NotFound(w, r)
		return
	}
	p := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	id, e := url.PathUnescape(p[2])
	if e != nil || id == "" {
		http.NotFound(w, r)
		return
	}
	task, e := h.task(r.Context(), id)
	if e != nil {
		if errors.Is(e, ErrUnsupportedEncoding) && h.fallback != nil {
			h.fallback.ServeHTTP(w, r)
			return
		}
		if resp, ok := e.(*upstreamError); ok {
			copyResponse(w, resp.status, resp.header, resp.body)
		} else {
			writeGitError(w, http.StatusBadGateway, e.Error())
		}
		return
	}
	var result map[string]any
	if len(p) == 4 {
		result, e = Status(r.Context(), task)
	} else {
		staged := r.URL.Query().Get("staged")
		if staged == "" {
			staged = "0"
		}
		if staged != "0" && staged != "1" {
			writeGitError(w, http.StatusBadRequest, "staged must be 0 or 1")
			return
		}
		path := r.URL.Query().Get("path")
		if !utf8.ValidString(path) && h.fallback != nil {
			h.fallback.ServeHTTP(w, r)
			return
		}
		result, e = Diff(r.Context(), task, path, staged == "1")
	}
	if errors.Is(e, ErrUnsupportedEncoding) && h.fallback != nil {
		h.fallback.ServeHTTP(w, r)
		return
	}
	if e != nil {
		writeGitError(w, http.StatusBadRequest, e.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(result)
}

type upstreamError struct {
	status int
	header http.Header
	body   []byte
}

func (e *upstreamError) Error() string { return "task lookup failed" }

func hasUnpairedSurrogate(raw json.RawMessage) bool {
	if len(raw) < 2 || raw[0] != '"' {
		return false
	}
	for i := 1; i < len(raw)-1; i++ {
		if raw[i] != '\\' {
			continue
		}
		i++
		if raw[i] != 'u' || i+4 >= len(raw) {
			continue
		}
		value, err := strconv.ParseUint(string(raw[i+1:i+5]), 16, 16)
		if err != nil {
			continue
		}
		if value >= 0xDC00 && value <= 0xDFFF {
			return true
		}
		if value >= 0xD800 && value <= 0xDBFF {
			if i+10 >= len(raw) || raw[i+5] != '\\' || raw[i+6] != 'u' {
				return true
			}
			low, err := strconv.ParseUint(string(raw[i+7:i+11]), 16, 16)
			if err != nil || low < 0xDC00 || low > 0xDFFF {
				return true
			}
			i += 10
		}
	}
	return false
}

func (h *Handler) task(ctx context.Context, id string) (map[string]any, error) {
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	req, e := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost/api/tasks/"+url.PathEscape(id), nil)
	if e != nil {
		return nil, e
	}
	req.Host = "localhost"
	resp, e := h.client.Do(req)
	if e != nil {
		return nil, e
	}
	defer resp.Body.Close()
	body, e := io.ReadAll(io.LimitReader(resp.Body, maxTaskResponse+1))
	if e != nil {
		return nil, e
	}
	if len(body) > maxTaskResponse {
		return nil, gitError("task response too large")
	}
	if !utf8.Valid(body) {
		return nil, ErrUnsupportedEncoding
	}
	var rawTask map[string]json.RawMessage
	if json.Unmarshal(body, &rawTask) == nil {
		for _, key := range []string{"cwd", "worktree", "project_path"} {
			if hasUnpairedSurrogate(rawTask[key]) {
				return nil, ErrUnsupportedEncoding
			}
		}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, &upstreamError{resp.StatusCode, resp.Header.Clone(), body}
	}
	var task map[string]any
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if e = decoder.Decode(&task); e != nil || task == nil {
		return nil, gitError("invalid task response")
	}
	return task, nil
}
func writeGitError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": redact.Text(message)})
}
func copyResponse(w http.ResponseWriter, status int, h http.Header, body []byte) {
	for key, values := range h {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write(body)
}
