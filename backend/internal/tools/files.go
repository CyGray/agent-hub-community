package tools

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strings"
	"syscall"
	"time"
)

var (
	secretNames = map[string]bool{
		".env": true, ".netrc": true, ".pgpass": true, ".htpasswd": true,
		"id_rsa": true, "id_dsa": true, "id_ecdsa": true, "id_ed25519": true,
		"credentials": true, "credentials.json": true, "secrets.json": true, "service-account.json": true,
	}
	secretSuffixes = []string{".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"}
	secretAllowed  = map[string]bool{
		".env.example": true, ".env.sample": true, ".env.template": true, ".env.dist": true,
	}
	codegraphModes  = []string{"explore", "query", "files", "node", "callers", "callees", "impact", "context"}
	hex64Re         = regexp.MustCompile(`^[A-Fa-f0-9]{64}$`)
	winDrivePrefix  = regexp.MustCompile(`^[A-Za-z]:[\\/]`)
	secretPatterns  = []*regexp.Regexp{
		regexp.MustCompile(`\bsk-[A-Za-z0-9_-]{8,}`),
		regexp.MustCompile(`\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}`),
		regexp.MustCompile(`\bxox[abprs]-[A-Za-z0-9-]{10,}`),
		regexp.MustCompile(`\bwhsec_[A-Za-z0-9+/=]{16,}`),
		regexp.MustCompile(`(?i)\bbearer\s+[A-Za-z0-9._-]{20,}`),
		regexp.MustCompile(`(?i)\b(?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*["']?[A-Za-z0-9_./+=-]{16,}`),
	}
)

func redactSecretText(s string) string {
	for _, re := range secretPatterns {
		s = re.ReplaceAllString(s, "[redacted]")
	}
	return s
}

func isSecretPath(rel string) bool {
	parts := strings.Split(filepath.ToSlash(rel), "/")
	if len(parts) == 0 {
		return false
	}
	name := strings.ToLower(parts[len(parts)-1])
	if secretAllowed[name] {
		return false
	}
	if secretNames[name] {
		return true
	}
	for _, p := range parts {
		low := strings.ToLower(p)
		if low == ".ssh" || low == ".aws" || low == ".gnupg" {
			return true
		}
	}
	for _, suf := range secretSuffixes {
		if strings.HasSuffix(name, suf) {
			return true
		}
	}
	return false
}

func isRelativeInside(root, target string) bool {
	rel, err := filepath.Rel(root, target)
	if err != nil {
		return false
	}
	return rel == "." || (rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)))
}

func (e *Executor) homeDir() string {
	if e.cfg.HomeDir != "" {
		return e.cfg.HomeDir
	}
	h, _ := os.UserHomeDir()
	return h
}

func (e *Executor) resolveHostPath(raw string, mustExist bool) (string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "", &ToolError{Message: "path is required", Status: http.StatusBadRequest}
	}
	home := e.homeDir()
	var cand string
	if trimmed == "~" {
		cand = home
	} else if strings.HasPrefix(trimmed, "~/") {
		cand = filepath.Join(home, trimmed[2:])
	} else if filepath.IsAbs(trimmed) {
		cand = filepath.Clean(trimmed)
	} else {
		cand = filepath.Join(home, trimmed)
	}
	if resolved, err := filepath.EvalSymlinks(cand); err == nil {
		cand = resolved
	} else if mustExist {
		return "", &ToolError{Message: "Path not found: " + trimmed, Status: http.StatusNotFound}
	} else {
		// Resolve parent if creating a new file
		if parentResolved, perr := filepath.EvalSymlinks(filepath.Dir(cand)); perr == nil {
			cand = filepath.Join(parentResolved, filepath.Base(cand))
		}
	}
	if mustExist {
		if _, err := os.Stat(cand); err != nil {
			return "", &ToolError{Message: "Path not found: " + trimmed, Status: http.StatusNotFound}
		}
	}
	return cand, nil
}

func (e *Executor) projectRoot(ctx context.Context, rawID any) (string, string, error) {
	pid, err := requiredString(rawID, "project_id", 200)
	if err != nil {
		return "", "", err
	}
	proj, err := e.store.GetProject(ctx, pid)
	if err != nil || proj == nil {
		return "", "", &ToolError{Message: "Unknown project: " + pid, Status: http.StatusNotFound}
	}
	if proj.Path == "" || !filepath.IsAbs(proj.Path) {
		return "", "", &ToolError{Message: "Project checkout path is not absolute", Status: http.StatusInternalServerError}
	}
	resolved, err := filepath.EvalSymlinks(proj.Path)
	if err != nil {
		return "", "", &ToolError{Message: "Project checkout is not available: " + pid, Status: http.StatusConflict}
	}
	info, err := os.Stat(resolved)
	if err != nil || !info.IsDir() {
		return "", "", &ToolError{Message: "Project checkout is not available: " + pid, Status: http.StatusConflict}
	}
	if resolved == "/" || resolved == e.homeDir() {
		return "", "", &ToolError{Message: "Project checkout path is not a usable root", Status: http.StatusInternalServerError}
	}
	return pid, resolved, nil
}

