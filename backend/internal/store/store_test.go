package store

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func seedTestDBs(t *testing.T, root string) (*Store, string) {
	t.Helper()
	tasksDB := filepath.Join(root, "tasks.sqlite3")
	metricsDB := filepath.Join(root, "metrics.sqlite3")
	wsDB := filepath.Join(root, "workspaces.sqlite3")

	projDir := filepath.Join(root, "proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}

	db, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (
			id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL,
			native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT,
			status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL,
			commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL,
			error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT
		);
		CREATE TABLE conversation_meta (
			task_id TEXT PRIMARY KEY, title TEXT, archived_at TEXT, scx_name TEXT, native_path TEXT,
			native_offset INTEGER NOT NULL DEFAULT 0, import_error TEXT, native_activity TEXT, project_id TEXT,
			session_project_path TEXT, last_activity_at TEXT, checkpoint_text TEXT, checkpoint_at TEXT,
			checkpoint_source_id INTEGER, checkpoint_source TEXT, attention_reason TEXT, last_summary TEXT,
			pending_prompt TEXT, session_name TEXT, agent_done_at TEXT, agent_done_summary TEXT,
			reviewed_completion_stamp TEXT, resolved_error TEXT, parent_task_id TEXT, spawn_role TEXT,
			spawn_kind TEXT, spawn_depth INTEGER NOT NULL DEFAULT 0, dismissed_prompt TEXT
		);
		CREATE TABLE conversation_queue (
			id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
			prompt TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
			created_at TEXT NOT NULL, delivered_at TEXT, error TEXT, queue_order INTEGER
		);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		CREATE TABLE file_claims (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, task_id TEXT NOT NULL, file_path TEXT NOT NULL, claim_type TEXT NOT NULL DEFAULT 'exclusive', intent TEXT, updated_at TEXT NOT NULL, expires_at TEXT NOT NULL);
		CREATE TABLE project_memories (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, category TEXT NOT NULL, key TEXT, content TEXT NOT NULL, source_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

		INSERT INTO projects VALUES ('p1', 'Proj One', '` + filepath.ToSlash(projDir) + `', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO projects VALUES ('harness-test', 'Internal Test', '` + filepath.ToSlash(projDir) + `/wt', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,status,log_path,read_only,model,permission_mode,worktree,branch)
			VALUES ('t1', 'p1', '` + filepath.ToSlash(projDir) + `', 'codex', 'Fix login bug', '2026-11-23T01:00:00Z', 'running', '/tmp/t1.log', 0, 'gpt-6.1-sol', 'yolo', '` + filepath.ToSlash(projDir) + `', 'fix-login');
		INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,status,log_path,read_only,model,permission_mode)
			VALUES ('t2', 'p1', '` + filepath.ToSlash(projDir) + `', 'claude', 'Child audit', '2026-11-23T01:05:00Z', 'running', '/tmp/t2.log', 1, 'claude-sonnet-4-6', 'read-only');
		INSERT INTO conversation_meta(task_id, title, last_activity_at, parent_task_id, spawn_role, spawn_kind)
			VALUES ('t1', 'Login Fix', '2026-11-23T01:10:00Z', NULL, NULL, NULL);
		INSERT INTO conversation_meta(task_id, title, last_activity_at, parent_task_id, spawn_role, spawn_kind)
			VALUES ('t2', 'Child Audit', '2026-11-23T01:11:00Z', 't1', 'subagent', 'task');
		INSERT INTO conversation_queue(task_id,request_id,prompt,kind,status,created_at,queue_order)
			VALUES ('t1', 'req-1', 'queued msg', 'message', 'queued', '2026-11-23T01:12:00Z', 1);
		INSERT INTO events(task_id,created_at,stream,text) VALUES ('t1','2026-11-23T01:00:01Z','input','Please fix login token validation');
		INSERT INTO events(task_id,created_at,stream,text) VALUES ('t1','2026-11-23T01:00:05Z','stdout','{"type":"item.completed","item":{"type":"agent_message","text":"Updated login validation cleanly."}}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	db.Close()

	mdb, err := sql.Open("sqlite", metricsDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = mdb.Exec(`
		CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
		CREATE TABLE task_metrics (
			task_id TEXT PRIMARY KEY, project_id TEXT, agent TEXT NOT NULL, model TEXT, title TEXT,
			status TEXT NOT NULL, exit_code INTEGER, read_only INTEGER NOT NULL DEFAULT 1,
			created_at TEXT, started_at TEXT, finished_at TEXT, last_activity_at TEXT, duration_ms INTEGER,
			turn_count INTEGER NOT NULL DEFAULT 0, assistant_turns INTEGER NOT NULL DEFAULT 0,
			tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0,
			tool_categories_json TEXT NOT NULL DEFAULT '{}', thrash_turns INTEGER NOT NULL DEFAULT 0,
			question_count INTEGER NOT NULL DEFAULT 0, avg_turn_ms INTEGER, p50_turn_ms INTEGER,
			p95_turn_ms INTEGER, max_turn_ms INTEGER, avg_ttfa_ms INTEGER, p50_ttfa_ms INTEGER,
			p95_ttfa_ms INTEGER, avg_queue_wait_ms INTEGER, max_queue_wait_ms INTEGER,
			delivery_total INTEGER NOT NULL DEFAULT 0, delivery_failed INTEGER NOT NULL DEFAULT 0,
			delivery_uncertain INTEGER NOT NULL DEFAULT 0, has_error INTEGER NOT NULL DEFAULT 0,
			has_import_error INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0,
			shipped INTEGER NOT NULL DEFAULT 0, error_text TEXT,
			input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
			cache_read_tokens INTEGER NOT NULL DEFAULT 0, source_max_event_id INTEGER NOT NULL DEFAULT 0,
			source_signature TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL
		);
		CREATE TABLE turn_metrics (
			task_id TEXT NOT NULL, turn_index INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT,
			project_id TEXT, started_at TEXT NOT NULL, first_activity_at TEXT, ended_at TEXT,
			ttfa_ms INTEGER, duration_ms INTEGER, tool_calls INTEGER NOT NULL DEFAULT 0,
			tool_errors INTEGER NOT NULL DEFAULT 0, thrash INTEGER NOT NULL DEFAULT 0,
			had_question INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0,
			categories_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (task_id, turn_index)
		);
		INSERT INTO meta VALUES ('last_sync_at', '2026-11-23T02:00:00Z');
		INSERT INTO task_metrics VALUES ('t1','p1','codex','gpt-6.1-sol','Login Fix','finished',0,0,'2026-11-23T01:00:00Z','2026-11-23T01:00:01Z','2026-11-23T01:01:00Z','2026-11-23T01:01:00Z',59000,1,1,4,0,'{}',0,0,59000,59000,59000,59000,1200,1200,1200,100,100,1,0,0,0,0,0,1,NULL,100,50,20,2,'sig','2026-11-23T02:00:00Z');
		INSERT INTO turn_metrics VALUES ('t1',1,'codex','gpt-6.1-sol','p1','2026-11-23T01:00:01Z','2026-11-23T01:00:02Z','2026-11-23T01:01:00Z',1200,58000,4,0,0,0,1,'{"shell":4}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	mdb.Close()

	wdb, err := sql.Open("sqlite", wsDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = wdb.Exec(`
		CREATE TABLE coding_workspaces (
			workspace_id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, owner_email TEXT NOT NULL DEFAULT '',
			project_id TEXT NOT NULL, project_name TEXT, repo_path TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
			branch TEXT NOT NULL, base_ref TEXT NOT NULL, base_commit TEXT NOT NULL, remote TEXT,
			request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
			created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(owner_uid, request_id)
		);
		CREATE TABLE coding_workspace_audit (
			id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT NOT NULL, owner_uid TEXT NOT NULL,
			operation TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', exit_code INTEGER, created_at TEXT NOT NULL
		);
		INSERT INTO coding_workspaces VALUES ('ws-1','uid-a','a@example.com','p1','Proj One','` + filepath.ToSlash(projDir) + `','` + filepath.ToSlash(projDir) + `','hub-ws/b1','main','abc123','origin','r1','fp1','active','2026-11-23T00:00:00Z','2026-11-23T00:00:00Z');
	`)
	if err != nil {
		t.Fatal(err)
	}
	wdb.Close()

	s := Open(Config{TasksDBPath: tasksDB, MetricsDBPath: metricsDB, WorkspacesDBPath: wsDB})
	t.Cleanup(func() { _ = s.Close() })
	return s, projDir
}

func TestStoreReadOnlyWALAndQueries(t *testing.T) {
	ctx := context.Background()
	s, _ := seedTestDBs(t, t.TempDir())

	// Must reject any writes because ?mode=ro&_pragma=query_only(ON)
	tdb, err := s.TasksDB()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tdb.ExecContext(ctx, "DELETE FROM tasks"); err == nil || !strings.Contains(strings.ToLower(err.Error()), "readonly") {
		t.Fatalf("expected readonly error on write, got: %v", err)
	}

	projs, err := s.ListProjects(ctx, false)
	if err != nil || len(projs) != 1 || projs[0].ID != "p1" {
		t.Fatalf("ListProjects mismatch: %+v err=%v", projs, err)
	}

	convs, total, err := s.ListConversations(ctx, ListConversationsOpts{Limit: 10})
	if err != nil || total != 2 || len(convs) != 2 {
		t.Fatalf("ListConversations mismatch: total=%d len=%d err=%v", total, len(convs), err)
	}

	detail, err := s.GetConversation(ctx, "t1")
	if err != nil || detail.Compact["queued_count"] != 1 {
		t.Fatalf("GetConversation mismatch: %+v err=%v", detail, err)
	}

	msgs, err := s.GetMessages(ctx, GetMessagesOpts{TaskID: "t1", Limit: 20})
	if err != nil || len(msgs.Messages) != 2 {
		t.Fatalf("GetMessages mismatch: %+v err=%v", msgs, err)
	}

	hits, err := s.SearchConversations(ctx, "validation", "p1", 10)
	if err != nil || len(hits) == 0 {
		t.Fatalf("SearchConversations mismatch: %+v err=%v", hits, err)
	}

	tree, err := s.GetAgentTree(ctx, AgentTreeOpts{Limit: 50, MaxDepth: 5})
	if err != nil || tree["roots"] != 1 || tree["nodes"] != 2 {
		t.Fatalf("GetAgentTree mismatch: %+v err=%v", tree, err)
	}

	perf, err := s.GetPerformance(ctx, PerfOpts{Limit: 5}, nil)
	if err != nil || perf["last_sync_at"] != "2026-11-23T02:00:00Z" {
		t.Fatalf("GetPerformance mismatch: %+v err=%v", perf, err)
	}

	wss, err := s.ListCodingWorkspaces(ctx, "uid-a", "", false, 10)
	if err != nil || len(wss) != 1 {
		t.Fatalf("ListCodingWorkspaces mismatch: %+v err=%v", wss, err)
	}
	if _, _, err := s.GetCodingWorkspace(ctx, "uid-other", "ws-1"); err == nil {
		t.Fatal("expected owner mismatch to fail")
	}
}
