package metrics

import (
	"context"
	"database/sql"
	"path/filepath"
	"testing"
	"time"
)

func TestRollupWorkerIncrementalAndBackgroundLifecycle(t *testing.T) {
	tmp := t.TempDir()
	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	metricsDB := filepath.Join(tmp, "metrics.sqlite3")

	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		CREATE TABLE conversation_meta (task_id TEXT PRIMARY KEY, title TEXT, last_activity_at TEXT, import_error TEXT, native_activity TEXT, pending_prompt TEXT);
		CREATE TABLE conversation_requests (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, task_id TEXT, status TEXT NOT NULL, created_at TEXT, delivered_at TEXT);
		CREATE TABLE conversation_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, request_id TEXT NOT NULL, prompt TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, delivered_at TEXT);
		INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,started_at,finished_at,status,exit_code,read_only,model,permission_mode,pr_url,log_path)
		VALUES ('t1','p1','/tmp/p1','codex','Ship it','2026-11-23T01:00:00Z','2026-11-23T01:00:01Z','2026-11-23T01:00:21Z','finished',0,0,'gpt-6.1-sol','yolo','https://github.com/o/r/pull/1','/tmp/t1.log');
		INSERT INTO conversation_meta VALUES ('t1','Shipped PR','2026-11-23T01:00:21Z',NULL,'idle',NULL);
		INSERT INTO conversation_requests VALUES ('r1','fp1','t1','delivered','2026-11-23T01:00:00Z','2026-11-23T01:00:02Z');
		INSERT INTO events(task_id,created_at,stream,text) VALUES
			('t1','2026-11-23T01:00:01Z','input','Ship it'),
			('t1','2026-11-23T01:00:04Z','native','{"role":"activity","activity":{"category":"Edit","tool":"edit_file","status":"ok"}}'),
			('t1','2026-11-23T01:00:10Z','native','{"role":"assistant","text":"PR opened"}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()

	rw, err := OpenRollup(RollupConfig{
		TasksDBPath:   tasksDB,
		MetricsDBPath: metricsDB,
		Interval:      25 * time.Millisecond,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer rw.Close()

	ctx := context.Background()
	res1, err := rw.SyncOnce(ctx)
	if err != nil || res1.Synced != 1 || res1.SourceMaxEventID != 3 {
		t.Fatalf("unexpected initial SyncOnce: %+v err=%v", res1, err)
	}

	// Second pass must be an incremental no-op
	res2, err := rw.SyncOnce(ctx)
	if err != nil || res2.Synced != 0 || res2.Removed != 0 {
		t.Fatalf("expected incremental 0-synced pass, got %+v err=%v", res2, err)
	}

	var toolCalls, shipped, asstTurns int
	var ttfa, qWait int64
	if err := rw.mdb.QueryRow("SELECT tool_calls, shipped, assistant_turns, COALESCE(p50_ttfa_ms,0), COALESCE(avg_queue_wait_ms,0) FROM task_metrics WHERE task_id='t1'").Scan(&toolCalls, &shipped, &asstTurns, &ttfa, &qWait); err != nil {
		t.Fatal(err)
	}
	if toolCalls != 1 || shipped != 1 || asstTurns != 1 || ttfa != 3000 || qWait != 2000 {
		t.Fatalf("unexpected task_metrics values: tools=%d shipped=%d asst=%d ttfa=%d qWait=%d", toolCalls, shipped, asstTurns, ttfa, qWait)
	}

	var lastSync, maxEvMeta string
	_ = rw.mdb.QueryRow("SELECT value FROM meta WHERE key='last_sync_at'").Scan(&lastSync)
	_ = rw.mdb.QueryRow("SELECT value FROM meta WHERE key='source_max_event_id'").Scan(&maxEvMeta)
	if lastSync == "" || maxEvMeta != "3" {
		t.Fatalf("unexpected meta values: last_sync_at=%q source_max_event_id=%q", lastSync, maxEvMeta)
	}

	// Start and cleanly stop background ticker
	rw.Start(ctx)
	time.Sleep(60 * time.Millisecond)
	st := rw.Status()
	if !st.Running || st.LastSyncAt == "" {
		t.Fatalf("expected running rollup worker status, got %+v", st)
	}
	rw.Stop()
	if st2 := rw.Status(); st2.Running {
		t.Fatalf("expected stopped status after Stop(), got %+v", st2)
	}
}