func resolveConfinedPath(root, raw string, mustExist bool, scopeName string) (string, error) {
	raw = strings.TrimSpace(raw)
	if strings.HasPrefix(raw, "/") || strings.HasPrefix(raw, "~") || winDrivePrefix.MatchString(raw) {
		return "", &ToolError{Message: "path must be relative to the " + scopeName + " root", Status: http.StatusBadRequest}
	}
	cand := root
	if raw != "" {
		cand = filepath.Join(root, raw)
	}
	resolved, err := filepath.EvalSymlinks(cand)
	if err != nil {
		if mustExist || !errors.Is(err, os.ErrNotExist) {
			if errors.Is(err, os.ErrNotExist) {
				disp := raw
				if disp == "" {
					disp = "."
				}
				return "", &ToolError{Message: "Path not found: " + disp, Status: http.StatusNotFound}
			}
			return "", &ToolError{Message: "Path could not be resolved", Status: http.StatusBadRequest}
		}
		// Resolve existing ancestor
		resolved = filepath.Clean(cand)
	}
	if !isRelativeInside(root, resolved) {
		return "", &ToolError{Message: "Path escapes the " + scopeName + " root", Status: http.StatusForbidden}
	}
	if mustExist {
		if _, err := os.Stat(resolved); err != nil {
			disp := raw
			if disp == "" {
				disp = "."
			}
			return "", &ToolError{Message: "Path not found: " + disp, Status: http.StatusNotFound}
		}
	}
	return resolved, nil
}

func relSlash(root, p string) string {
	if p == root {
		return ""
	}
	r, err := filepath.Rel(root, p)
	if err != nil || r == "." {
		return ""
	}
	return filepath.ToSlash(r)
}

func (e *Executor) readTextFile(path string, offset, limit int) (map[string]any, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, &ToolError{Message: "Path not found: " + path, Status: http.StatusNotFound}
	}
	if !info.Mode().IsRegular() {
		return nil, &ToolError{Message: "path is not a regular file", Status: http.StatusBadRequest}
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusForbidden}
	}
	defer f.Close()

	maxRead := e.cfg.MaxReadBytes
	buf, err := io.ReadAll(io.LimitReader(f, int64(maxRead)+1))
	if err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusInternalServerError}
	}
	sniffLen := min(len(buf), 8192)
	if bytes.IndexByte(buf[:sniffLen], 0) >= 0 {
		return nil, &ToolError{Message: "Binary files cannot be read as text", Status: http.StatusUnsupportedMediaType}
	}
	truncated := len(buf) > maxRead
	if truncated {
		buf = buf[:maxRead]
	}
	text := strings.ReplaceAll(string(buf), "\r\n", "\n")
	lines := strings.Split(text, "\n")
	if len(lines) > 0 && lines[len(lines)-1] == "" && strings.HasSuffix(text, "\n") {
		lines = lines[:len(lines)-1]
	}
	if text == "" {
		lines = []string{}
	}
	startIdx := min(offset-1, len(lines))
	endIdx := min(len(lines), startIdx+limit)
	selected := lines[startIdx:endIdx]

	return map[string]any{
		"path":           path,
		"start_line":     offset,
		"lines_returned": len(selected),
		"content":        strings.Join(selected, "\n"),
		"truncated":      truncated || endIdx < len(lines),
		"size":           info.Size(),
	}, nil
}

func (e *Executor) readFile(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	offset, err := clampInt(args["offset"], 1, 1, 10_000_000)
	if err != nil {
		return nil, err
	}
	limit, err := clampInt(args["limit"], 2000, 1, 5000)
	if err != nil {
		return nil, err
	}
	pidRaw := optString(args, "project_id")
	if pidRaw == "" {
		pStr, err := requiredString(args["path"], "path", 4096)
		if err != nil {
			return nil, err
		}
		target, err := e.resolveHostPath(pStr, true)
		if err != nil {
			return nil, err
		}
		return e.readTextFile(target, offset, limit)
	}
	pid, root, err := e.projectRoot(ctx, pidRaw)
	if err != nil {
		return nil, err
	}
	pStr, err := requiredString(args["path"], "path", 4096)
	if err != nil {
		return nil, err
	}
	target, err := resolveConfinedPath(root, pStr, true, "project")
	if err != nil {
		return nil, err
	}
	rel := relSlash(root, target)
	if isSecretPath(rel) {
		return nil, &ToolError{Message: "Credential-shaped files are not exposed by project tools", Status: http.StatusForbidden}
	}
	res, err := e.readTextFile(target, offset, limit)
	if err != nil {
		return nil, err
	}
	raw, err := os.ReadFile(target)
	if err == nil {
		sum := sha256.Sum256(raw)
		res["sha256"] = hex.EncodeToString(sum[:])
	}
	res["path"] = rel
	res["project_id"] = pid
	return res, nil
}

