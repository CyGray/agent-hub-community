package gitview

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"time"
)

func git(t *testing.T, dir string, args ...string) []byte {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out)
	} else {
		return out
	}
	return nil
}

func repo(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	git(t, dir, "init", "-q")
	git(t, dir, "config", "user.email", "test@example.com")
	git(t, dir, "config", "user.name", "Git View Test")
	if err := os.WriteFile(filepath.Join(dir, "tracked.txt"), []byte("one\ntwo\n"), 0600); err != nil {
		t.Fatal(err)
	}
	git(t, dir, "add", "tracked.txt")
	git(t, dir, "commit", "-qm", "Initial commit")
	return dir
}

func TestStatusAndDiffReportReadOnlyWorktreeState(t *testing.T) {
	dir := repo(t)
	tracked := filepath.Join(dir, "tracked.txt")
	if err := os.WriteFile(tracked, []byte("one\nstaged\n"), 0600); err != nil {
		t.Fatal(err)
	}
	git(t, dir, "add", "tracked.txt")
	if err := os.WriteFile(tracked, []byte("one\nstaged\nworking\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "new.txt"), []byte("first\nsecond"), 0600); err != nil {
		t.Fatal(err)
	}
	view, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != nil {
		t.Fatal(err)
	}
	files := map[string]map[string]any{}
	for _, raw := range view["files"].([]map[string]any) {
		files[raw["path"].(string)] = raw
	}
	if files["tracked.txt"]["status"] != "MM" || files["tracked.txt"]["additions"] != 2 {
		t.Fatalf("tracked status: %#v", files["tracked.txt"])
	}
	if files["new.txt"]["kind"] != "untracked" || files["new.txt"]["additions"] != 2 {
		t.Fatalf("untracked status: %#v", files["new.txt"])
	}
	got, err := Diff(context.Background(), map[string]any{"worktree": dir}, "tracked.txt", false)
	if err != nil || !strings.Contains(got["diff"].(string), "+working") {
		t.Fatalf("unstaged diff %#v, err=%v", got, err)
	}
	got, err = Diff(context.Background(), map[string]any{"project_path": dir}, "tracked.txt", true)
	if err != nil || !strings.Contains(got["diff"].(string), "+staged") || strings.Contains(got["diff"].(string), "+working") {
		t.Fatalf("staged diff %#v, err=%v", got, err)
	}
}

func TestDiffRejectsTraversalAndBoundsOutput(t *testing.T) {
	dir := repo(t)
	for _, path := range []string{"../tracked.txt", "dir/../../tracked.txt", "/tmp/tracked.txt", ""} {
		if _, err := Diff(context.Background(), map[string]any{"cwd": dir}, path, false); err == nil {
			t.Errorf("Diff(%q) accepted unsafe path", path)
		}
	}
	large := filepath.Join(dir, "large.txt")
	if err := os.WriteFile(large, []byte(strings.Repeat("long output line\n", 200000)), 0600); err != nil {
		t.Fatal(err)
	}
	git(t, dir, "add", "large.txt")
	view, err := Diff(context.Background(), map[string]any{"cwd": dir}, "large.txt", true)
	if err != nil {
		t.Fatal(err)
	}
	if view["truncated"] != true || len(view["diff"].(string)) > maxCommandOutput {
		t.Fatalf("unbounded diff: truncated=%v bytes=%d", view["truncated"], len(view["diff"].(string)))
	}
}

func TestStatusAndDiffHandleRenameAndUnbornRepository(t *testing.T) {
	dir := repo(t)
	git(t, dir, "mv", "tracked.txt", "renamed.txt")
	view, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != nil {
		t.Fatal(err)
	}
	files := view["files"].([]map[string]any)
	if len(files) != 1 || files[0]["kind"] != "renamed" || files[0]["old_path"].(*string) == nil || *files[0]["old_path"].(*string) != "tracked.txt" {
		t.Fatalf("rename status: %#v", files)
	}
	unborn := t.TempDir()
	git(t, unborn, "init", "-q")
	view, err = Status(context.Background(), map[string]any{"project_path": unborn})
	if err != nil || view["head"].(*string) != nil || len(view["commits"].([]commit)) != 0 {
		t.Fatalf("unborn status %#v, err=%v", view, err)
	}
}

func TestRepoRootPreservesWhitespaceInDirectoryName(t *testing.T) {
	dir := filepath.Join(t.TempDir(), " repo ")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	git(t, dir, "init", "-q")
	view, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != nil || view["branch"] == nil {
		t.Fatalf("status for whitespace path = %#v, err=%v", view, err)
	}
}

func TestUntrackedSymlinkOutsideRepositoryIsNotRead(t *testing.T) {
	dir := repo(t)
	secret := filepath.Join(t.TempDir(), "secret.txt")
	if err := os.WriteFile(secret, []byte("secret\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, filepath.Join(dir, "outside.txt")); err != nil {
		t.Skipf("symlinks unavailable: %v", err)
	}
	view, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != nil {
		t.Fatal(err)
	}
	for _, file := range view["files"].([]map[string]any) {
		if file["path"] == "outside.txt" && file["additions"] != 0 {
			t.Fatalf("read outside symlink: %#v", file)
		}
	}
}

func TestInvalidUTF8FilenameRequestsLegacyFallback(t *testing.T) {
	if os.PathSeparator != '/' {
		t.Skip("invalid UTF-8 filenames require a Unix filesystem")
	}
	dir := repo(t)
	name := string([]byte{'b', 'a', 'd', 0xff})
	if err := os.WriteFile(filepath.Join(dir, name), []byte("x\n"), 0600); err != nil {
		t.Fatal(err)
	}
	_, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != ErrUnsupportedEncoding {
		t.Fatalf("Status error = %v, want ErrUnsupportedEncoding", err)
	}
}

func TestTaskPathSurrogateEscapeRequestsFallback(t *testing.T) {
	for _, test := range []struct {
		json string
		want bool
	}{
		{`"/tmp/\udcff"`, true},
		{`"/tmp/\ud800"`, true},
		{`"literal \\udcff"`, false},
		{`"/tmp/\ud83d\ude00"`, false},
	} {
		if got := hasUnpairedSurrogate(json.RawMessage(test.json)); got != test.want {
			t.Errorf("hasUnpairedSurrogate(%s)=%v, want %v", test.json, got, test.want)
		}
	}

	client := &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(`{"cwd":"/tmp/\udcff"}`))}, nil
	})}
	fallbackCalled := false
	h := New(client, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fallbackCalled = true
		w.WriteHeader(http.StatusTeapot)
	}))
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/api/conversations/task-1/git", nil))
	if !fallbackCalled || w.Code != http.StatusTeapot {
		t.Fatalf("surrogate fallback called=%v status=%d body=%s", fallbackCalled, w.Code, w.Body.String())
	}
}

