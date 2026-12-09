package tools

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

func setupToolsFixture(t *testing.T) (*Executor, *store.Store, string, string) {
	t.Helper()
	tmp := t.TempDir()
	projDir := filepath.Join(tmp, "repo")
	wsRoot := filepath.Join(tmp, "worktrees")
	wsDir := filepath.Join(wsRoot, "proj-one", "coding-1111222233334444")
	outsideDir := filepath.Join(tmp, "outside")
	for _, d := range []string{projDir, wsDir, outsideDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	runGit := func(dir string, args ...string) {
		t.Helper()
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=Test", "GIT_AUTHOR_EMAIL=fixture-b356a2bf16@example.test", "GIT_COMMITTER_NAME=Test", "GIT_COMMITTER_EMAIL=fixture-b356a2bf16@example.test")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %v\n%s", args, err, out)
		}
	}
	runGit(projDir, "init")
	if err := os.WriteFile(filepath.Join(projDir, "hello.txt"), []byte("line1\nline2\nline3\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(projDir, ".env"), []byte("SECRET_KEY=topsecret\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(projDir, ".env.example"), []byte("SECRET_KEY=changeme\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(projDir, "bin.dat"), []byte{0, 1, 2, 3, 0}, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(outsideDir, "secret.txt"), []byte("outside!"), 0o644); err != nil {
		t.Fatal(err)
	}
	_ = os.Symlink(filepath.Join(outsideDir, "secret.txt"), filepath.Join(projDir, "escape.txt"))
	runGit(projDir, "add", "hello.txt", ".env.example")
	runGit(projDir, "commit", "-m", "initial commit")

	// Workspace repo
	runGit(wsDir, "init")
	if err := os.WriteFile(filepath.Join(wsDir, "app.py"), []byte("print('ok')\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	runGit(wsDir, "add", "app.py")
	runGit(wsDir, "commit", "-m", "ws base")
	headOut, _ := exec.Command("git", "-C", wsDir, "rev-parse", "HEAD").Output()
	wsHead := strings.TrimSpace(string(headOut))

	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	metricsDB := filepath.Join(tmp, "metrics.sqlite3")
	wsDB := filepath.Join(tmp, "workspaces.sqlite3")

	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		CREATE TABLE conversation_meta (task_id TEXT PRIMARY KEY, title TEXT, archived_at TEXT, scx_name TEXT, native_path TEXT, native_offset INTEGER NOT NULL DEFAULT 0, import_error TEXT, native_activity TEXT, project_id TEXT, session_project_path TEXT, last_activity_at TEXT, checkpoint_text TEXT, checkpoint_at TEXT, checkpoint_source_id INTEGER, checkpoint_source TEXT, attention_reason TEXT, last_summary TEXT, pending_prompt TEXT, session_name TEXT, agent_done_at TEXT, agent_done_summary TEXT, reviewed_completion_stamp TEXT, resolved_error TEXT, parent_task_id TEXT, spawn_role TEXT, spawn_kind TEXT, spawn_depth INTEGER NOT NULL DEFAULT 0, dismissed_prompt TEXT);
		CREATE TABLE conversation_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, prompt TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', created_at TEXT NOT NULL, delivered_at TEXT, error TEXT, queue_order INTEGER);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		CREATE TABLE file_claims (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, task_id TEXT NOT NULL, file_path TEXT NOT NULL, claim_type TEXT NOT NULL DEFAULT 'exclusive', intent TEXT, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL);
		CREATE TABLE project_memories (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, category TEXT NOT NULL, key TEXT, content TEXT NOT NULL, source_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
		INSERT INTO projects VALUES ('p1', 'Repo', '` + filepath.ToSlash(projDir) + `', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,status,log_path,read_only,model,permission_mode,worktree,branch)
			VALUES ('t1','p1','` + filepath.ToSlash(projDir) + `','codex','Check repo','2026-11-23T01:00:00Z','running','/tmp/t1.log',0,'gpt-6.1-sol','yolo','` + filepath.ToSlash(projDir) + `','main');
		INSERT INTO events(task_id,created_at,stream,text) VALUES ('t1','2026-11-23T01:00:01Z','input','Check repo');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()

	mdb, _ := sql.Open("sqlite", metricsDB)
	_, _ = mdb.Exec(`CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
		CREATE TABLE task_metrics (task_id TEXT PRIMARY KEY, project_id TEXT, agent TEXT NOT NULL, model TEXT, title TEXT, status TEXT NOT NULL, exit_code INTEGER, read_only INTEGER NOT NULL DEFAULT 1, created_at TEXT, started_at TEXT, finished_at TEXT, last_activity_at TEXT, duration_ms INTEGER, turn_count INTEGER NOT NULL DEFAULT 0, assistant_turns INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, tool_categories_json TEXT NOT NULL DEFAULT '{}', thrash_turns INTEGER NOT NULL DEFAULT 0, question_count INTEGER NOT NULL DEFAULT 0, avg_turn_ms INTEGER, p50_turn_ms INTEGER, p95_turn_ms INTEGER, max_turn_ms INTEGER, avg_ttfa_ms INTEGER, p50_ttfa_ms INTEGER, p95_ttfa_ms INTEGER, avg_queue_wait_ms INTEGER, max_queue_wait_ms INTEGER, delivery_total INTEGER NOT NULL DEFAULT 0, delivery_failed INTEGER NOT NULL DEFAULT 0, delivery_uncertain INTEGER NOT NULL DEFAULT 0, has_error INTEGER NOT NULL DEFAULT 0, has_import_error INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, shipped INTEGER NOT NULL DEFAULT 0, error_text TEXT, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, source_max_event_id INTEGER NOT NULL DEFAULT 0, source_signature TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL);
		CREATE TABLE turn_metrics (task_id TEXT NOT NULL, turn_index INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT, project_id TEXT, started_at TEXT NOT NULL, first_activity_at TEXT, ended_at TEXT, ttfa_ms INTEGER, duration_ms INTEGER, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, thrash INTEGER NOT NULL DEFAULT 0, had_question INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0, categories_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (task_id, turn_index));`)
	mdb.Close()

	wdb, _ := sql.Open("sqlite", wsDB)
	_, err = wdb.Exec(`
		CREATE TABLE coding_workspaces (workspace_id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, owner_email TEXT NOT NULL DEFAULT '', project_id TEXT NOT NULL, project_name TEXT, repo_path TEXT NOT NULL, path TEXT NOT NULL UNIQUE, branch TEXT NOT NULL, base_ref TEXT NOT NULL, base_commit TEXT NOT NULL, remote TEXT, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_uid, request_id));
		CREATE TABLE coding_workspace_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, owner_uid TEXT NOT NULL, operation TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', exit_code INTEGER, created_at TEXT NOT NULL);
		INSERT INTO coding_workspaces VALUES ('ws-1111222233334444','uid-owner','fixture-0641b64a51@example.test','p1','Repo','` + filepath.ToSlash(projDir) + `','` + filepath.ToSlash(wsDir) + `','hub-ws/b1','main','` + wsHead + `','origin','req-1','fp-1','active','2026-11-23T00:00:00Z','2026-11-23T00:00:00Z');
	`)
	if err != nil {
		t.Fatal(err)
	}
	wdb.Close()

	s := store.Open(store.Config{TasksDBPath: tasksDB, MetricsDBPath: metricsDB, WorkspacesDBPath: wsDB})
	t.Cleanup(func() { _ = s.Close() })

	workerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/health" {
			_, _ = w.Write([]byte(`{"ok":true,"ready":true,"status":"ready","runtime":"go"}`))
			return
		}
		if r.URL.Path == "/api/conversations" && r.Method == http.MethodPost {
			_, _ = w.Write([]byte(`{"id":"t-new","title":"New","project_id":"p1","project_name":"Repo","agent":"codex","status":"queued","read_only":false,"permission_mode":"yolo"}`))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(workerSrv.Close)

	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	execObj := NewExecutor(Config{
		RootDir:           rootDir,
		HomeDir:           tmp,
		WorkspaceRoot:     wsRoot,
		FileAccess:        true,
		ShellAccess:       true,
		WorkspacesEnabled: true,
		CodeModeEnabled:   true,
	}, s, workerSrv.Client(), metrics.New(), func() int64 { return 0 })
	// Inject base URL translation helper? Actually workerRequest hits http://worker/... so wrap Transport cleanly:
	execObj.workerClient = &http.Client{Transport: roundTripRewrite{target: workerSrv.URL}}

	return execObj, s, projDir, wsDir
}

type roundTripRewrite struct{ target string }

func (rt roundTripRewrite) RoundTrip(r *http.Request) (*http.Response, error) {
	clone := r.Clone(r.Context())
	clone.URL.Scheme = "http"
	clone.URL.Host = strings.TrimPrefix(rt.target, "http://")
	clone.RequestURI = ""
	return http.DefaultTransport.RoundTrip(clone)
}

func TestReadSecurityBoundariesAndFileTools(t *testing.T) {
	ctx := context.Background()
	ex, _, projDir, _ := setupToolsFixture(t)
	ident := Identity{UID: "uid-owner", Email: "fixture-0641b64a51@example.test", Scopes: []string{"hub:read", "hub:write"}}

	// Credential file (.env) refused with 403
	if _, err := ex.CallTool(ctx, "read_file", map[string]any{"project_id": "p1", "path": ".env"}, ident); err == nil {
		t.Fatal("expected .env refusal")
	} else if te, ok := err.(*ToolError); !ok || te.Status != http.StatusForbidden {
		t.Fatalf("expected 403 on .env, got %v", err)
	}

	// .env.example allowed
	res, err := ex.CallTool(ctx, "read_file", map[string]any{"project_id": "p1", "path": ".env.example"}, ident)
	if err != nil || !strings.Contains(strVal(res["content"]), "changeme") {
		t.Fatalf("expected .env.example readable, got %+v err=%v", res, err)
	}

	// Symlink escaping project root refused with 403
	if _, err := ex.CallTool(ctx, "read_file", map[string]any{"project_id": "p1", "path": "escape.txt"}, ident); err == nil {
		t.Fatal("expected symlink escape refusal")
	} else if te, ok := err.(*ToolError); !ok || te.Status != http.StatusForbidden {
		t.Fatalf("expected 403 on symlink escape, got %v", err)
	}

	// Binary file refused with 415
	if _, err := ex.CallTool(ctx, "read_file", map[string]any{"project_id": "p1", "path": "bin.dat"}, ident); err == nil {
		t.Fatal("expected binary 415")
	} else if te, ok := err.(*ToolError); !ok || te.Status != http.StatusUnsupportedMediaType {
		t.Fatalf("expected 415 on binary file, got %v", err)
	}

	// edit_file dry-run and real edit
	rawHello, _ := os.ReadFile(filepath.Join(projDir, "hello.txt"))
	sum := sha256.Sum256(rawHello)
	editRes, err := ex.CallTool(ctx, "edit_file", map[string]any{
		"project_id":      "p1",
		"path":            "hello.txt",
		"expected_sha256": hex.EncodeToString(sum[:]),
		"edits":           []any{map[string]any{"old_string": "line2", "new_string": "LINE_TWO"}},
	}, ident)
	if err != nil || editRes["written"] != true {
		t.Fatalf("edit_file failed: %+v err=%v", editRes, err)
	}

	// list_files
	listRes, err := ex.CallTool(ctx, "list_files", map[string]any{"project_id": "p1", "include_hidden": true}, ident)
	if err != nil || listRes["returned"].(int) == 0 {
		t.Fatalf("list_files failed: %+v err=%v", listRes, err)
	}

	// search_files via rg (if installed)
	if _, rgErr := exec.LookPath("rg"); rgErr == nil {
		sr, serr := ex.CallTool(ctx, "search_files", map[string]any{"path": projDir, "query": "LINE_TWO"}, ident)
		if serr != nil || len(sr["matches"].([]map[string]any)) == 0 {
			t.Fatalf("search_files failed: %+v err=%v", sr, serr)
		}
	}
}

func TestHelpInsightAndWorkspaceIsolationTools(t *testing.T) {
	ctx := context.Background()
	ex, _, _, _ := setupToolsFixture(t)
	owner := Identity{UID: "uid-owner", Email: "fixture-0641b64a51@example.test", Scopes: []string{"hub:read", "hub:write"}}
	other := Identity{UID: "uid-stranger", Email: "fixture-c5c1c82169@example.test", Scopes: []string{"hub:read"}}

	// Help & Docs validation against live registry
	caps, err := ex.CallTool(ctx, "get_capabilities", nil, owner)
	if err != nil {
		t.Fatalf("get_capabilities failed: %v", err)
	}
	docsMeta := caps["documentation"].(map[string]any)
	if docsMeta["valid"] != true {
		t.Fatalf("expected MCP docs valid against Go catalog, errors=%v", docsMeta["errors"])
	}

	// Insight & Read-Only WAL tools
	for _, tc := range []struct {
		name string
		args map[string]any
	}{
		{"get_profile", nil},
		{"list_projects", nil},
		{"get_hub_overview", nil},
		{"get_project_overview", map[string]any{"project_id": "p1"}},
		{"get_project_git_status", map[string]any{"project_id": "p1"}},
		{"list_conversations", map[string]any{"limit": 10}},
		{"get_conversation", map[string]any{"conversation_id": "t1"}},
		{"get_messages", map[string]any{"conversation_id": "t1", "limit": 10}},
		{"get_agent_tree", nil},
		{"get_agent_output", map[string]any{"conversation_id": "t1", "messages": 5}},
		{"get_agent_performance", map[string]any{"days": 7, "limit": 5}},
		{"list_worktrees", map[string]any{"check_dirty": true}},
		{"get_worktree_diff", map[string]any{"conversation_id": "t1"}},
		{"get_host_health", nil},
	} {
		out, terr := ex.CallTool(ctx, tc.name, tc.args, owner)
		if terr != nil || out == nil {
			t.Fatalf("tool %s failed: %+v err=%v", tc.name, out, terr)
		}
	}

	// Workspace owner isolation
	if ws, err := ex.CallTool(ctx, "get_coding_workspace", map[string]any{"workspace_id": "ws-1111222233334444"}, owner); err != nil || ws["workspace_id"] != "ws-1111222233334444" {
		t.Fatalf("owner get_coding_workspace failed: %+v err=%v", ws, err)
	}
	if _, err := ex.CallTool(ctx, "get_coding_workspace", map[string]any{"workspace_id": "ws-1111222233334444"}, other); err == nil {
		t.Fatal("expected other UID to be rejected on workspace read")
	}
}