func (e *Executor) listFiles(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	pid, root, err := e.projectRoot(ctx, args["project_id"])
	if err != nil {
		return nil, err
	}
	base, err := resolveConfinedPath(root, optString(args, "path"), true, "project")
	if err != nil {
		return nil, err
	}
	bInfo, err := os.Stat(base)
	if err != nil || !bInfo.IsDir() {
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

	entries, scanned, truncated := listDirEntries(root, base, depth, pattern, kind, incHidden, incSym, "symlink_target_inside_project")
	_ = scanned
	start := min(offset, len(entries))
	end := min(len(entries), start+limit)
	page := entries[start:end]
	if page == nil {
		page = []map[string]any{}
	}
	return map[string]any{
		"project_id": pid,
		"path":       relSlash(root, base),
		"depth":      depth,
		"kind":       kind,
		"entries":    page,
		"returned":   len(page),
		"offset":     offset,
		"limit":      limit,
		"truncated":  truncated || start+len(page) < len(entries),
	}, nil
}

func listDirEntries(root, base string, depth int, pattern, kind string, incHidden, incSym bool, symKey string) ([]map[string]any, int, bool) {
	type frame struct {
		dir    string
		level  int
		prefix string
	}
	baseRel := relSlash(root, base)
	pref := ""
	if baseRel != "" {
		pref = baseRel + "/"
	}
	stack := []frame{{dir: base, level: 1, prefix: pref}}
	var entries []map[string]any
	scanned := 0
	truncated := false

	for len(stack) > 0 && !truncated {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		children, err := os.ReadDir(cur.dir)
		if err != nil {
			continue
		}
		sort.Slice(children, func(i, j int) bool { return children[i].Name() < children[j].Name() })
		var subdirs []frame
		for _, child := range children {
			scanned++
			if scanned > 20_000 {
				truncated = true
				break
			}
			name := child.Name()
			if (!incHidden && strings.HasPrefix(name, ".")) || name == ".git" {
				continue
			}
			full := filepath.Join(cur.dir, name)
			linfo, lerr := os.Lstat(full)
			if lerr != nil {
				continue
			}
			isLink := linfo.Mode()&os.ModeSymlink != 0
			if isLink && !incSym {
				continue
			}
			isDir := linfo.IsDir()
			if isLink {
				if targetInfo, serr := os.Stat(full); serr == nil {
					isDir = targetInfo.IsDir()
				}
			}
			rel := cur.prefix + name
			itemKind := "file"
			if isDir {
				itemKind = "directory"
			}
			matched := kind == "all" || itemKind == kind
			if matched && pattern != "" {
				m1, _ := filepath.Match(pattern, rel)
				m2, _ := filepath.Match(pattern, name)
				matched = m1 || m2
			}
			if matched {
				var targetInside any
				if isLink {
					resolved, rerr := filepath.EvalSymlinks(full)
					targetInside = rerr == nil && isRelativeInside(root, resolved)
				}
				var sizeVal any
				if !isDir {
					sizeVal = linfo.Size()
				}
				entries = append(entries, map[string]any{
					"path":      rel,
					"name":      name,
					"type":      itemKind,
					"size":      sizeVal,
					"modified":  linfo.ModTime().UTC().Format("2006-01-02T15:04:05+00:00"),
					"symlink":   isLink,
					symKey:      targetInside,
					"sensitive": isSecretPath(rel),
				})
			}
			if isDir && !isLink && cur.level < depth {
				subdirs = append(subdirs, frame{dir: full, level: cur.level + 1, prefix: rel + "/"})
			}
		}
		for i := len(subdirs) - 1; i >= 0; i-- {
			stack = append(stack, subdirs[i])
		}
	}
	return entries, scanned, truncated
}

func (e *Executor) searchFiles(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	rgBin, err := exec.LookPath("rg")
	if err != nil {
		return nil, &ToolError{Message: "ripgrep is not installed on this host", Status: http.StatusInternalServerError}
	}
	query := optString(args, "query")
	if _, exists := args["query"]; exists && args["query"] != nil && strings.TrimSpace(query) == "" {
		return nil, &ToolError{Message: "query must be text", Status: http.StatusBadRequest}
	}
	pattern := optString(args, "glob")
	baseArg := optString(args, "path")
	if baseArg == "" {
		baseArg = "."
	}
	base, err := e.resolveHostPath(baseArg, true)
	if err != nil {
		return nil, err
	}
	bInfo, err := os.Stat(base)
	if err != nil || !bInfo.IsDir() {
		return nil, &ToolError{Message: "path must be a directory", Status: http.StatusBadRequest}
	}
	limit, err := clampInt(args["max_results"], 50, 1, 100)
	if err != nil {
		return nil, err
	}
	caseSens, _, err := optBool(args, "case_sensitive")
	if err != nil {
		return nil, err
	}
	return runRipgrep(ctx, rgBin, base, query, pattern, caseSens, limit, "")
}

func runRipgrep(ctx context.Context, rgBin, base, query, pattern string, caseSens bool, limit int, relRoot string) (map[string]any, error) {
	argv := []string{"--no-config", "--max-filesize", "2M"}
	if query != "" {
		argv = append(argv, "--json", "--max-count", "20", "--max-columns", "400", "--max-columns-preview", "-e", query)
		if !caseSens {
			argv = append(argv, "--ignore-case")
		}
	} else {
		argv = append(argv, "--files")
	}
	if pattern != "" {
		argv = append(argv, "--glob", pattern)
	}
	if query != "" {
		argv = append(argv, "--", base)
	} else {
		argv = append(argv, base)
	}

	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, rgBin, argv...)
	cmd.Dir = base
	out, err := cmd.Output()
	if errors.Is(cctx.Err(), context.DeadlineExceeded) {
		return nil, &ToolError{Message: "Search timed out; narrow the path or glob", Status: http.StatusRequestTimeout}
	}
	if err != nil {
		if exitErr, ok := err.(*exec.ExitError); ok && exitErr.ExitCode() == 1 {
			// No matches
		} else {
			return nil, &ToolError{Message: "Search failed: " + err.Error(), Status: http.StatusInternalServerError}
		}
	}

	budget := 90_000
	if query != "" {
		matches := make([]map[string]any, 0)
		for _, line := range strings.Split(string(out), "\n") {
			if strings.TrimSpace(line) == "" {
				continue
			}
			var ev map[string]any
			if json.Unmarshal([]byte(line), &ev) != nil || ev["type"] != "match" {
				continue
			}
			data, _ := ev["data"].(map[string]any)
			pObj, _ := data["path"].(map[string]any)
			lObj, _ := data["lines"].(map[string]any)
			pStr := strVal(pObj["text"])
			if relRoot != "" {
				if r, rerr := filepath.Rel(relRoot, pStr); rerr == nil && !strings.HasPrefix(r, "..") {
					pStr = filepath.ToSlash(r)
				}
			}
			snip := strings.TrimRight(strVal(lObj["text"]), "\n")
			if len(snip) > 500 {
				snip = snip[:500]
			}
			if relRoot != "" {
				snip = redactSecretText(snip)
			}
			matches = append(matches, map[string]any{
				"path": pStr,
				"line": data["line_number"],
				"text": snip,
			})
			budget -= len(pStr) + len(snip) + 40
			if len(matches) >= limit || budget <= 0 {
				break
			}
		}
		res := map[string]any{"matches": matches, "truncated": budget <= 0 || len(matches) >= limit}
		if relRoot != "" {
			res["files"] = []string{}
		}
		return res, nil
	}

	files := make([]string, 0)
	for _, line := range strings.Split(string(out), "\n") {
		s := strings.TrimSpace(line)
		if s == "" {
			continue
		}
		if relRoot != "" {
			if r, rerr := filepath.Rel(relRoot, s); rerr == nil && !strings.HasPrefix(r, "..") {
				s = filepath.ToSlash(r)
			}
		}
		files = append(files, s)
		budget -= len(s)
		if len(files) >= limit || budget <= 0 {
			break
		}
	}
	res := map[string]any{"files": files, "truncated": budget <= 0 || len(files) >= limit}
	if relRoot != "" {
		res["matches"] = []map[string]any{}
	}
	return res, nil
}

