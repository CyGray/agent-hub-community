package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"agent-hub/internal/backend"
	"agent-hub/internal/edge"
	"agent-hub/internal/gitview"
	"agent-hub/internal/stream"
	"agent-hub/internal/uploads"
)

func fixtureWorker(t *testing.T) (string, *backend.Worker) {
	t.Helper()
	root, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	for {
		if _, err := os.Stat(filepath.Join(root, "go_worker.py")); err == nil {
			break
		}
		parent := filepath.Dir(root)
		if parent == root {
			t.Fatal("cannot locate source root")
		}
		root = parent
	}
	workerRoot := t.TempDir()
	project := filepath.Join(workerRoot, "project")
	if err := os.Mkdir(project, 0700); err != nil {
		t.Fatal(err)
	}
	if output, err := exec.Command("git", "-C", project, "init", "-q").CombinedOutput(); err != nil {
		t.Fatalf("fixture Git repository: %v: %s", err, output)
	}
	fixture := filepath.Join(root, "tests", "fixtures", "go_domain_fixture.py")
	launcher := fmt.Sprintf("import os, runpy\nos.environ['AGENT_HUB_SOURCE_ROOT'] = %q\nos.environ['AGENT_HUB_FIXTURE_PROJECT'] = %q\nos.environ['AGENT_HUB_PUSH_STATE_DIR'] = %q\nrunpy.run_path(%q, run_name='__main__')\n", root, project, filepath.Join(workerRoot, "push"), fixture)
	if err := os.WriteFile(filepath.Join(workerRoot, "go_worker.py"), []byte(launcher), 0600); err != nil {
		t.Fatal(err)
	}
	w, err := backend.Start(context.Background(), "/usr/bin/python3", workerRoot, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(w.Stop)
	return root, w
}

func TestGoRuntimeWithPythonDomain(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	allowedOrigins := []string{"https://hub.example.invalid"}
	t.Setenv("AGENT_HUB_ALLOWED_ORIGINS", strings.Join(allowedOrigins, ","))
	root, worker := fixtureWorker(t)
	streams := stream.New(worker.Client)
	gitViews := gitview.New(worker.Client, worker.Proxy)
	attachments := uploads.New(worker.Client)
	api := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			defer streams.Notify(notifyTaskID(r.URL.Path))
		}
		if stream.Matches(r) {
			streams.ServeHTTP(w, r)
		} else if gitViews.Matches(r) {
			gitViews.ServeHTTP(w, r)
		} else if attachments.Matches(r) {
			attachments.ServeHTTP(w, r)
		} else if r.URL.Path == "/api/health/live" {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			json.NewEncoder(w).Encode(map[string]any{"ok": true, "status": "live", "runtime": "go"})
		} else if r.URL.Path == "/api/health" || r.URL.Path == "/api/health/ready" {
			serveHealth(w, r, worker.Client, streams.Live())
		} else {
			worker.Proxy.ServeHTTP(w, r)
		}
	})
	h, err := edge.New(edge.Config{Root: root, AllowedHosts: []string{"127.0.0.1", "localhost"}, AllowedOrigins: allowedOrigins, LoopbackPort: port, Backend: api})
	if err != nil {
		t.Fatal(err)
	}
	s := httptest.NewUnstartedServer(h)
	s.Listener = listener
	s.Start()
	defer s.Close()
	client := &http.Client{Timeout: 5 * time.Second}
	read := func(path string) (int, string) {
		t.Helper()
		resp, err := client.Get(s.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		body, err := io.ReadAll(resp.Body)
		if err != nil {
			t.Fatal(err)
		}
		return resp.StatusCode, string(body)
	}
	for _, path := range []string{"/", "/app.js", "/inbox-ui.js", "/manifest.webmanifest", "/api/conversations", "/api/conversations/search?q=fixture", "/api/models", "/api/projects", "/api/usage", "/api/tasks", "/api/overview", "/api/conversations/fixture-task", "/api/conversations/fixture-task/messages?after=101", "/api/tasks/fixture-task/history", "/api/conversations/fixture-task/git", "/api/conversations/fixture-task/dev/logs", "/api/projects/fixture-project/radar", "/api/projects/fixture-project/claims", "/api/projects/fixture-project/memories", "/api/tasks/fixture-task/claims", "/api/agent-prompts/fixture-prompt", "/api/agent-spawn", "/api/agent-spawn/fixture-task", "/api/management", "/api/transcribe/config", "/api/health/live", "/api/health/ready"} {
		if status, body := read(path); status != 200 {
			t.Fatalf("GET %s: %d %s", path, status, body)
		}
	}
	request, err := http.NewRequest(http.MethodGet, s.URL+"/api/conversations/search?q=fixture", nil)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Origin", s.URL)
	response, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	if response.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(response.Body)
		response.Body.Close()
		t.Fatalf("configured ephemeral Origin: %d %s", response.StatusCode, body)
	}
	response.Body.Close()
	for _, tc := range []struct {
		origin string
		status int
	}{
		{s.URL, http.StatusOK},
		{"http://127.0.0.1:1", http.StatusForbidden},
	} {
		request, err := http.NewRequest(http.MethodPost, s.URL+"/api/conversations/fixture-task/follow-up", strings.NewReader(`{"prompt":"browser delivery","requestId":"browser-origin-check"}`))
		if err != nil {
			t.Fatal(err)
		}
		request.Header.Set("Origin", tc.origin)
		request.Header.Set("Content-Type", "application/json")
		response, err := client.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(response.Body)
		response.Body.Close()
		if response.StatusCode != tc.status {
			t.Fatalf("browser POST Origin %s: %d %s", tc.origin, response.StatusCode, body)
		}
	}
	if status, _ := read("/internal/fixture-state"); status != 404 {
		t.Fatal("private worker state exposed")
	}
	if status, _ := read("/api/conversations/fixture-task/messages?before=100&after=10"); status != 400 {
		t.Fatal("message cursor validation lost")
	}
	if status, _ := read("/api/conversations/fixture-task/git/diff?staged=invalid"); status != 400 {
		t.Fatal("git validation lost")
	}
	for _, tc := range []struct {
		path, body string
		status     int
	}{
		{"/api/conversations", `{"prompt":"new"}`, 201},
		{"/api/conversations/fixture-task/follow-up", `{"prompt":"hello","requestId":"fixture-request"}`, 200},
		{"/api/conversations/fixture-task/scx/pause", `{}`, 200},
		{"/api/conversations/fixture-task/terminal/resume", `{}`, 200},
		{"/api/conversations/fixture-task/review", `{"reviewed":true,"completionStamp":"fixture-stamp"}`, 200},
		{"/api/conversations/fixture-task/dev/start", `{}`, 200},
		{"/api/tasks", `{"projectId":"fixture-project","agent":"codex","prompt":"new"}`, 201},
		{"/api/tasks/fixture-task/claims", `{"files":["one.go"]}`, 200},
		{"/api/agent-spawn", `{"prompt":"spawn one","requestId":"fixture-spawn"}`, 201},
		{"/api/tasks/fixture-task/claims/release", `{}`, 200},
		{"/api/projects/fixture-project/memories", `{"content":"fixture memory"}`, 201},
		{"/api/transcribe", `{"audio":"YQ=="}`, 200},
		{"/api/conversations/fixture-task/follow-up", `[]`, 400},
	} {
		resp, err := client.Post(s.URL+tc.path, "application/json", strings.NewReader(tc.body))
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != tc.status {
			t.Fatalf("POST %s: %d %s", tc.path, resp.StatusCode, body)
		}
	}
	response, err = client.Post(s.URL+"/api/uploads", "application/json", strings.NewReader(`{"projectId":"fixture-project","name":"image.png","data":"iVBORw0KGgo="}`))
	if err != nil {
		t.Fatal(err)
	}
	var upload map[string]any
	err = json.NewDecoder(response.Body).Decode(&upload)
	response.Body.Close()
	if err != nil || response.StatusCode != http.StatusCreated || upload["mime"] != "image/png" {
		t.Fatalf("native upload: %d %v %v", response.StatusCode, upload, err)
	}
	if status, body := read(upload["url"].(string)); status != http.StatusOK || body != "\x89PNG\r\n\x1a\n" {
		t.Fatalf("native upload serving: %d %q", status, body)
	}

	// These are real TCP clients crossing Go -> Unix socket -> Python snapshots.
	const count = 100
	responses := make([]*http.Response, count)
	defer func() {
		for _, resp := range responses {
			if resp != nil {
				resp.Body.Close()
			}
		}
	}()
	errCh := make(chan error, count)
	var wg sync.WaitGroup
	for i := range responses {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			resp, err := client.Get(s.URL + "/api/conversations/fixture-task/events?after=101&devAfter=300")
			if err != nil {
				errCh <- err
				return
			}
			responses[i] = resp
			frame, err := nextFrame(bufio.NewReader(resp.Body))
			if err != nil || !strings.Contains(frame, "id: 102:301") || !strings.Contains(frame, "second fixture message") || strings.Contains(frame, "first fixture message") {
				errCh <- fmt.Errorf("SSE replay (HTTP %d): %q %v", resp.StatusCode, frame, err)
			}
		}(i)
	}
	wg.Wait()
	close(errCh)
	for err := range errCh {
		t.Error(err)
	}
	if t.Failed() {
		return
	}
	status, body := read("/api/health")
	var health map[string]any
	if err := json.Unmarshal([]byte(body), &health); err != nil {
		t.Fatal(err)
	}
	if status != 200 || health["runtime"] != "go" || health["domain_runtime"] != "python" || health["stream_cap"] != nil || health["live_streams"] != float64(count) {
		t.Fatalf("inaccurate native health: %d %+v", status, health)
	}
	for _, resp := range responses {
		resp.Body.Close()
	}
	deadline := time.Now().Add(3 * time.Second)
	for streams.Live() != 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if streams.Live() != 0 {
		t.Fatal("SSE clients leaked after disconnect")
	}
	for _, path := range []string{"/api/events?after=201", "/api/tasks/fixture-task/events?after=201"} {
		resp, err := client.Get(s.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		reader := bufio.NewReader(resp.Body)
		_, err = nextFrame(reader) // connection comment
		frame, frameErr := nextFrame(reader)
		resp.Body.Close()
		if err != nil || frameErr != nil || !strings.Contains(frame, "id: 202") {
			t.Fatalf("global/task SSE: %q %v %v", frame, err, frameErr)
		}
	}
}

func nextFrame(r *bufio.Reader) (string, error) {
	var frame strings.Builder
	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return "", err
		}
		frame.WriteString(line)
		if line == "\n" {
			return frame.String(), nil
		}
	}
}
