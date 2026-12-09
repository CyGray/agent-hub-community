package codemode

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
	"agent-hub/internal/tools"
)

func setupCodeModeFixture(t *testing.T, cfgOverride *Config) (*Engine, *tools.Executor) {
	t.Helper()
	tmp := t.TempDir()
	projDir := filepath.Join(tmp, "repo")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(projDir, "readme.txt"), []byte("hello world"), 0o644)

	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		INSERT INTO projects VALUES ('p1', 'Repo', '` + filepath.ToSlash(projDir) + `', 'main', '2026-11-23T00:00:00Z');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()

	s := store.Open(store.Config{TasksDBPath: tasksDB})
	t.Cleanup(func() { _ = s.Close() })

	workerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/conversations" && r.Method == http.MethodPost {
			_, _ = w.Write([]byte(`{"id":"t-created","title":"Created","project_id":"p1","project_name":"Repo","agent":"codex","status":"queued","read_only":false,"permission_mode":"yolo"}`))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(workerSrv.Close)

	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	execObj := tools.NewExecutor(tools.Config{
		RootDir:           rootDir,
		HomeDir:           tmp,
		FileAccess:        true,
		ShellAccess:       true,
		WorkspacesEnabled: true,
		CodeModeEnabled:   true,
	}, s, &http.Client{Transport: rtRewrite{workerSrv.URL}}, metrics.New(), func() int64 { return 0 })

	cfg := DefaultConfig(nil)
	if cfgOverride != nil {
		cfg = *cfgOverride
	}
	eng := NewEngine(execObj, cfg)
	t.Cleanup(func() { _ = eng.Close() })
	return eng, execObj
}

type rtRewrite struct{ target string }

func (rt rtRewrite) RoundTrip(r *http.Request) (*http.Response, error) {
	c := r.Clone(r.Context())
	c.URL.Scheme = "http"
	c.URL.Host = strings.TrimPrefix(rt.target, "http://")
	c.RequestURI = ""
	return http.DefaultTransport.RoundTrip(c)
}

func TestSearchAndSchemas(t *testing.T) {
	eng, _ := setupCodeModeFixture(t, nil)
	ident := tools.Identity{UID: "u1", Email: "fixture-08048167a2@example.test", Scopes: []string{"hub:read"}}

	res, err := eng.CallMetaTool(context.Background(), "search", map[string]any{
		"query":           "list_projects",
		"include_schemas": true,
	}, ident)
	if err != nil {
		t.Fatal(err)
	}
	list := res["tools"].([]map[string]any)
	if len(list) == 0 || list[0]["name"] != "list_projects" {
		t.Fatalf("unexpected search results: %+v", res)
	}

	sch, err := eng.CallMetaTool(context.Background(), "search", map[string]any{
		"names": []any{"list_projects", "start_conversation"},
	}, ident)
	if err != nil {
		t.Fatal(err)
	}
	schemas := sch["schemas"].(map[string]any)
	if schemas["list_projects"] == nil || schemas["start_conversation"] == nil {
		t.Fatalf("missing requested schemas: %+v", sch)
	}
}

func TestExecuteReadOnlyIsolationAndAuditLog(t *testing.T) {
	eng, _ := setupCodeModeFixture(t, nil)
	rwIdent := tools.Identity{UID: "u1", Email: "fixture-08048167a2@example.test", Scopes: []string{"hub:read", "hub:write"}}

	// Mutating tool rejected inside execute_readonly even with hub:write
	_, err := eng.ExecuteReadOnly(context.Background(), map[string]any{
		"code": `call_tool("start_conversation", {"project_id": "p1", "prompt": "hi"})`,
	}, rwIdent)
	if err == nil {
		t.Fatal("expected execute_readonly to block start_conversation")
	}

	// Read-only parallel fan-out works cleanly & emits ordered audit entries + stdout
	res, err := eng.ExecuteReadOnly(context.Background(), map[string]any{
		"code": `print("hi monty")
rows = call_tools_parallel([
    {"name": "list_projects"},
    {"name": "get_profile"},
    {"name": "get_hub_overview"},
])
{"proj_count": len(rows[0]["projects"]), "email": rows[1]["email"], "total": rows[2]["active_total"]}`,
	}, rwIdent)
	if err != nil {
		t.Fatalf("ExecuteReadOnly failed: %v", err)
	}
	if res["tool_call_count"] != 3 {
		t.Fatalf("expected 3 audited tool calls, got %+v", res)
	}
	if !strings.Contains(strArg(res["stdout"]), "hi monty") {
		t.Fatalf("expected captured stdout, got %q", res["stdout"])
	}
	rMap := res["result"].(map[string]any)
	if rMap["email"] != "fixture-08048167a2@example.test" {
		t.Fatalf("unexpected script result: %+v", rMap)
	}
}

func TestExecuteWriteAndInsufficientScopeAndTimeoutAudit(t *testing.T) {
	ctx := context.Background()
	eng, _ := setupCodeModeFixture(t, nil)

	roIdent := tools.Identity{UID: "u1", Email: "fixture-08048167a2@example.test", Scopes: []string{"hub:read"}}
	_, err := eng.Execute(ctx, map[string]any{
		"code": `call_tool("start_conversation", {"project_id": "p1", "prompt": "hi"})`,
	}, roIdent)
	var ise *InsufficientScopeError
	if !errors.As(err, &ise) {
		t.Fatalf("expected InsufficientScopeError for read-only token calling start_conversation, got %v", err)
	}

	rwIdent := tools.Identity{UID: "u1", Email: "fixture-08048167a2@example.test", Scopes: []string{"hub:read", "hub:write"}}
	res, err := eng.Execute(ctx, map[string]any{
		"code": `p = call_tool("list_projects")
c = call_tool("start_conversation", {"project_id": "p1", "prompt": "hi"})
{"first_id": p["projects"][0]["id"], "created": c["id"]}`,
	}, rwIdent)
	if err != nil {
		t.Fatalf("Execute write failed: %v", err)
	}
	if res["result"].(map[string]any)["created"] != "t-created" {
		t.Fatalf("unexpected create result: %+v", res)
	}

	// Short wall-clock timeout after one committed tool call preserves partial audit log!
	shortCfg := DefaultConfig(nil)
	shortCfg.MaxWall = 450 * time.Millisecond
	engShort, _ := setupCodeModeFixture(t, &shortCfg)
	_, terr := engShort.Execute(ctx, map[string]any{
		"code": `call_tool("start_conversation", {"project_id": "p1", "prompt": "committed first"})
call_tool("run_command", {"command": "sleep 2"})`,
	}, rwIdent)
	var cme *CodeModeError
	if !errors.As(terr, &cme) || cme.Status != http.StatusRequestTimeout {
		t.Fatalf("expected 408 CodeModeError timeout, got %v", terr)
	}
	if len(cme.ToolCalls) < 1 || cme.ToolCalls[0].Name != "start_conversation" || !cme.ToolCalls[0].OK || !cme.ToolCalls[0].Mutating {
		t.Fatalf("expected partial audit trail preserving committed mutating call, got %+v", cme.ToolCalls)
	}
}