func atomicWriteFile(path string, data []byte, perm os.FileMode) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".mcp-write-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmpName, perm); err != nil {
		return err
	}
	if err := os.Rename(tmpName, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func (e *Executor) writeFile(args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	content, ok := args["content"].(string)
	if !ok {
		return nil, &ToolError{Message: "content must be text", Status: http.StatusBadRequest}
	}
	data := []byte(content)
	if len(data) > e.cfg.MaxWriteBytes {
		return nil, &ToolError{Message: fmt.Sprintf("content exceeds the %d byte limit", e.cfg.MaxWriteBytes), Status: http.StatusRequestEntityTooLarge}
	}
	pStr, err := requiredString(args["path"], "path", 4096)
	if err != nil {
		return nil, err
	}
	target, err := e.resolveHostPath(pStr, false)
	if err != nil {
		return nil, err
	}
	perm := os.FileMode(0o644)
	created := true
	if info, statErr := os.Stat(target); statErr == nil {
		if info.IsDir() {
			return nil, &ToolError{Message: "path is a directory", Status: http.StatusBadRequest}
		}
		created = false
		perm = info.Mode().Perm()
	}
	if err := atomicWriteFile(target, data, perm); err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusInternalServerError}
	}
	return map[string]any{"path": target, "bytes": len(data), "created": created}, nil
}

func (e *Executor) editFile(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	pid, root, err := e.projectRoot(ctx, args["project_id"])
	if err != nil {
		return nil, err
	}
	pStr, err := requiredString(args["path"], "path", 4096)
	if err != nil {
		return nil, err
	}
	target, err := resolveConfinedPath(root, pStr, true, "project")
	if err != nil {
		return nil, err
	}
	rel := relSlash(root, target)
	if isSecretPath(rel) {
		return nil, &ToolError{Message: "Credential-shaped files are not exposed by project tools", Status: http.StatusForbidden}
	}
	info, err := os.Stat(target)
	if err != nil || !info.Mode().IsRegular() {
		return nil, &ToolError{Message: "path is not a regular file", Status: http.StatusBadRequest}
	}
	raw, err := os.ReadFile(target)
	if err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusForbidden}
	}
	if len(raw) > 2_000_000 {
		return nil, &ToolError{Message: "file exceeds the 2000000 byte edit limit", Status: http.StatusRequestEntityTooLarge}
	}
	beforeHashBytes := sha256.Sum256(raw)
	beforeHash := hex.EncodeToString(beforeHashBytes[:])
	if expRaw, exists := args["expected_sha256"]; exists && expRaw != nil {
		expStr, ok := expRaw.(string)
		expStr = strings.TrimSpace(expStr)
		if !ok || !hex64Re.MatchString(expStr) {
			return nil, &ToolError{Message: "expected_sha256 must be a 64-character hex digest", Status: http.StatusBadRequest}
		}
		if strings.ToLower(expStr) != beforeHash {
			return nil, &ToolError{Message: "File changed since it was read; re-read and retry", Status: http.StatusConflict}
		}
	}
	editsList, ok := args["edits"].([]any)
	if !ok || len(editsList) == 0 {
		return nil, &ToolError{Message: "edits must be a non-empty array", Status: http.StatusBadRequest}
	}
	if len(editsList) > 50 {
		return nil, &ToolError{Message: "At most 50 edits are allowed", Status: http.StatusBadRequest}
	}
	beforeText := string(raw)
	afterText := beforeText
	var applied []map[string]any
	for idx, item := range editsList {
		m, ok := item.(map[string]any)
		if !ok {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d] must be an object", idx), Status: http.StatusBadRequest}
		}
		oldStr, _ := m["old_string"].(string)
		newStr, okNew := m["new_string"].(string)
		if oldStr == "" {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d].old_string is required", idx), Status: http.StatusBadRequest}
		}
		if !okNew {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d].new_string must be text", idx), Status: http.StatusBadRequest}
		}
		if oldStr == newStr {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d] does not change anything", idx), Status: http.StatusBadRequest}
		}
		repAll, _ := m["replace_all"].(bool)
		count := strings.Count(afterText, oldStr)
		if count == 0 {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d].old_string was not found", idx), Status: http.StatusConflict}
		}
		if count > 1 && !repAll {
			return nil, &ToolError{Message: fmt.Sprintf("edits[%d].old_string is ambiguous (%d matches); add context or set replace_all", idx, count), Status: http.StatusConflict}
		}
		replaced := 1
		if repAll {
			replaced = count
			afterText = strings.ReplaceAll(afterText, oldStr, newStr)
		} else {
			afterText = strings.Replace(afterText, oldStr, newStr, 1)
		}
		applied = append(applied, map[string]any{
			"index": idx, "replacements": replaced,
			"old_lines": strings.Count(oldStr, "\n") + 1, "new_lines": strings.Count(newStr, "\n") + 1,
		})
	}
	afterRaw := []byte(afterText)
	if len(afterRaw) > 2_000_000 {
		return nil, &ToolError{Message: "edited file would exceed the 2000000 byte limit", Status: http.StatusRequestEntityTooLarge}
	}
	afterHashBytes := sha256.Sum256(afterRaw)
	afterHash := hex.EncodeToString(afterHashBytes[:])
	diffText := ""
	if beforeText != afterText {
		diffText = fmt.Sprintf("--- a/%s\n+++ b/%s\n@@ -1 +%d,%d @@", rel, rel, 1, strings.Count(afterText, "\n")+1)
	}
	changed := beforeText != afterText
	dryRun, _, err := optBool(args, "dry_run")
	if err != nil {
		return nil, err
	}
	res := map[string]any{
		"project_id": pid, "path": rel, "changed": changed, "dry_run": dryRun,
		"applied": applied, "hunks": map[bool]int{true: 1, false: 0}[diffText != ""],
		"sha256_before": beforeHash, "sha256_after": afterHash,
		"bytes_before": len(raw), "bytes_after": len(afterRaw),
		"diff": redactSecretText(diffText), "diff_truncated": false, "written": false,
	}
	if !changed || dryRun {
		return res, nil
	}
	if err := atomicWriteFile(target, afterRaw, info.Mode().Perm()); err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusInternalServerError}
	}
	res["written"] = true
	return res, nil
}