func TestGitCommandOutputIsBoundedAndCancellationKillsProcessGroup(t *testing.T) {
	dir := t.TempDir()
	gitPath := filepath.Join(dir, "git")
	if err := os.WriteFile(gitPath, []byte("#!/bin/sh\nwhile :; do printf 0123456789; done\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	bounded, err := runGit(context.Background(), dir, []string{"status"}, 128)
	if err != nil || !bounded.truncated || len(bounded.stdout) > 128 {
		t.Fatalf("bounded command: result=%#v err=%v", bounded, err)
	}
	if err := os.WriteFile(gitPath, []byte("#!/bin/sh\nexec 1>&-\nexec 2>&-\nexec /bin/sleep 30\n"), 0700); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _, _ = runGit(ctx, dir, []string{"status"}, 128); close(done) }()
	time.Sleep(50 * time.Millisecond)
	started := time.Now()
	cancel()
	select {
	case <-done:
		if time.Since(started) > time.Second {
			t.Fatal("cancellation took too long")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("cancellation did not stop the Git process")
	}
}

func TestHTTPHandlerFetchesTaskAndReturnsStatusJSON(t *testing.T) {
	dir := repo(t)
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "localhost" || r.URL.Path != "/api/tasks/task-1" || r.Host != "localhost" {
			t.Fatalf("task request = %s host=%s", r.URL, r.Host)
		}
		body, _ := json.Marshal(map[string]any{"cwd": dir})
		return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": []string{"application/json"}}, Body: io.NopCloser(strings.NewReader(string(body)))}, nil
	})}
	h := New(client, nil)
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task-1/git", nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"head"`) || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("response: %d %s", w.Code, w.Body.String())
	}
}

func TestHTTPHandlerUsesFallbackOnlyForUnsupportedEncoding(t *testing.T) {
	dir := repo(t)
	client := &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		body, _ := json.Marshal(map[string]any{"cwd": dir})
		return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(string(body)))}, nil
	})}
	fallbackCalled := false
	fallback := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fallbackCalled = true
		w.WriteHeader(http.StatusTeapot)
	})
	h := New(client, fallback)
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task-1/git/diff?path=%FF", nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if !fallbackCalled || w.Code != http.StatusTeapot {
		t.Fatalf("fallback called=%v status=%d body=%s", fallbackCalled, w.Code, w.Body.String())
	}

	fallbackCalled = false
	r = httptest.NewRequest(http.MethodGet, "/api/conversations/task-1/git/diff?path=../secret", nil)
	w = httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if fallbackCalled || w.Code != http.StatusBadRequest {
		t.Fatalf("unsafe path fallback=%v status=%d body=%s", fallbackCalled, w.Code, w.Body.String())
	}
}

func TestTaskLookupPreservesUpstreamError(t *testing.T) {
	client := &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusNotFound, Header: http.Header{"Content-Type": []string{"application/json"}, "Retry-After": []string{"3"}}, Body: io.NopCloser(strings.NewReader(`{"error":"missing"}`))}, nil
	})}
	h := New(client, nil)
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/missing/git", nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusNotFound || w.Body.String() != `{"error":"missing"}` || w.Header().Get("Retry-After") != "3" || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("response: status=%d headers=%v body=%q", w.Code, w.Header(), w.Body.String())
	}
}

