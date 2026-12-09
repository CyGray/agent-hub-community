package conversations

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"agent-hub/internal/redact"
	"agent-hub/internal/store"
)

func (c *Coordinator) Archive(ctx context.Context, taskID string) error {
	var isTerminal bool
	err := c.withRead(ctx, func(db *sql.DB) error {
		var scxName, sessName sql.NullString
		qerr := db.QueryRowContext(ctx, `
			SELECT m.scx_name, m.session_name
			FROM tasks t LEFT JOIN conversation_meta m ON m.task_id=t.id
			WHERE t.id=?`, taskID).Scan(&scxName, &sessName)
		if errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		}
		if qerr != nil {
			return qerr
		}
		isTerminal = strings.TrimSpace(scxName.String) != "" || strings.TrimSpace(sessName.String) != ""
		return nil
	})
	if err != nil {
		return err
	}

	// Pause live terminal session completely outside SQLite locks.
	if isTerminal && c.cfg.PauseTerminal != nil {
		if perr := c.cfg.PauseTerminal(ctx, taskID); perr != nil {
			return perr
		}
	}

	now := utcNowISO()
	err = c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var exists int
		if qerr := conn.QueryRowContext(ctx, "SELECT 1 FROM tasks WHERE id=?", taskID).Scan(&exists); errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		} else if qerr != nil {
			return qerr
		}
		if _, err := conn.ExecContext(ctx, "INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)", taskID); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "UPDATE conversation_meta SET archived_at=?, last_activity_at=? WHERE task_id=?", now, now, taskID); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "UPDATE tasks SET archived_at=? WHERE id=?", now, taskID); err != nil {
			return err
		}
		_, err := conn.ExecContext(ctx,
			"UPDATE conversation_queue SET status='failed', delivered_at=?, error='Conversation archived' WHERE task_id=? AND status IN ('queued','dispatching')",
			now, taskID)
		return err
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	return nil
}

func (c *Coordinator) Restore(ctx context.Context, taskID string) error {
	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var exists int
		if qerr := conn.QueryRowContext(ctx, "SELECT 1 FROM tasks WHERE id=?", taskID).Scan(&exists); errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		} else if qerr != nil {
			return qerr
		}
		if _, err := conn.ExecContext(ctx, "INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)", taskID); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "UPDATE conversation_meta SET archived_at=NULL WHERE task_id=?", taskID); err != nil {
			return err
		}
		_, err := conn.ExecContext(ctx,
			"UPDATE tasks SET archived_at=NULL, status=CASE WHEN status='archived' THEN 'finished' ELSE status END WHERE id=?",
			taskID)
		return err
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	return nil
}

func (c *Coordinator) Rename(ctx context.Context, taskID, rawTitle string) error {
	if strings.TrimSpace(rawTitle) == "" || utf8.RuneCountInString(rawTitle) > 120 {
		return errValidation("Thread name must contain 1–120 characters")
	}
	cleaned := redact.Text(store.CleanTitle(rawTitle))
	if cleaned == "" {
		cleaned = "New conversation"
	}

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var exists int
		if qerr := conn.QueryRowContext(ctx, "SELECT 1 FROM tasks WHERE id=?", taskID).Scan(&exists); errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		} else if qerr != nil {
			return qerr
		}
		if _, err := conn.ExecContext(ctx, "INSERT OR IGNORE INTO conversation_meta(task_id) VALUES (?)", taskID); err != nil {
			return err
		}
		_, err := conn.ExecContext(ctx, "UPDATE conversation_meta SET title=? WHERE task_id=?", cleaned, taskID)
		return err
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	return nil
}

func (c *Coordinator) MarkReviewed(ctx context.Context, taskID string, reviewed bool, completionStamp string) error {
	if completionStamp == "" || len(completionStamp) > 300 {
		return errValidation("A completionStamp is required")
	}

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var status string
		var doneAt, pendPrompt, natAct sql.NullString
		qerr := conn.QueryRowContext(ctx, `
			SELECT t.status, m.agent_done_at, m.pending_prompt, m.native_activity
			FROM tasks t LEFT JOIN conversation_meta m ON m.task_id=t.id
			WHERE t.id=?`, taskID).Scan(&status, &doneAt, &pendPrompt, &natAct)
		if errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		}
		if qerr != nil {
			return qerr
		}
		if !doneAt.Valid || doneAt.String == "" ||
			status == "running" || status == "queued" || status == "waiting" ||
			(pendPrompt.Valid && pendPrompt.String != "") ||
			natAct.String == "pending" {
			return errValidation("The completion changed; refresh before reviewing it")
		}

		// Find latest visible assistant answer event id
		var latestAnswerID int64
		rows, rerr := conn.QueryContext(ctx,
			"SELECT id, stream, text FROM events WHERE task_id=? ORDER BY id DESC LIMIT 200", taskID)
		if rerr != nil {
			return rerr
		}
		for rows.Next() {
			var evID int64
			var stream, rawText string
			if rows.Scan(&evID, &stream, &rawText) == nil {
				pres := store.PresentEvent(stream, rawText, false)
				if pres != nil && pres["role"] == "assistant" {
					if txt, ok := pres["text"].(string); ok && strings.TrimSpace(txt) != "" {
						latestAnswerID = evID
						break
					}
				}
			}
		}
		rows.Close()

		currentStamp := fmt.Sprintf("%s:%d", doneAt.String, latestAnswerID)
		if completionStamp != currentStamp {
			return errValidation("The completion changed; refresh before reviewing it")
		}

		var targetStamp any
		if reviewed {
			targetStamp = completionStamp
		}
		_, err := conn.ExecContext(ctx,
			"UPDATE conversation_meta SET reviewed_completion_stamp=? WHERE task_id=? AND agent_done_at=?",
			targetStamp, taskID, doneAt.String)
		return err
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	return nil
}