func (e *Executor) runCommand(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess || !e.cfg.ShellAccess {
		return nil, &ToolError{Message: "Shell access is disabled", Status: http.StatusForbidden}
	}
	command, err := requiredString(args["command"], "command", 50_000)
	if err != nil {
		return nil, err
	}
	cwdArg := optString(args, "cwd")
	if cwdArg == "" {
		cwdArg = "."
	}
	cwd, err := e.resolveHostPath(cwdArg, true)
	if err != nil {
		return nil, err
	}
	if info, serr := os.Stat(cwd); serr != nil || !info.IsDir() {
		return nil, &ToolError{Message: "cwd must be a directory", Status: http.StatusBadRequest}
	}
	toSec, err := clampInt(args["timeout_seconds"], e.cfg.CommandTimeout, 1, e.cfg.MaxCommandTimeout)
	if err != nil {
		return nil, err
	}
	select {
	case e.cmdSem <- struct{}{}:
		defer func() { <-e.cmdSem }()
	default:
		return nil, &ToolError{Message: "Too many commands are already running; retry shortly", Status: http.StatusTooManyRequests}
	}

	cctx, cancel := context.WithTimeout(ctx, time.Duration(toSec)*time.Second)
	defer cancel()
	cmd := exec.Command("/bin/bash", "-lc", command)
	cmd.Dir = cwd
	cmd.Env = append(os.Environ(), "TERM=dumb", "PAGER=cat", "GIT_PAGER=cat", "GIT_TERMINAL_PROMPT=0", "CI=1")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf

	started := time.Now()
	if err := cmd.Start(); err != nil {
		return nil, &ToolError{Message: err.Error(), Status: http.StatusInternalServerError}
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()

	timedOut := false
	var waitErr error
	select {
	case waitErr = <-done:
	case <-cctx.Done():
		timedOut = true
		if cmd.Process != nil {
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		}
		waitErr = <-done
	}
	exitCode := 0
	if waitErr != nil {
		if ee, ok := waitErr.(*exec.ExitError); ok {
			exitCode = ee.ExitCode()
		} else {
			exitCode = -1
		}
	}
	stdoutStr, stdoutCut := tailBounded(outBuf.String(), e.cfg.MaxOutputBytes)
	stderrStr, stderrCut := tailBounded(errBuf.String(), e.cfg.MaxOutputBytes)
	return map[string]any{
		"command":          command,
		"cwd":              cwd,
		"exit_code":        exitCode,
		"timed_out":        timedOut,
		"duration_ms":      time.Since(started).Milliseconds(),
		"stdout":           stdoutStr,
		"stderr":           stderrStr,
		"stdout_truncated": stdoutCut,
		"stderr_truncated": stderrCut,
	}, nil
}

func tailBounded(s string, maxBytes int) (string, bool) {
	if len(s) <= maxBytes {
		return s, false
	}
	return s[len(s)-maxBytes:], true
}

func (e *Executor) codegraphCLI(ctx context.Context) map[string]any {
	e.cgMu.Lock()
	defer e.cgMu.Unlock()
	if e.cgCLICache != nil && time.Since(e.cgCLIAt) < 300*time.Second {
		return e.cgCLICache
	}
	exe, err := exec.LookPath("codegraph")
	var val map[string]any
	if err != nil {
		val = map[string]any{"available": false, "reason": "codegraph CLI is not installed for the gateway user"}
	} else {
		cctx, cancel := context.WithTimeout(ctx, 15*time.Second)
		defer cancel()
		vOut, vErr := exec.CommandContext(cctx, exe, "--version").CombinedOutput()
		hOut, _ := exec.CommandContext(cctx, exe, "--help").CombinedOutput()
		sig := strings.ToLower(string(hOut))
		if vErr != nil || !strings.Contains(sig, "codegraph") || !strings.Contains(sig, "explore") {
			val = map[string]any{"available": false, "reason": "unrecognized codegraph CLI", "path": exe}
		} else {
			verLine := strings.SplitN(strings.TrimSpace(string(vOut)), "\n", 2)[0]
			if len(verLine) > 40 {
				verLine = verLine[:40]
			}
			val = map[string]any{"available": true, "path": exe, "version": verLine}
		}
	}
	e.cgCLICache = val
	e.cgCLIAt = time.Now()
	return val
}

func (e *Executor) codegraphStatusForRoot(ctx context.Context, projectID, root string) (map[string]any, error) {
	cli := e.codegraphCLI(ctx)
	payload := map[string]any{
		"project_id": projectID,
		"codegraph":  cli,
		"enabled":    true,
	}
	avail, _ := cli["available"].(bool)
	if !avail {
		payload["initialized"] = false
		return payload, nil
	}
	exe := strVal(cli["path"])
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, exe, "status", "-j")
	cmd.Dir = root
	out, err := cmd.Output()
	var st map[string]any
	if json.Unmarshal(out, &st) != nil || st == nil {
		payload["initialized"] = false
		if err != nil {
			payload["error"] = redactSecretText(err.Error())
		}
		return payload, nil
	}
	var stfs syscall.Statfs_t
	_ = syscall.Statfs(root, &stfs)
	freeBytes := uint64(stfs.Bavail) * uint64(stfs.Bsize)
	totalBytes := uint64(stfs.Blocks) * uint64(stfs.Bsize)
	const minFree = uint64(256 * 1024 * 1024)
	var freePct any
	if totalBytes > 0 {
		freePct = float64(int(freeBytes*1000/totalBytes)) / 10.0
	}
	initDone, _ := st["initialized"].(bool)
	payload["initialized"] = initDone
	payload["version"] = st["version"]
	payload["index_path"] = ".codegraph"
	payload["last_indexed"] = st["lastIndexed"]
	payload["files"] = st["fileCount"]
	payload["nodes"] = st["nodeCount"]
	payload["edges"] = st["edgeCount"]
	payload["db_bytes"] = st["dbSizeBytes"]
	payload["languages"] = st["languages"]
	payload["pending_changes"] = st["pendingChanges"]
	if idxObj, ok := st["index"].(map[string]any); ok {
		payload["index_state"] = idxObj["state"]
		payload["reindex_recommended"] = idxObj["reindexRecommended"]
	}
	payload["disk"] = map[string]any{
		"free_bytes":          freeBytes,
		"total_bytes":         totalBytes,
		"free_percent":        freePct,
		"init_min_free_bytes": minFree,
		"init_allowed":        freeBytes >= minFree,
	}
	if !initDone {
		payload["hint"] = "Index missing. Call get_codegraph with initialize_if_missing=true (hub:write required) to build it."
	}
	return payload, nil
}