func TestPythonParityOnPopulatedAndUnbornRepositories(t *testing.T) {
	root := repositoryRoot(t)
	repoDir := repo(t)
	for name, contents := range map[string][]byte{
		"rename-source.txt": []byte("rename me\n"),
		"delete.txt":        []byte("delete me\n"),
	} {
		if err := os.WriteFile(filepath.Join(repoDir, name), contents, 0600); err != nil {
			t.Fatal(err)
		}
	}
	git(t, repoDir, "add", "rename-source.txt", "delete.txt")
	git(t, repoDir, "commit", "-qm", "Add rename and delete fixtures")
	if err := os.WriteFile(filepath.Join(repoDir, "tracked.txt"), []byte("staged\n"), 0600); err != nil {
		t.Fatal(err)
	}
	git(t, repoDir, "add", "tracked.txt")
	if err := os.WriteFile(filepath.Join(repoDir, "tracked.txt"), []byte("staged\nunstaged\n"), 0600); err != nil {
		t.Fatal(err)
	}
	git(t, repoDir, "mv", "rename-source.txt", "renamed.txt")
	if err := os.Remove(filepath.Join(repoDir, "delete.txt")); err != nil {
		t.Fatal(err)
	}
	for name, contents := range map[string][]byte{
		"untracked.txt": []byte("first\nsecond"),
		"untracked.bin": {0, 1, 2, 3},
		"unicode-λ.txt": []byte("λ\n"),
	} {
		if err := os.WriteFile(filepath.Join(repoDir, name), contents, 0600); err != nil {
			t.Fatal(err)
		}
	}
	unbornDir := t.TempDir()
	git(t, unbornDir, "init", "-q")

	views := map[string]any{"status": mustStatus(t, repoDir)}
	for _, item := range []struct {
		name   string
		path   string
		staged bool
	}{
		{"unstaged", "tracked.txt", false},
		{"staged", "tracked.txt", true},
		{"rename", "renamed.txt", true},
		{"deleted", "delete.txt", false},
		{"untracked", "untracked.txt", false},
		{"unicode", "unicode-λ.txt", false},
	} {
		view, err := Diff(context.Background(), map[string]any{"cwd": repoDir}, item.path, item.staged)
		if err != nil {
			t.Fatal(err)
		}
		views[item.name] = view
	}
	unborn, err := Status(context.Background(), map[string]any{"cwd": unbornDir})
	if err != nil {
		t.Fatal(err)
	}
	views["unborn"] = unborn
	goJSON := normalizeJSON(t, views)

	code := `import json,sys,git_view
r=sys.argv[1]; u=sys.argv[2]; t={"cwd":r}
out={"status":git_view.status(t),
"unstaged":git_view.diff(t,"tracked.txt"),
"staged":git_view.diff(t,"tracked.txt",True),
"rename":git_view.diff(t,"renamed.txt",True),
"deleted":git_view.diff(t,"delete.txt"),
"untracked":git_view.diff(t,"untracked.txt"),
"unicode":git_view.diff(t,"unicode-λ.txt"),
"unborn":git_view.status({"cwd":u})}
print(json.dumps(out,ensure_ascii=True))`
	cmd := exec.Command("python3", "-c", code, repoDir, unbornDir)
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "HOME="+t.TempDir(), "PYTHONPATH="+root, "PYTHONDONTWRITEBYTECODE=1")
	body, err := cmd.Output()
	if err != nil {
		if exit, ok := err.(*exec.ExitError); ok {
			t.Fatalf("Python parity command: %v\n%s", err, exit.Stderr)
		}
		t.Fatalf("Python parity command: %v", err)
	}
	var pythonJSON any
	if err := json.Unmarshal(body, &pythonJSON); err != nil {
		t.Fatalf("decode Python parity result: %v\n%s", err, body)
	}
	if !reflect.DeepEqual(goJSON, pythonJSON) {
		goBytes, _ := json.MarshalIndent(goJSON, "", "  ")
		pythonBytes, _ := json.MarshalIndent(pythonJSON, "", "  ")
		t.Fatalf("Go/Python Git view mismatch\nGo:\n%s\nPython:\n%s", goBytes, pythonBytes)
	}
}

func mustStatus(t *testing.T, dir string) map[string]any {
	t.Helper()
	status, err := Status(context.Background(), map[string]any{"cwd": dir})
	if err != nil {
		t.Fatal(err)
	}
	return status
}

func normalizeJSON(t *testing.T, value any) any {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	var normalized any
	if err := json.Unmarshal(data, &normalized); err != nil {
		t.Fatal(err)
	}
	return normalized
}

func repositoryRoot(t *testing.T) string {
	t.Helper()
	_, source, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("locate test source")
	}
	for dir := filepath.Dir(source); ; dir = filepath.Dir(dir) {
		if _, err := os.Stat(filepath.Join(dir, "git_view.py")); err == nil {
			return dir
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			t.Fatal("cannot locate git_view.py")
		}
	}
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }
