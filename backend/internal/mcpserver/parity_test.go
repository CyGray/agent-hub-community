package mcpserver

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"

	"agent-hub/internal/codemode"
	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
	"agent-hub/internal/tools"
)

const pythonVenvBin = "python3"

const parityPythonDriver = `
import json, os, sys
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

repo_root = os.environ["AGENT_HUB_PARITY_ROOT"]
tmp_home = os.environ["HOME"]
tasks_db = os.environ["AGENT_HARNESS_DB"]
metrics_db = os.environ["AGENT_HUB_METRICS_DB"]
sys.path.insert(0, repo_root)
sys.path.insert(0, os.path.join(repo_root, "agent-harness"))

import harness
harness.DB_PATH = Path(tasks_db)
import conversations
import performance
import git_view
import hub_mcp_files
import hub_mcp_tools
import hub_mcp_codemode
import hub_mcp_workspace

conversations.init()

class ParityHub:
    def request(self, method, path, payload=None):
        parsed = urlparse(path)
        p = parsed.path
        q = parse_qs(parsed.query)
        parts = [unquote(part) for part in p.split("/") if part]
        if method == "GET" and p == "/api/projects":
            return conversations.cached_projects_list()
        if method == "GET" and p == "/api/tasks":
            return harness.list_tasks()
        if method == "GET" and p == "/api/agent-spawn":
            return conversations.spawn_list(None, None)
        if method == "GET" and p == "/api/overview":
            tasks = harness.list_tasks()
            counts = {"running": 0, "waiting": 0, "finished": 0, "stopped": 0, "failed": 0}
            for task in tasks:
                st = task["status"]
                if st == "running": counts["running"] += 1
                elif st in {"queued", "waiting"}: counts["waiting"] += 1
                elif st in {"finished", "archived"}: counts["finished"] += 1
                elif st == "stopped": counts["stopped"] += 1
                elif st == "failed": counts["failed"] += 1
            return {
                "counts": counts,
                "projects": [{k: proj.get(k) for k in ("id", "name", "default_branch")} for proj in harness.list_projects()],
                "tasks": tasks,
            }
        if method == "GET" and p == "/api/conversations":
            return conversations.listing_snapshot()
        if method == "GET" and parts == ["api", "conversations", "search"]:
            limit = int(q.get("limit", ["20"])[0])
            return conversations.search(q.get("q", [""])[0], q.get("projectId", [None])[0], limit)
        if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "conversations"] and parts[3] == "messages":
            before = int(q["before"][0]) if "before" in q and q["before"][0] else None
            after = int(q["after"][0]) if "after" in q and q["after"][0] else None
            return conversations.messages(parts[2], before, after)
        if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "conversations"] and parts[3] == "git":
            return git_view.status(harness.get_task(parts[2]))
        if method == "GET" and len(parts) == 5 and parts[:2] == ["api", "conversations"] and parts[3] == "git" and parts[4] == "diff":
            return git_view.diff(harness.get_task(parts[2]), q.get("path", [""])[0], q.get("staged", ["0"])[0] == "1")
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "conversations"]:
            return conversations.get(parts[2])
        if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "radar":
            return harness.project_radar_data(parts[2])
        if method == "GET" and p == "/api/performance":
            days = int(q.get("days", ["7"])[0])
            return performance.snapshot(days=days, agent=q.get("agent", [None])[0], model=q.get("model", [None])[0], project_id=q.get("projectId", [None])[0], force_sync=False)
        if method == "GET" and p in {"/api/health", "/api/health/ready"}:
            return {"ok": True, "ready": True, "status": "ready"}
        raise ValueError(f"Unsupported parity hub call: {method} {path}")

cfg = {
    "file_access": True,
    "shell_access": True,
    "workspaces": {
        "enabled": True,
        "db_path": os.environ["AGENT_HUB_WORKSPACES_DB"],
        "workspace_root": os.environ["AGENT_HUB_WS_ROOT"],
    },
    "code_mode": True,
}
hub = ParityHub()
files = hub_mcp_files.Files(cfg)
workspaces = hub_mcp_workspace.build_service(hub, files, cfg["workspaces"])
tools_svc = hub_mcp_tools.Tools(hub, files, workspaces=workspaces)
cm = hub_mcp_codemode.CodeMode(lambda: tools_svc, {})
identity = {"uid": "uid-owner", "email": "owner@example.com", "scopes": ["hub:read", "hub:write"]}

requests = json.loads(sys.stdin.read())
out = []
for item in requests:
    kind = item["kind"]
    name = item["name"]
    args = item.get("args") or {}
    try:
        if kind == "meta":
            res = cm.call_tool(name, args, identity)
        else:
            res = hub_mcp_tools.call_tool(tools_svc, name, args, identity)
        out.append({"ok": True, "status": 200, "result": res})
    except Exception as err:
        out.append({
            "ok": False,
            "status": int(getattr(err, "status", 400) or 400),
            "error": getattr(err, "message", None) or str(err),
        })
print(json.dumps(out))
`

func mapKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func TestGoPythonReadAndCodeModeParity(t *testing.T) {
	if _, err := os.Stat(pythonVenvBin); err != nil {
		t.Skipf("python venv unavailable at %s: %v", pythonVenvBin, err)
	}

	tmp := t.TempDir()
	projDir := filepath.Join(tmp, "repo")
	wtDir := filepath.Join(tmp, "wt-feat")
	wsRoot := filepath.Join(tmp, "agent-worktrees")
	wsDir := filepath.Join(wsRoot, "p1", "coding-1111222233334444")
	outsideDir := filepath.Join(tmp, "outside")
	stateDir := filepath.Join(tmp, ".local", "state", "agent-hub")
	for _, d := range []string{projDir, wsDir, outsideDir, stateDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}

	runGit := func(dir string, args ...string) {
		t.Helper()
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=Parity", "GIT_AUTHOR_EMAIL=fixture-ffa456005b@example.test", "GIT_COMMITTER_NAME=Parity", "GIT_COMMITTER_EMAIL=fixture-ffa456005b@example.test")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %v\n%s", args, err, out)
		}
	}
	runGit(projDir, "init")
	_ = os.WriteFile(filepath.Join(projDir, "hello.txt"), []byte("alpha\nbeta\n"), 0o644)
	_ = os.WriteFile(filepath.Join(projDir, ".env"), []byte("API_SECRET=hunter2\n"), 0o600)
	_ = os.WriteFile(filepath.Join(projDir, ".env.example"), []byte("API_SECRET=changeme\n"), 0o644)
	_ = os.WriteFile(filepath.Join(outsideDir, "secret.txt"), []byte("outside-secret\n"), 0o644)
	_ = os.Symlink(filepath.Join(outsideDir, "secret.txt"), filepath.Join(projDir, "escape.txt"))
	runGit(projDir, "add", "hello.txt", ".env.example")
	runGit(projDir, "commit", "-m", "init")
	runGit(projDir, "worktree", "add", "-b", "feat/parity", wtDir)
	_ = os.WriteFile(filepath.Join(wtDir, "hello.txt"), []byte("alpha\nbeta-changed\n"), 0o644)

	runGit(wsDir, "init")
	_ = os.WriteFile(filepath.Join(wsDir, "app.py"), []byte("print('parity')\n"), 0o644)
	runGit(wsDir, "add", "app.py")
	runGit(wsDir, "commit", "-m", "ws init")
	headBytes, _ := exec.Command("git", "-C", wsDir, "rev-parse", "HEAD").Output()
	wsHead := strings.TrimSpace(string(headBytes))

	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	metricsDB := filepath.Join(stateDir, "metrics.sqlite3")
	wsDB := filepath.Join(stateDir, "coding-workspaces.sqlite3")

	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		CREATE TABLE conversation_meta (task_id TEXT PRIMARY KEY, title TEXT, archived_at TEXT, scx_name TEXT, native_path TEXT, native_offset INTEGER NOT NULL DEFAULT 0, import_error TEXT, native_activity TEXT, project_id TEXT, session_project_path TEXT, last_activity_at TEXT, checkpoint_text TEXT, checkpoint_at TEXT, checkpoint_source_id INTEGER, checkpoint_source TEXT, attention_reason TEXT, last_summary TEXT, pending_prompt TEXT, session_name TEXT, agent_done_at TEXT, agent_done_summary TEXT, reviewed_completion_stamp TEXT, resolved_error TEXT, parent_task_id TEXT, spawn_role TEXT, spawn_kind TEXT, spawn_depth INTEGER NOT NULL DEFAULT 0, dismissed_prompt TEXT);
		INSERT INTO projects VALUES ('p1', 'Parity Repo', '` + filepath.ToSlash(projDir) + `', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,status,branch,worktree,log_path,read_only,model,permission_mode)
			VALUES
			('t1','p1','` + filepath.ToSlash(projDir) + `','codex','Implement parity token check','2026-11-23T01:00:00Z','running','feat/parity','` + filepath.ToSlash(wtDir) + `','` + filepath.ToSlash(filepath.Join(tmp, "t1.log")) + `',0,'gpt-6.1-sol','yolo'),
			('t2','p1','` + filepath.ToSlash(projDir) + `','claude','Subagent verification','2026-11-23T01:05:00Z','finished','main','` + filepath.ToSlash(projDir) + `','` + filepath.ToSlash(filepath.Join(tmp, "t2.log")) + `',1,'claude-sonnet-5','read-only');
		INSERT INTO conversation_meta(task_id,title,parent_task_id,spawn_role,spawn_depth,agent_done_summary)
			VALUES
			('t1','Parity Parent',NULL,NULL,0,NULL),
			('t2','Parity Child','t1','verifier',1,'All checks green');
		INSERT INTO events(task_id,created_at,stream,text) VALUES
			('t1','2026-11-23T01:00:01Z','input','Implement parity token check'),
			('t1','2026-11-23T01:01:00Z','output','{"type":"item.completed","item":{"type":"agent_message","text":"PARITY_NEEDLE verified in module"}}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()
	_ = os.WriteFile(filepath.Join(tmp, "t1.log"), []byte("line A\nline B\nPARITY_NEEDLE\n"), 0o644)

	mdb, _ := sql.Open("sqlite", metricsDB)
	_, _ = mdb.Exec(`
		CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
		CREATE TABLE task_metrics (task_id TEXT PRIMARY KEY, project_id TEXT, agent TEXT NOT NULL, model TEXT, title TEXT, status TEXT NOT NULL, exit_code INTEGER, read_only INTEGER NOT NULL DEFAULT 1, created_at TEXT, started_at TEXT, finished_at TEXT, last_activity_at TEXT, duration_ms INTEGER, turn_count INTEGER NOT NULL DEFAULT 0, assistant_turns INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, tool_categories_json TEXT NOT NULL DEFAULT '{}', thrash_turns INTEGER NOT NULL DEFAULT 0, question_count INTEGER NOT NULL DEFAULT 0, avg_turn_ms INTEGER, p50_turn_ms INTEGER, p95_turn_ms INTEGER, max_turn_ms INTEGER, avg_ttfa_ms INTEGER, p50_ttfa_ms INTEGER, p95_ttfa_ms INTEGER, avg_queue_wait_ms INTEGER, max_queue_wait_ms INTEGER, delivery_total INTEGER NOT NULL DEFAULT 0, delivery_failed INTEGER NOT NULL DEFAULT 0, delivery_uncertain INTEGER NOT NULL DEFAULT 0, has_error INTEGER NOT NULL DEFAULT 0, has_import_error INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, shipped INTEGER NOT NULL DEFAULT 0, error_text TEXT, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, source_max_event_id INTEGER NOT NULL DEFAULT 0, source_signature TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL);
		CREATE TABLE turn_metrics (task_id TEXT NOT NULL, turn_index INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT, project_id TEXT, started_at TEXT NOT NULL, first_activity_at TEXT, ended_at TEXT, ttfa_ms INTEGER, duration_ms INTEGER, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, thrash INTEGER NOT NULL DEFAULT 0, had_question INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0, categories_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (task_id, turn_index));
		INSERT INTO task_metrics(task_id,project_id,agent,model,title,status,created_at,duration_ms,turn_count,shipped,synced_at)
			VALUES ('t2','p1','claude','claude-sonnet-5','Parity Child','finished','2026-11-23T01:05:00Z',1200,1,1,'2026-11-23T01:06:00Z');
	`)
	mdb.Close()

	wdb, _ := sql.Open("sqlite", wsDB)
	_, err = wdb.Exec(`
		CREATE TABLE coding_workspaces (workspace_id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, owner_email TEXT NOT NULL DEFAULT '', project_id TEXT NOT NULL, project_name TEXT, repo_path TEXT NOT NULL, path TEXT NOT NULL UNIQUE, branch TEXT NOT NULL, base_ref TEXT NOT NULL, base_commit TEXT NOT NULL, remote TEXT, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_uid, request_id));
		CREATE TABLE coding_workspace_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, owner_uid TEXT NOT NULL, operation TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', exit_code INTEGER, created_at TEXT NOT NULL);
		INSERT INTO coding_workspaces VALUES
			('ws-1111222233334444','uid-owner','owner@example.com','p1','Parity Repo','` + filepath.ToSlash(projDir) + `','` + filepath.ToSlash(wsDir) + `','hub-ws/parity','main','` + wsHead + `','origin','req-1','fp-1','active','2026-11-23T00:00:00Z','2026-11-23T00:00:00Z'),
			('ws-9999000011112222','uid-other','other@example.com','p1','Parity Repo','` + filepath.ToSlash(projDir) + `','` + filepath.ToSlash(filepath.Join(wsRoot, "other")) + `','hub-ws/other','main','` + wsHead + `','origin','req-2','fp-2','active','2026-11-23T00:00:00Z','2026-11-23T00:00:00Z');
	`)
	if err != nil {
		t.Fatal(err)
	}
	wdb.Close()

	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	workerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/internal/health" {
			_, _ = w.Write([]byte(`{"ok":true,"ready":true,"status":"ready"}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer workerSrv.Close()

	roStore := store.Open(store.Config{TasksDBPath: tasksDB, MetricsDBPath: metricsDB, WorkspacesDBPath: wsDB})
	defer roStore.Close()
	execObj := tools.NewExecutor(tools.Config{
		RootDir:           rootDir,
		HomeDir:           tmp,
		WorkspaceRoot:     wsRoot,
		FileAccess:        true,
		ShellAccess:       true,
		WorkspacesEnabled: true,
		CodeModeEnabled:   true,
	}, roStore, &http.Client{Transport: workerRewriteRT{target: workerSrv.URL}}, metrics.New(), func() int64 { return 0 })
	cm := codemode.NewEngine(execObj, codemode.DefaultConfig(nil))
	defer cm.Close()

	type parityCase struct {
		Kind string         `json:"kind"`
		Name string         `json:"name"`
		Args map[string]any `json:"args"`
	}
	cases := []parityCase{
		{Kind: "meta", Name: "search", Args: map[string]any{"query": "list_projects", "include_schemas": true}},
		{Kind: "tool", Name: "get_profile", Args: map[string]any{}},
		{Kind: "tool", Name: "list_projects", Args: map[string]any{}},
		{Kind: "tool", Name: "get_hub_overview", Args: map[string]any{}},
		{Kind: "tool", Name: "get_project_overview", Args: map[string]any{"project_id": "p1"}},
		{Kind: "tool", Name: "get_project_git_status", Args: map[string]any{"project_id": "p1"}},
		{Kind: "tool", Name: "list_conversations", Args: map[string]any{}},
		{Kind: "tool", Name: "get_conversation", Args: map[string]any{"conversation_id": "t1"}},
		{Kind: "tool", Name: "get_messages", Args: map[string]any{"conversation_id": "t1"}},
		{Kind: "tool", Name: "search_conversations", Args: map[string]any{"query": "PARITY_NEEDLE"}},
		{Kind: "tool", Name: "get_agent_tree", Args: map[string]any{"root_task_id": "t1", "include_finished": true}},
		{Kind: "tool", Name: "get_agent_output", Args: map[string]any{"conversation_id": "t1"}},
		{Kind: "tool", Name: "get_agent_performance", Args: map[string]any{"days": 7}},
		{Kind: "tool", Name: "get_host_health", Args: map[string]any{}},
		{Kind: "tool", Name: "list_files", Args: map[string]any{"project_id": "p1"}},
		{Kind: "tool", Name: "read_file", Args: map[string]any{"project_id": "p1", "path": "hello.txt"}},
		{Kind: "tool", Name: "read_file", Args: map[string]any{"project_id": "p1", "path": ".env"}},
		{Kind: "tool", Name: "read_file", Args: map[string]any{"project_id": "p1", "path": "escape.txt"}},
		{Kind: "tool", Name: "list_worktrees", Args: map[string]any{"project_id": "p1"}},
		{Kind: "tool", Name: "get_worktree_diff", Args: map[string]any{"conversation_id": "t1"}},
		{Kind: "tool", Name: "list_coding_workspaces", Args: map[string]any{}},
		{Kind: "tool", Name: "get_coding_workspace", Args: map[string]any{"workspace_id": "ws-1111222233334444"}},
		{Kind: "tool", Name: "get_coding_workspace", Args: map[string]any{"workspace_id": "ws-9999000011112222"}},
		{Kind: "meta", Name: "execute_readonly", Args: map[string]any{
			"code": `rows = call_tools_parallel([{"name": "list_projects"}, {"name": "list_conversations"}])
{"projects": len(rows[0]["projects"]), "conversations": len(rows[1]["conversations"])}`,
		}},
	}

	reqJSON, _ := json.Marshal(cases)
	pyCmd := exec.Command(pythonVenvBin, "-c", parityPythonDriver)
	pyCmd.Stdin = strings.NewReader(string(reqJSON))
	pyCmd.Env = append(os.Environ(),
		"HOME="+tmp,
		"XDG_STATE_HOME="+filepath.Join(tmp, ".local", "state"),
		"AGENT_HARNESS_DB="+tasksDB,
		"AGENT_HUB_METRICS_DB="+metricsDB,
		"AGENT_HUB_WORKSPACES_DB="+wsDB,
		"AGENT_HUB_WS_ROOT="+wsRoot,
		"AGENT_HUB_PARITY_ROOT="+rootDir,
	)
	pyOut, err := pyCmd.CombinedOutput()
	if err != nil {
		t.Fatalf("python parity driver failed: %v\n%s", err, pyOut)
	}
	var pyResults []struct {
		OK     bool           `json:"ok"`
		Status int            `json:"status"`
		Result map[string]any `json:"result"`
		Error  string         `json:"error"`
	}
	if err := json.Unmarshal(pyOut, &pyResults); err != nil {
		t.Fatalf("decode python parity output failed: %v\n%s", err, pyOut)
	}
	if len(pyResults) != len(cases) {
		t.Fatalf("python result count=%d != %d", len(pyResults), len(cases))
	}

	ctx := context.Background()
	ident := tools.Identity{UID: "uid-owner", Email: "owner@example.com", Scopes: []string{"hub:read", "hub:write"}}

	for i, tc := range cases {
		var (
			goRes map[string]any
			goErr error
		)
		if tc.Kind == "meta" {
			goRes, goErr = cm.CallMetaTool(ctx, tc.Name, tc.Args, ident)
		} else {
			goRes, goErr = execObj.CallTool(ctx, tc.Name, tc.Args, ident)
		}
		py := pyResults[i]

		if !py.OK {
			if goErr == nil {
				t.Fatalf("%s(%+v): python failed (status=%d err=%q) while Go succeeded: %+v", tc.Name, tc.Args, py.Status, py.Error, goRes)
			}
			var te *tools.ToolError
			if errors.As(goErr, &te) && py.Status != te.Status {
				t.Fatalf("%s(%+v): status mismatch Go=%d Py=%d (goErr=%v pyErr=%s)", tc.Name, tc.Args, te.Status, py.Status, goErr, py.Error)
			}
			continue
		}
		if goErr != nil {
			t.Fatalf("%s(%+v): Go failed (%v) while Python succeeded: %+v", tc.Name, tc.Args, goErr, py.Result)
		}

		// Normalize Go result through JSON roundtrip for uniform comparison
		rawGo, _ := json.Marshal(goRes)
		var normGo map[string]any
		_ = json.Unmarshal(rawGo, &normGo)

		goKeys := mapKeys(normGo)
		pyKeys := mapKeys(py.Result)
		// Check every Python top-level key exists in Go (Go may add duration_ms or matching optional fields identically)
		for _, k := range pyKeys {
			if _, ok := normGo[k]; !ok {
				t.Fatalf("%s: Go response missing Python key %q\nGo keys=%v\nPy keys=%v", tc.Name, k, goKeys, pyKeys)
			}
		}

		switch tc.Name {
		case "get_profile":
			if !reflect.DeepEqual(normGo, py.Result) {
				t.Fatalf("get_profile mismatch:\nGo=%+v\nPy=%+v", normGo, py.Result)
			}
		case "list_projects":
			goP := normGo["projects"].([]any)
			pyP := py.Result["projects"].([]any)
			if len(goP) != len(pyP) || goP[0].(map[string]any)["id"] != pyP[0].(map[string]any)["id"] {
				t.Fatalf("list_projects mismatch:\nGo=%+v\nPy=%+v", normGo, py.Result)
			}
		case "read_file":
			if normGo["content"] != py.Result["content"] {
				t.Fatalf("read_file content mismatch Go=%q Py=%q", normGo["content"], py.Result["content"])
			}
		case "list_coding_workspaces":
			goW := normGo["workspaces"].([]any)
			pyW := py.Result["workspaces"].([]any)
			if len(goW) != len(pyW) || len(goW) != 1 {
				t.Fatalf("owner-scoped workspace count mismatch Go=%d Py=%d", len(goW), len(pyW))
			}
		case "search_conversations":
			goResults := normGo["results"].([]any)
			pyResults := py.Result["results"].([]any)
			if len(goResults) != len(pyResults) || len(goResults) == 0 {
				t.Fatalf("search_conversations mismatch Go=%+v Py=%+v", normGo, py.Result)
			}
		case "get_agent_tree":
			goTrees := normGo["trees"].([]any)
			pyTrees := py.Result["trees"].([]any)
			if len(goTrees) == 0 || len(goTrees) != len(pyTrees) {
				t.Fatalf("get_agent_tree mismatch Go=%+v Py=%+v", normGo, py.Result)
			}
		case "execute_readonly":
			if !reflect.DeepEqual(normGo["result"], py.Result["result"]) {
				t.Fatalf("execute_readonly result mismatch Go=%+v Py=%+v", normGo["result"], py.Result["result"])
			}
			if int(normGo["tool_call_count"].(float64)) != int(py.Result["tool_call_count"].(float64)) {
				t.Fatalf("tool_call_count mismatch Go=%v Py=%v", normGo["tool_call_count"], py.Result["tool_call_count"])
			}
		}
	}
}