func (e *Executor) getCodegraphStatus(ctx context.Context, args map[string]any) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	pid, root, err := e.projectRoot(ctx, args["project_id"])
	if err != nil {
		return nil, err
	}
	return e.codegraphStatusForRoot(ctx, pid, root)
}

func (e *Executor) getCodegraph(ctx context.Context, args map[string]any, scopes []string) (map[string]any, error) {
	if !e.cfg.FileAccess {
		return nil, &ToolError{Message: "File and shell tools are disabled for this gateway", Status: http.StatusForbidden}
	}
	initFlag, _, err := optBool(args, "initialize_if_missing")
	if err != nil {
		return nil, err
	}
	if initFlag && !slices.Contains(scopes, "hub:write") {
		return nil, &ToolError{Message: "initialize_if_missing requires the hub:write scope", Status: http.StatusForbidden}
	}
	pid, root, err := e.projectRoot(ctx, args["project_id"])
	if err != nil {
		return nil, err
	}
	mode := optString(args, "mode")
	if mode == "" {
		mode = "explore"
	}
	if !slices.Contains(codegraphModes, mode) {
		return nil, &ToolError{Message: "mode must be one of: " + strings.Join(codegraphModes, ", "), Status: http.StatusBadRequest}
	}
	st, err := e.codegraphStatusForRoot(ctx, pid, root)
	if err != nil {
		return nil, err
	}
	cgObj, _ := st["codegraph"].(map[string]any)
	if avail, _ := cgObj["available"].(bool); !avail {
		return nil, &ToolError{Message: strVal(cgObj["reason"]), Status: http.StatusServiceUnavailable}
	}
	exe := strVal(cgObj["path"])
	initDone, _ := st["initialized"].(bool)
	initNow := false
	if !initDone {
		if !initFlag {
			return nil, &ToolError{Message: "CodeGraph index is missing for this project; call get_codegraph_status, then retry with initialize_if_missing=true", Status: http.StatusConflict}
		}
		icctx, icancel := context.WithTimeout(ctx, 600*time.Second)
		defer icancel()
		icmd := exec.CommandContext(icctx, exe, "init", "-y", root)
		icmd.Dir = root
		if iout, ierr := icmd.CombinedOutput(); ierr != nil {
			return nil, &ToolError{Message: "codegraph init failed: " + redactSecretText(string(iout)), Status: http.StatusInternalServerError}
		}
		initNow = true
	}

	limit, err := clampInt(args["limit"], 20, 1, 100)
	if err != nil {
		return nil, err
	}
	depth, err := clampInt(args["depth"], 2, 1, 6)
	if err != nil {
		return nil, err
	}
	maxFiles, err := clampInt(args["max_files"], 8, 1, 30)
	if err != nil {
		return nil, err
	}
	offset, err := clampInt(args["offset"], 1, 1, 10_000_000)
	if err != nil {
		return nil, err
	}
	positional := func(raw any, field string) (string, error) {
		v, perr := requiredString(raw, field, 500)
		if perr != nil {
			return "", perr
		}
		if strings.HasPrefix(v, "-") {
			return "", &ToolError{Message: field + ` must not start with "-"`, Status: http.StatusBadRequest}
		}
		return v, nil
	}

	var argv []string
	structured := false
	switch mode {
	case "explore":
		q, qerr := positional(args["query"], "query")
		if qerr != nil {
			return nil, qerr
		}
		argv = []string{"explore", "--max-files", fmt.Sprint(maxFiles), q}
	case "query":
		q, qerr := positional(args["query"], "query")
		if qerr != nil {
			return nil, qerr
		}
		argv = []string{"query", q, "-l", fmt.Sprint(limit), "-j"}
		structured = true
	case "files":
		argv = []string{"files", "-j", "--format", "flat", "--max-depth", fmt.Sprint(depth), "-p", root}
		if pat := optString(args, "glob"); pat != "" {
			argv = append(argv, "--pattern", pat)
		}
		structured = true
	case "node":
		if fp := optString(args, "file"); fp != "" {
			resolved, rerr := resolveConfinedPath(root, fp, true, "project")
			if rerr != nil {
				return nil, rerr
			}
			argv = []string{"node", "-p", root, "-f", relSlash(root, resolved), "--offset", fmt.Sprint(offset), "--limit", fmt.Sprint(min(limit*10, 500))}
		} else {
			sym, serr := positional(args["symbol"], "symbol")
			if serr != nil {
				return nil, serr
			}
			argv = []string{"node", "-p", root, sym}
		}
	case "callers", "callees":
		sym, serr := positional(args["symbol"], "symbol")
		if serr != nil {
			return nil, serr
		}
		argv = []string{mode, sym, "-l", fmt.Sprint(limit), "-j"}
		structured = true
	case "impact":
		sym, serr := positional(args["symbol"], "symbol")
		if serr != nil {
			return nil, serr
		}
		argv = []string{"impact", sym, "-d", fmt.Sprint(depth), "-j"}
		structured = true
	case "context":
		q, qerr := positional(args["query"], "query")
		if qerr != nil {
			return nil, qerr
		}
		argv = []string{"context", q, "-f", "json", "-n", fmt.Sprint(limit), "--no-code"}
		structured = true
	}

	cctx, cancel := context.WithTimeout(ctx, 120*time.Second)
	defer cancel()
	started := time.Now()
	cmd := exec.CommandContext(cctx, exe, argv...)
	cmd.Dir = root
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	runErr := cmd.Run()
	if errors.Is(cctx.Err(), context.DeadlineExceeded) {
		return nil, &ToolError{Message: "codegraph timed out", Status: http.StatusGatewayTimeout}
	}
	exitCode := 0
	if runErr != nil {
		if ee, ok := runErr.(*exec.ExitError); ok {
			exitCode = ee.ExitCode()
		} else {
			return nil, &ToolError{Message: "codegraph could not be run: " + runErr.Error(), Status: http.StatusInternalServerError}
		}
	}

	rawOut := outBuf.String()
	truncated := len(rawOut) > 40_000
	text := rawOut
	if truncated {
		text = text[:40_000]
	}
	res := map[string]any{
		"project_id":      pid,
		"mode":            mode,
		"initialized":     true,
		"initialized_now": initNow,
		"exit_code":       exitCode,
		"duration_ms":     time.Since(started).Milliseconds(),
		"index":           map[string]any{},
	}
	if exitCode != 0 {
		msg := strings.TrimSpace(errBuf.String())
		if msg == "" {
			msg = strings.TrimSpace(text)
		}
		res["error"] = redactSecretText(msg)
		res["truncated"] = truncated
		return res, nil
	}
	if structured && !truncated {
		var parsed any
		if json.Unmarshal([]byte(rawOut), &parsed) == nil {
			res["result"] = parsed
			res["truncated"] = false
			return res, nil
		}
	}
	res["result"] = redactSecretText(text)
	res["truncated"] = truncated
	return res, nil
}
