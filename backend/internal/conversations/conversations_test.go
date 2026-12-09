package conversations

import (
	"context"
	"database/sql"
	"errors"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func setupTestCoordinatorDB(t *testing.T) string {
	t.Helper()
	dbPath := filepath.Join(t.TempDir(), "tasks.sqlite3")
	db, err := sql.Open("sqlite", walDSN(dbPath))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	_, err = db.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		INSERT INTO projects VALUES ('p1', 'Proj', '/tmp/proj', 'main', '2026-11-23T00:00:00Z');
		INSERT INTO tasks(id,project_id,project_path,agent,native_session_id,prompt,created_at,status,log_path,read_only,permission_mode)
		VALUES
			('t-fin', 'p1', '/tmp/proj', 'codex', 'nat-1', 'Finish task', '2026-11-23T01:00:00Z', 'finished', '/tmp/t1.log', 0, 'yolo'),
			('t-term', 'p1', '/tmp/proj', 'codex', 'nat-2', 'Term task', '2026-11-23T01:01:00Z', 'finished', '/tmp/t2.log', 0, 'yolo');
		INSERT INTO events(task_id,created_at,stream,text) VALUES ('t-fin','2026-11-23T01:00:05Z','native','{"role":"assistant","text":"All done."}');
	`)
	if err != nil {
		t.Fatal(err)
	}
	return dbPath
}

func TestEnsureSchemaRestartRecoveryAndRequests(t *testing.T) {
	ctx := context.Background()
	dbPath := setupTestCoordinatorDB(t)

	// Pre-populate legacy schema with an interrupted 'dispatching' queue item
	c0, err := Open(Config{TasksDBPath: dbPath})
	if err != nil {
		t.Fatal(err)
	}
	_, err = c0.db.Exec(`INSERT INTO conversation_queue(task_id,request_id,prompt,kind,status,created_at) VALUES ('t-fin','req-interrupted','hi','message','dispatching','2026-11-23T01:00:10Z')`)
	if err != nil {
		t.Fatal(err)
	}
	_ = c0.Close()

	// Reopening runs EnsureSchema and transitions interrupted dispatching -> uncertain
	c, err := Open(Config{TasksDBPath: dbPath})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	var qStatus string
	if err := c.db.QueryRow("SELECT status FROM conversation_queue WHERE request_id='req-interrupted'").Scan(&qStatus); err != nil {
		t.Fatal(err)
	}
	if qStatus != "uncertain" {
		t.Fatalf("expected dispatching queue item recovered to uncertain, got %q", qStatus)
	}

	// Request idempotency & fingerprint conflict check
	rec, delivered, err := c.BeginRequest(ctx, RequestParams{RequestID: "r1", Fingerprint: "fp-a", TaskID: "t-fin", Prompt: "hello", Kind: "follow-up"})
	if err != nil || delivered || rec.Status != "pending" {
		t.Fatalf("BeginRequest unexpected: rec=%+v delivered=%v err=%v", rec, delivered, err)
	}
	if err := c.MarkRequestDelivered(ctx, "r1", "t-fin"); err != nil {
		t.Fatal(err)
	}
	rec2, delivered2, err := c.BeginRequest(ctx, RequestParams{RequestID: "r1", Fingerprint: "fp-a", TaskID: "t-fin", Prompt: "hello", Kind: "follow-up"})
	if err != nil || !delivered2 || rec2.Status != "delivered" {
		t.Fatalf("expected idempotent replay, got rec=%+v delivered=%v err=%v", rec2, delivered2, err)
	}
	if _, _, err := c.BeginRequest(ctx, RequestParams{RequestID: "r1", Fingerprint: "fp-DIFFERENT"}); !errors.Is(err, ErrConflict) {
		t.Fatalf("expected ErrConflict on mismatched fingerprint, got %v", err)
	}
}

func TestArchiveRestoreRenameReviewAndTerminalHookOutsideLock(t *testing.T) {
	ctx := context.Background()
	dbPath := setupTestCoordinatorDB(t)

	var (
		mu       sync.Mutex
		notified []string
		paused   []string
	)
	var c *Coordinator
	c, err := Open(Config{
		TasksDBPath: dbPath,
		OnNotify: func(tid string) {
			mu.Lock()
			notified = append(notified, tid)
			mu.Unlock()
		},
		PauseTerminal: func(ctx context.Context, tid string) error {
			// Verify PauseTerminal can acquire c cleanly without deadlocking (runs outside c.mu!)
			if _, err := c.GetRequest(ctx, "nonexistent"); !errors.Is(err, ErrNotFound) {
				t.Fatalf("unexpected GetRequest err during PauseTerminal: %v", err)
			}
			mu.Lock()
			paused = append(paused, tid)
			mu.Unlock()
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	// Seed terminal metadata + agent_done_at for t-fin
	_, err = c.db.Exec(`
		INSERT INTO conversation_meta(task_id, scx_name, last_activity_at) VALUES ('t-term', 'scx-1', '2026-11-23T01:02:00Z');
		INSERT INTO conversation_meta(task_id, agent_done_at, agent_done_summary) VALUES ('t-fin', '2026-11-23T01:00:06Z', 'Done');
	`)
	if err != nil {
		t.Fatal(err)
	}

	// Rename validation & success
	if err := c.Rename(ctx, "t-fin", "   "); err == nil {
		t.Fatal("expected empty rename rejected")
	}
	if err := c.Rename(ctx, "t-fin", "Clean Phase 3 Name"); err != nil {
		t.Fatalf("Rename failed: %v", err)
	}

	// Review validation & stamp check (answer event id is 1)
	if err := c.MarkReviewed(ctx, "t-fin", true, "wrong-stamp"); err == nil {
		t.Fatal("expected mismatched stamp rejected")
	}
	if err := c.MarkReviewed(ctx, "t-fin", true, "2026-11-23T01:00:06Z:1"); err != nil {
		t.Fatalf("MarkReviewed failed: %v", err)
	}

	// Terminal Archive invokes PauseTerminal outside lock and sets archived_at on both tables
	if err := c.Archive(ctx, "t-term"); err != nil {
		t.Fatalf("Archive failed: %v", err)
	}
	mu.Lock()
	if len(paused) != 1 || paused[0] != "t-term" {
		t.Fatalf("expected PauseTerminal for t-term, got %v", paused)
	}
	mu.Unlock()

	var mArch, tArch sql.NullString
	_ = c.db.QueryRow("SELECT m.archived_at, t.archived_at FROM tasks t JOIN conversation_meta m ON m.task_id=t.id WHERE t.id='t-term'").Scan(&mArch, &tArch)
	if !mArch.Valid || !tArch.Valid || mArch.String == "" {
		t.Fatalf("expected archived_at set on both meta (%v) and tasks (%v)", mArch, tArch)
	}

	if err := c.Restore(ctx, "t-term"); err != nil {
		t.Fatalf("Restore failed: %v", err)
	}
	_ = c.db.QueryRow("SELECT m.archived_at, t.archived_at FROM tasks t JOIN conversation_meta m ON m.task_id=t.id WHERE t.id='t-term'").Scan(&mArch, &tArch)
	if mArch.Valid || tArch.Valid {
		t.Fatalf("expected archived_at cleared after Restore, got %v / %v", mArch, tArch)
	}

	mu.Lock()
	if len(notified) < 4 {
		t.Fatalf("expected notifications after each mutation, got %v", notified)
	}
	mu.Unlock()
}

func TestQueueTurnOperationsAndBackgroundDispatcher(t *testing.T) {
	ctx := context.Background()
	dbPath := setupTestCoordinatorDB(t)

	var deliveredPrompts []string
	var mu sync.Mutex
	var failNext atomic.Bool
	failNext.Store(true)

	deliveredSig := make(chan string, 4)
	c, err := Open(Config{
		TasksDBPath:      dbPath,
		DispatchInterval: 20 * time.Millisecond,
		DeliverTurn: func(ctx context.Context, turn QueuedTurn) error {
			mu.Lock()
			deliveredPrompts = append(deliveredPrompts, turn.Prompt)
			mu.Unlock()
			if failNext.Swap(false) {
				return errors.New("Authorization: Bearer supersecrettoken failed")
			}
			deliveredSig <- turn.Prompt
			return nil
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	// Set t-fin temporarily running so turns stay queued for reorder/cancel tests
	_, _ = c.db.Exec("UPDATE tasks SET status='running' WHERE id='t-fin'")
	if err := c.QueueTurn(ctx, "t-fin", "rq-1", "fp-1", "First msg", "message"); err != nil {
		t.Fatal(err)
	}
	if err := c.QueueTurn(ctx, "t-fin", "rq-2", "fp-2", "Second msg", "message"); err != nil {
		t.Fatal(err)
	}
	if err := c.QueueTurn(ctx, "t-fin", "rq-3", "fp-3", "Third msg", "message"); err != nil {
		t.Fatal(err)
	}

	// Reorder rq-2 up -> swaps queue_order with rq-1
	if err := c.QueueOperation(ctx, "t-fin", 2, "up", false); err != nil {
		t.Fatalf("QueueOperation up failed: %v", err)
	}
	// Cancel rq-3
	if err := c.QueueOperation(ctx, "t-fin", 3, "cancel", false); err != nil {
		t.Fatalf("QueueOperation cancel failed: %v", err)
	}

	// Make task finished & start background dispatcher
	_, _ = c.db.Exec("UPDATE tasks SET status='finished' WHERE id='t-fin'")
	c.StartDispatcher(ctx)

	select {
	case got := <-deliveredSig:
		if got != "First msg" {
			t.Fatalf("expected First msg second after rq-2 failed first, got %q", got)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for dispatcher")
	}

	// Verify rq-2 (which swapped up to first) failed and wrote redacted system event, then retry it cleanly
	var q2Status, q2Err string
	if err := c.db.QueryRow("SELECT status, COALESCE(error,'') FROM conversation_queue WHERE id=2").Scan(&q2Status, &q2Err); err != nil {
		t.Fatal(err)
	}
	if q2Status != "failed" || q2Err == "" {
		t.Fatalf("expected id=2 failed with error, got %q / %q", q2Status, q2Err)
	}
	if err := c.QueueOperation(ctx, "t-fin", 2, "retry", false); err != nil {
		t.Fatalf("retry failed: %v", err)
	}

	select {
	case got := <-deliveredSig:
		if got != "Second msg" {
			t.Fatalf("expected Second msg on retry, got %q", got)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for retried turn")
	}

	// Confirm secret was redacted in system event
	var evText string
	_ = c.db.QueryRow("SELECT text FROM events WHERE task_id='t-fin' AND stream='system' ORDER BY id DESC LIMIT 1").Scan(&evText)
	if evText == "" || evText == "Queued turn failed: Authorization: Bearer supersecrettoken failed" {
		t.Fatalf("expected redacted failure event, got %q", evText)
	}
}
