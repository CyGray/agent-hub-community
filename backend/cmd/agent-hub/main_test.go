package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"agent-hub/internal/conversations"
	"agent-hub/internal/edge"
	"agent-hub/internal/mcpauth"
	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

type healthRoundTripper func(*http.Request) (*http.Response, error)

func (f healthRoundTripper) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestListenAddress(t *testing.T) {
	for _, tc := range []struct{ host, port, want string }{
		{"127.0.0.1", "8787", "127.0.0.1:8787"},
		{"localhost", "0", "localhost:0"},
		{"::1", "8787", "[::1]:8787"},
	} {
		got, err := listenAddress(tc.host, tc.port)
		if err != nil || got != tc.want {
			t.Fatalf("%+v: got %q, %v", tc, got, err)
		}
	}
	for _, tc := range [][2]string{{"0.0.0.0", "8787"}, {"192.168.1.2", "8787"}, {"127.0.0.1", "-1"}, {"localhost", "65536"}, {"localhost", "http"}} {
		if _, err := listenAddress(tc[0], tc[1]); err == nil {
			t.Fatalf("accepted %v", tc)
		}
	}
}

func TestServeHealthPreservesDomainReadinessFailure(t *testing.T) {
	client := &http.Client{Transport: healthRoundTripper(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/internal/health" || r.Host != "worker" {
			t.Fatalf("health requested %s Host=%q", r.URL, r.Host)
		}
		return &http.Response{
			StatusCode: http.StatusServiceUnavailable,
			Body:       io.NopCloser(strings.NewReader(`{"ok":false,"ready":false,"status":"not_ready","database_ready":false}`)),
			Header:     make(http.Header),
		}, nil
	})}
	request := httptest.NewRequest(http.MethodGet, "/api/health/ready", nil)
	response := httptest.NewRecorder()
	serveHealth(response, request, client, 3)
	if response.Code != http.StatusServiceUnavailable {
		t.Fatalf("health status = %d", response.Code)
	}
	if response.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("health response is cacheable")
	}
	if !strings.Contains(response.Body.String(), `"runtime":"go"`) || !strings.Contains(response.Body.String(), `"live_streams":3`) || !strings.Contains(response.Body.String(), `"domain_runtime":"python"`) {
		t.Fatalf("missing merged health fields: %s", response.Body.String())
	}
}

func TestNotifyTaskID(t *testing.T) {
	for _, tc := range []struct {
		path string
		want string
	}{
		{"/api/conversations/conv-1/follow-up", "conv-1"},
		{"/api/conversations/conv-1/scx/pause", "conv-1"},
		{"/api/conversations/conv%201/review", "conv 1"},
		{"/api/tasks/task-2/claims", "task-2"},
		{"/api/tasks/task-2/claims/release", "task-2"},
		{"/api/conversations", ""},
		{"/api/tasks", ""},
		{"/api/agent-spawn", ""},
		{"/api/projects/p1/memories", ""},
		{"/api/uploads", ""},
	} {
		if got := notifyTaskID(tc.path); got != tc.want {
			t.Errorf("notifyTaskID(%q) = %q, want %q", tc.path, got, tc.want)
		}
	}
}

func TestServePerformanceMergesHTTPMetrics(t *testing.T) {
	client := &http.Client{Transport: healthRoundTripper(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/api/performance" || r.URL.RawQuery != "days=7" || r.Host != "worker" {
			t.Fatalf("performance requested %s Host=%q", r.URL, r.Host)
		}
		return &http.Response{
			StatusCode: http.StatusOK,
			Body:       io.NopCloser(strings.NewReader(`{"window_days":7,"agents":[]}`)),
			Header:     make(http.Header),
		}, nil
	})}
	rec := metrics.New()
	rec.Record("GET", "/api/conversations", http.StatusOK, 12*time.Millisecond)
	request := httptest.NewRequest(http.MethodGet, "/api/performance?days=7", nil)
	response := httptest.NewRecorder()
	servePerformance(response, request, client, rec, 2)
	if response.Code != http.StatusOK {
		t.Fatalf("performance status = %d", response.Code)
	}
	if response.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("performance response is cacheable")
	}
	body := response.Body.String()
	if !strings.Contains(body, `"window_days":7`) || !strings.Contains(body, `"live_streams":2`) || !strings.Contains(body, `"GET /api/conversations"`) {
		t.Fatalf("missing merged http metrics: %s", body)
	}
}

