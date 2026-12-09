// Package conversations provides the single-writer SQLite WAL coordinator for
// conversation state, request idempotency, queued turn dispatch, and SSE notify hooks.
package conversations

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"

	"agent-hub/internal/redact"
	"agent-hub/internal/store"
)

var (
	ErrNotFound    = errors.New("conversation not found")
	ErrValidation  = errors.New("invalid conversation request")
	ErrConflict    = errors.New("request identity conflict")
	ErrUnavailable = errors.New("conversation service unavailable")
)

type StatusError struct {
	Code int
	Err  error
}

func (e *StatusError) Error() string { return e.Err.Error() }
func (e *StatusError) Unwrap() error { return e.Err }

func HTTPStatus(err error) int {
	if err == nil {
		return 200
	}
	var se *StatusError
	if errors.As(err, &se) {
		return se.Code
	}
	switch {
	case errors.Is(err, ErrNotFound):
		return 404
	case errors.Is(err, ErrConflict):
		return 409
	case errors.Is(err, ErrUnavailable):
		return 503
	default:
		return 400
	}
}

func errValidation(msg string) error {
	return &StatusError{Code: 400, Err: fmt.Errorf("%w: %s", ErrValidation, msg)}
}

func errNotFound(msg string) error {
	return &StatusError{Code: 404, Err: fmt.Errorf("%w: %s", ErrNotFound, msg)}
}

func errConflict(msg string) error {
	return &StatusError{Code: 409, Err: fmt.Errorf("%w: %s", ErrConflict, msg)}
}

type Config struct {
	TasksDBPath      string
	DispatchInterval time.Duration
	OnNotify         func(taskID string)
	PauseTerminal    func(ctx context.Context, taskID string) error
	DeliverTurn      func(ctx context.Context, turn QueuedTurn) error
	InvalidateCache  func(ctx context.Context)
}

type Coordinator struct {
	cfg Config

	mu sync.Mutex
	db *sql.DB

	wakeCh     chan struct{}
	stopMu     sync.Mutex
	stopCancel context.CancelFunc
	doneCh     chan struct{}
}

func expandHome(p string) string {
	p = strings.TrimSpace(p)
	if p == "" {
		return ""
	}
	if p == "~" || strings.HasPrefix(p, "~/") {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return p
		}
		if p == "~" {
			return home
		}
		return filepath.Join(home, p[2:])
	}
	return p
}

func walDSN(absPath string) string {
	return fmt.Sprintf(
		"file:%s?_pragma=journal_mode(WAL)&_pragma=busy_timeout(30000)&_pragma=synchronous(NORMAL)&_pragma=cache_size(-32000)&_pragma=temp_store(MEMORY)",
		absPath,
	)
}

func utcNowISO() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05Z")
}

// Open initializes the single-writer SQLite WAL conversation coordinator and ensures schema readiness.
func Open(cfg Config) (*Coordinator, error) {
	if strings.TrimSpace(cfg.TasksDBPath) == "" {
		cfg.TasksDBPath = store.DefaultTasksDBPath()
	}
	abs, err := filepath.Abs(expandHome(cfg.TasksDBPath))
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(abs), 0o700); err != nil {
		return nil, err
	}
	if cfg.DispatchInterval <= 0 {
		cfg.DispatchInterval = 2 * time.Second
	}

	db, err := sql.Open("sqlite", walDSN(abs))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if err := db.Ping(); err != nil {
		_ = db.Close()
		return nil, err
	}
	_ = os.Chmod(abs, 0o600)

	c := &Coordinator{
		cfg:    cfg,
		db:     db,
		wakeCh: make(chan struct{}, 1),
	}
	if err := c.EnsureSchema(context.Background()); err != nil {
		_ = db.Close()
		return nil, err
	}
	return c, nil
}

func (c *Coordinator) Close() error {
	c.Stop()
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.db != nil {
		err := c.db.Close()
		c.db = nil
		return err
	}
	return nil
}

func (c *Coordinator) withRead(ctx context.Context, fn func(db *sql.DB) error) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.db == nil {
		return &StatusError{Code: 503, Err: ErrUnavailable}
	}
	return fn(c.db)
}

func (c *Coordinator) withWriteConn(ctx context.Context, fn func(conn *sql.Conn) error) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.db == nil {
		return &StatusError{Code: 503, Err: ErrUnavailable}
	}
	conn, err := c.db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()

	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	committed := false
	defer func() {
		if !committed {
			_, _ = conn.ExecContext(context.Background(), "ROLLBACK")
		}
	}()

	if err := fn(conn); err != nil {
		return err
	}
	if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
		return err
	}
	committed = true
	return nil
}

func (c *Coordinator) appendEventTx(ctx context.Context, conn *sql.Conn, taskID, stream, text string) error {
	var hasEvents int
	if err := conn.QueryRowContext(ctx,
		"SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").Scan(&hasEvents); err != nil {
		return nil
	}
	_, err := conn.ExecContext(ctx,
		"INSERT INTO events(task_id, created_at, stream, text) VALUES (?, ?, ?, ?)",
		taskID, utcNowISO(), stream, redact.Text(text),
	)
	return err
}

func (c *Coordinator) notify(taskID string) {
	if c.cfg.OnNotify != nil {
		c.cfg.OnNotify(taskID)
	}
}

func (c *Coordinator) afterMutation(ctx context.Context, taskID string) {
	if c.cfg.InvalidateCache != nil {
		c.cfg.InvalidateCache(ctx)
	}
	c.notify(taskID)
}

func redactSafe(msg string) string {
	s := strings.TrimSpace(redact.Text(msg))
	if len(s) > 1000 {
		s = s[:1000]
	}
	return s
}