func TestServePerformanceForwardsForceSync(t *testing.T) {
	client := &http.Client{Transport: healthRoundTripper(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/api/performance" || r.URL.Query().Get("force_sync") != "true" {
			t.Fatalf("performance requested %s", r.URL)
		}
		deadline, ok := r.Context().Deadline()
		if !ok || time.Until(deadline) <= 10*time.Second {
			t.Fatalf("expected extended timeout for force_sync=true, got ok=%v rem=%v", ok, time.Until(deadline))
		}
		return &http.Response{
			StatusCode: http.StatusOK,
			Body:       io.NopCloser(strings.NewReader(`{"window_days":7,"sync":{"skipped":false}}`)),
			Header:     make(http.Header),
		}, nil
	})}
	request := httptest.NewRequest(http.MethodGet, "/api/performance?days=7&force_sync=true", nil)
	response := httptest.NewRecorder()
	servePerformance(response, request, client, nil, 0)
	if response.Code != http.StatusOK {
		t.Fatalf("performance force_sync status = %d", response.Code)
	}
	if !strings.Contains(response.Body.String(), `"skipped":false`) {
		t.Fatalf("unexpected body: %s", response.Body.String())
	}
}

func TestDualListenerBoundaryIsolation(t *testing.T) {
	tmp := t.TempDir()
	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	db, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = db.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
	`)
	_ = db.Close()

	cfgJSON := `{
		"issuer": "https://hub.example",
		"allowed_emails": ["owner@example.com"],
		"firebase": {"projectId": "proj", "apiKey": "key"},
		"db_path": "` + filepath.ToSlash(filepath.Join(tmp, "mcp.sqlite3")) + `",
		"listen_host": "127.0.0.1",
		"listen_port": 8791,
		"events_enabled": false,
		"code_mode": true
	}`
	mcpCfg, err := mcpauth.ParseConfig([]byte(cfgJSON))
	if err != nil {
		t.Fatal(err)
	}

	if _, err := validateSeparateMCPAddress("127.0.0.1:8791", mcpCfg); err == nil {
		t.Fatal("expected validateSeparateMCPAddress to refuse sharing Hub UI port")
	}
	if _, err := validateSeparateMCPAddress("127.0.0.1:8787", mcpCfg); err != nil {
		t.Fatalf("unexpected validateSeparateMCPAddress failure: %v", err)
	}

	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	hubBackend := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/health/live":
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			_, _ = w.Write([]byte(`{"ok":true,"status":"live","runtime":"go"}`))
		case "/api/conversations":
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			_, _ = w.Write([]byte(`{"conversations":[]}`))
		default:
			http.NotFound(w, r)
		}
	})

	hubListener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer hubListener.Close()
	hubPort := hubListener.Addr().(*net.TCPAddr).Port

	hubHandler, err := edge.New(edge.Config{
		Root:           rootDir,
		Backend:        hubBackend,
		AllowedHosts:   []string{"127.0.0.1", "localhost"},
		AllowedOrigins: []string{"http://127.0.0.1"},
		LoopbackPort:   hubPort,
	})
	if err != nil {
		t.Fatal(err)
	}

	mcpSrv, mcpCleanup, err := buildEmbeddedMCP(rootDir, mcpCfg, store.Config{TasksDBPath: tasksDB}, &http.Client{}, metrics.New(), func() int64 { return 0 })
	if err != nil {
		t.Fatal(err)
	}
	defer mcpCleanup()

	hubHTTP := httptest.NewUnstartedServer(hubHandler)
	hubHTTP.Listener = hubListener
	hubHTTP.Start()
	defer hubHTTP.Close()

	mcpHTTP := httptest.NewServer(mcpSrv.Handler)
	defer mcpHTTP.Close()

	// MCP listener serves MCP/OAuth routes and NEVER exposes Hub UI/API routes.
	res, err := http.Get(mcpHTTP.URL + "/healthz")
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		t.Fatalf("MCP /healthz status = %d", res.StatusCode)
	}
	var health map[string]any
	if err := json.NewDecoder(res.Body).Decode(&health); err != nil || health["runtime"] != "go" {
		t.Fatalf("unexpected MCP /healthz payload: %+v (%v)", health, err)
	}

	for _, path := range []string{"/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server"} {
		r, err := http.Get(mcpHTTP.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("MCP %s status = %d", path, r.StatusCode)
		}
	}

	unauthMCP, err := http.Post(mcpHTTP.URL+"/mcp", "application/json", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	if err != nil {
		t.Fatal(err)
	}
	unauthMCP.Body.Close()
	if unauthMCP.StatusCode != http.StatusUnauthorized {
		t.Fatalf("MCP /mcp unauthenticated status = %d, want 401", unauthMCP.StatusCode)
	}

	for _, hubOnly := range []string{"/", "/api/conversations"} {
		r, err := http.Get(mcpHTTP.URL + hubOnly)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if r.StatusCode != http.StatusNotFound {
			t.Fatalf("MCP listener leaked Hub route %s with status %d", hubOnly, r.StatusCode)
		}
	}

	// Hub listener serves Hub UI/API and NEVER exposes MCP or OAuth endpoints.
	for _, hubPath := range []string{"/", "/api/health/live"} {
		r, err := http.Get(hubHTTP.URL + hubPath)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if r.StatusCode != http.StatusOK {
			t.Fatalf("Hub %s status = %d", hubPath, r.StatusCode)
		}
	}
	for _, mcpOnly := range []string{"/mcp", "/.well-known/oauth-authorization-server"} {
		r, err := http.Get(hubHTTP.URL + mcpOnly)
		if err != nil {
			t.Fatal(err)
		}
		r.Body.Close()
		if r.StatusCode == http.StatusOK {
			t.Fatalf("Hub listener unexpectedly served MCP route %s (%d)", mcpOnly, r.StatusCode)
		}
	}
}

func TestGoStateCoordinatorHTTPAndSSEFanout(t *testing.T) {
	ctx := context.Background()
	tmp := t.TempDir()
	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	metricsDB := filepath.Join(tmp, "metrics.sqlite3")

	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		INSERT INTO projects VALUES ('p1', 'Proj', '/tmp/proj', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO tasks(id,project_id,project_path,agent,native_session_id,prompt,created_at,started_at,finished_at,status,exit_code,read_only,model,permission_mode,log_path)
		VALUES ('t1','p1','/tmp/proj','codex','nat-1','Ship phase 3','2026-11-23T01:00:00Z','2026-11-23T01:00:01Z','2026-11-23T01:00:10Z','finished',0,0,'gpt-6.1-sol','yolo','/tmp/t1.log');
		INSERT INTO events(task_id,created_at,stream,text) VALUES ('t1','2026-11-23T01:00:09Z','native','{"role":"assistant","text":"Done"}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()

	var (
		mu       sync.Mutex
		notified []string
	)
	recordNotify := func(tid string) {
		mu.Lock()
		notified = append(notified, tid)
		mu.Unlock()
	}

	roStore := store.Open(store.Config{TasksDBPath: tasksDB, MetricsDBPath: metricsDB})
	defer roStore.Close()

	coord, err := conversations.Open(conversations.Config{
		TasksDBPath: tasksDB,
		OnNotify:    recordNotify,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer coord.Close()

	_, err = tdbExec(tasksDB, `INSERT INTO conversation_meta(task_id, agent_done_at, agent_done_summary) VALUES ('t1', '2026-11-23T01:00:10Z', 'Done')`)
	if err != nil {
		t.Fatal(err)
	}

	rollup, err := metrics.OpenRollup(metrics.RollupConfig{TasksDBPath: tasksDB, MetricsDBPath: metricsDB})
	if err != nil {
		t.Fatal(err)
	}
	defer rollup.Close()

	httpMetrics := metrics.New()
	workerNeverCalled := &http.Client{Transport: healthRoundTripper(func(r *http.Request) (*http.Response, error) {
		t.Fatalf("unexpected Python worker call for Go-owned route: %s %s", r.Method, r.URL.Path)
		return nil, nil
	})}

	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if handleGoStateAPI(w, r, coord, roStore, recordNotify) {
			return
		}
		if r.Method == http.MethodGet && r.URL.Path == "/api/performance" {
			servePerformanceDirect(w, r, roStore, rollup, workerNeverCalled, httpMetrics, 0)
			return
		}
		http.NotFound(w, r)
	})
	srv := httptest.NewServer(handler)
	defer srv.Close()

	post := func(path, body string) map[string]any {
		resp, err := http.Post(srv.URL+path, "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			b, _ := io.ReadAll(resp.Body)
			t.Fatalf("POST %s status=%d body=%s", path, resp.StatusCode, b)
		}
		var doc map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&doc)
		return doc
	}

	// Rename
	renDoc := post("/api/conversations/t1/rename", `{"title":"Phase 3 Go Owned"}`)
	if renDoc["title"] != "Phase 3 Go Owned" {
		t.Fatalf("rename title=%v", renDoc["title"])
	}

	// Review
	revDoc := post("/api/conversations/t1/review", `{"reviewed":true,"completionStamp":"2026-11-23T01:00:10Z:1"}`)
	if revDoc["reviewed_completion_stamp"] != "2026-11-23T01:00:10Z:1" {
		t.Fatalf("review stamp=%v", revDoc["reviewed_completion_stamp"])
	}

	// Archive -> Restore
	archDoc := post("/api/conversations/t1/archive", `{}`)
	if archDoc["archived_at"] == nil {
		t.Fatalf("expected archived_at set: %+v", archDoc)
	}
	restDoc := post("/api/conversations/t1/restore", `{}`)
	if restDoc["archived_at"] != nil {
		t.Fatalf("expected archived_at cleared: %+v", restDoc)
	}

	// Queue cancel via Go state API
	if err := coord.QueueTurn(ctx, "t1", "req-go-q1", "fp-q1", "queued prompt", "message"); err != nil {
		t.Fatal(err)
	}
	qm, _ := coord.ListQueuedMessages(ctx, "t1")
	if len(qm) != 1 {
		t.Fatalf("expected 1 queued row, got %+v", qm)
	}
	qDoc := post("/api/conversations/t1/queue", `{"queueId":1,"action":"cancel"}`)
	if qDoc["queued_count"].(float64) != 0 {
		t.Fatalf("expected queued_count=0 after cancel, got %+v", qDoc)
	}

	// Direct Go /api/performance with force_sync=true
	perfResp, err := http.Get(srv.URL + "/api/performance?days=7&force_sync=true")
	if err != nil || perfResp.StatusCode != http.StatusOK {
		t.Fatalf("/api/performance failed: %v %+v", err, perfResp)
	}
	var perfDoc map[string]any
	_ = json.NewDecoder(perfResp.Body).Decode(&perfDoc)
	perfResp.Body.Close()
	syncMap, _ := perfDoc["sync"].(map[string]any)
	if syncMap["skipped"] != false || int(syncMap["synced"].(float64)) != 1 {
		t.Fatalf("unexpected direct performance sync metadata: %+v", perfDoc)
	}

	mu.Lock()
	if len(notified) < 5 {
		t.Fatalf("expected SSE fan-out notifications for mutations, got %v", notified)
	}
	mu.Unlock()
}

func TestServeHealthGoStateOverridesPythonDispatcherFlag(t *testing.T) {
	tmp := t.TempDir()
	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	if _, err := tdbExec(tasksDB, `CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, path TEXT, default_branch TEXT, created_at TEXT);
		CREATE TABLE tasks(id TEXT PRIMARY KEY, project_id TEXT, project_path TEXT, branch TEXT, agent TEXT, model TEXT, permission_mode TEXT, read_only INTEGER, status TEXT, prompt TEXT, created_at TEXT, started_at TEXT, finished_at TEXT, exit_code INTEGER, error TEXT, worktree TEXT, commit_sha TEXT, pr_url TEXT, native_session_id TEXT);
		CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, created_at TEXT, stream TEXT, text TEXT);`); err != nil {
		t.Fatal(err)
	}
	coord, err := conversations.Open(conversations.Config{TasksDBPath: tasksDB})
	if err != nil {
		t.Fatal(err)
	}
	defer coord.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	coord.StartDispatcher(ctx)

	var dbReady atomicBool
	dbReady.Store(true)
	workerClient := &http.Client{
		Transport: healthRoundTripper(func(*http.Request) (*http.Response, error) {
			body := `{"database_ready":true,"queue_dispatcher_alive":false,"queue_dispatcher_ready":false,"ok":false,"ready":false,"status":"not_ready"}`
			if !dbReady.Load() {
				body = `{"database_ready":false,"queue_dispatcher_alive":false,"queue_dispatcher_ready":false,"ok":false,"ready":false,"status":"not_ready"}`
			}
			return &http.Response{
				StatusCode: http.StatusServiceUnavailable,
				Header:     http.Header{"Content-Type": {"application/json"}},
				Body:       io.NopCloser(strings.NewReader(body)),
			}, nil
		}),
	}

	callHealth := func() (int, map[string]any) {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, "/api/health/ready", nil)
		serveHealthWithState(rec, req, workerClient, 2, coord, nil)
		var doc map[string]any
		if err := json.NewDecoder(rec.Body).Decode(&doc); err != nil {
			t.Fatal(err)
		}
		return rec.Code, doc
	}

	// 1) Worker reports python dispatcher false while db ready and Go dispatcher alive -> 200 ready
	code, doc := callHealth()
	if code != http.StatusOK || doc["ready"] != true || doc["queue_dispatcher_alive"] != true || doc["go_state"] != true {
		t.Fatalf("expected 200 ready under Go state, got code=%d doc=%+v", code, doc)
	}

	// 2) Database not ready while Go dispatcher alive -> 503 not_ready
	dbReady.Store(false)
	code, doc = callHealth()
	if code != http.StatusServiceUnavailable || doc["ready"] != false {
		t.Fatalf("expected 503 when db_ready=false, got code=%d doc=%+v", code, doc)
	}

	// 3) After coord.Stop(), database_ready=true still returns 503 with queue_dispatcher_alive=false
	dbReady.Store(true)
	coord.Stop()
	code, doc = callHealth()
	if code != http.StatusServiceUnavailable || doc["ready"] != false || doc["queue_dispatcher_alive"] != false {
		t.Fatalf("expected 503 after coord.Stop(), got code=%d doc=%+v", code, doc)
	}
}

type atomicBool struct{ mu sync.Mutex; v bool }

func (a *atomicBool) Store(v bool) { a.mu.Lock(); a.v = v; a.mu.Unlock() }
func (a *atomicBool) Load() bool   { a.mu.Lock(); defer a.mu.Unlock(); return a.v }

func tdbExec(path, query string) (sql.Result, error) {
	db, err := sql.Open("sqlite", path)
	if err != nil {
		return nil, err
	}
	defer db.Close()
	return db.Exec(query)
}