// EnsureSchema ensures conversation tables/indexes exist and recovers interrupted dispatching queue rows.
func (c *Coordinator) EnsureSchema(ctx context.Context) error {
	return c.withWriteConn(ctx, func(conn *sql.Conn) error {
		ddl := `
			CREATE TABLE IF NOT EXISTS conversation_meta (
				task_id TEXT PRIMARY KEY,
				title TEXT,
				archived_at TEXT,
				scx_name TEXT,
				native_path TEXT,
				native_offset INTEGER NOT NULL DEFAULT 0,
				import_error TEXT,
				native_activity TEXT,
				last_activity_at TEXT,
				project_id TEXT,
				session_project_path TEXT,
				checkpoint_text TEXT,
				checkpoint_at TEXT,
				checkpoint_source_id INTEGER,
				checkpoint_source TEXT,
				caveman_defaulted INTEGER NOT NULL DEFAULT 0,
				caveman_unavailable INTEGER NOT NULL DEFAULT 0,
				pending_prompt TEXT,
				dismissed_prompt TEXT
			);
			CREATE TABLE IF NOT EXISTS conversation_requests (
				id TEXT PRIMARY KEY,
				fingerprint TEXT NOT NULL,
				task_id TEXT,
				status TEXT NOT NULL DEFAULT 'pending',
				prompt TEXT,
				kind TEXT,
				native_offset INTEGER,
				created_at TEXT,
				delivered_at TEXT,
				error TEXT,
				session_name TEXT
			);
			CREATE TABLE IF NOT EXISTS conversation_queue (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				task_id TEXT NOT NULL,
				request_id TEXT NOT NULL UNIQUE,
				prompt TEXT NOT NULL,
				kind TEXT NOT NULL,
				status TEXT NOT NULL DEFAULT 'queued',
				created_at TEXT NOT NULL,
				queue_order INTEGER,
				delivered_at TEXT,
				error TEXT
			);
			CREATE INDEX IF NOT EXISTS conversation_queue_status_id ON conversation_queue(status, id);`
		if _, err := conn.ExecContext(ctx, ddl); err != nil {
			return err
		}

		ensureCols := func(table string, cols [][2]string) error {
			rows, err := conn.QueryContext(ctx, "PRAGMA table_info("+table+")")
			if err != nil {
				return err
			}
			existing := make(map[string]bool)
			for rows.Next() {
				var cid int
				var name, ctype string
				var notnull int
				var dflt sql.NullString
				var pk int
				if rows.Scan(&cid, &name, &ctype, &notnull, &dflt, &pk) == nil {
					existing[name] = true
				}
			}
			rows.Close()
			for _, col := range cols {
				if !existing[col[0]] {
					if _, err := conn.ExecContext(ctx, "ALTER TABLE "+table+" ADD COLUMN "+col[0]+" "+col[1]); err != nil {
						return err
					}
				}
			}
			return nil
		}

		if err := ensureCols("conversation_meta", [][2]string{
			{"native_activity", "TEXT"},
			{"last_activity_at", "TEXT"},
			{"project_id", "TEXT"},
			{"session_project_path", "TEXT"},
			{"checkpoint_text", "TEXT"},
			{"checkpoint_at", "TEXT"},
			{"checkpoint_source_id", "INTEGER"},
			{"checkpoint_source", "TEXT"},
			{"pending_prompt", "TEXT"},
			{"attention_reason", "TEXT"},
			{"last_summary", "TEXT"},
			{"session_name", "TEXT"},
			{"agent_done_at", "TEXT"},
			{"agent_done_summary", "TEXT"},
			{"last_turn_settings", "TEXT"},
			{"reviewed_completion_stamp", "TEXT"},
			{"pending_settings", "TEXT"},
			{"settings_error", "TEXT"},
			{"resolved_error", "TEXT"},
			{"dismissed_prompt", "TEXT"},
			{"parent_task_id", "TEXT"},
			{"spawn_role", "TEXT"},
			{"spawn_kind", "TEXT"},
			{"spawn_depth", "INTEGER NOT NULL DEFAULT 0"},
		}); err != nil {
			return err
		}
		if err := ensureCols("conversation_requests", [][2]string{
			{"status", "TEXT NOT NULL DEFAULT 'pending'"},
			{"prompt", "TEXT"},
			{"kind", "TEXT"},
			{"native_offset", "INTEGER"},
			{"created_at", "TEXT"},
			{"delivered_at", "TEXT"},
			{"error", "TEXT"},
			{"session_name", "TEXT"},
		}); err != nil {
			return err
		}
		if err := ensureCols("conversation_queue", [][2]string{
			{"queue_order", "INTEGER"},
		}); err != nil {
			return err
		}

		if _, err := conn.ExecContext(ctx, `
			CREATE INDEX IF NOT EXISTS conversation_meta_parent ON conversation_meta(parent_task_id);
			UPDATE conversation_queue SET queue_order=id WHERE queue_order IS NULL;
			CREATE INDEX IF NOT EXISTS conversation_queue_task_order ON conversation_queue(task_id, queue_order);
		`); err != nil {
			return err
		}

		now := utcNowISO()
		const interruptErr = "Delivery was interrupted by a service restart; resend if the agent never received it."
		if _, err := conn.ExecContext(ctx,
			"UPDATE conversation_queue SET status='uncertain', delivered_at=?, error=? WHERE status='dispatching'",
			now, interruptErr,
		); err != nil {
			return err
		}
		_, err := conn.ExecContext(ctx,
			"UPDATE conversation_queue SET status='uncertain' WHERE status='failed' AND error=?",
			interruptErr,
		)
		return err
	})
}
