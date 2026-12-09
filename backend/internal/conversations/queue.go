package conversations

import (
	"context"
	"database/sql"
	"errors"
	"log"
	"strings"
	"time"
)

type QueuedTurn struct {
	ID         int64  `json:"id"`
	TaskID     string `json:"task_id"`
	RequestID  string `json:"request_id"`
	Prompt     string `json:"prompt"`
	Kind       string `json:"kind"`
	Status     string `json:"status"`
	CreatedAt  string `json:"created_at"`
	QueueOrder int64  `json:"queue_order"`
}

func (c *Coordinator) ListQueuedMessages(ctx context.Context, taskID string) ([]map[string]any, error) {
	var out []map[string]any
	err := c.withRead(ctx, func(db *sql.DB) error {
		rows, err := db.QueryContext(ctx, `
			SELECT id, request_id, prompt, kind, status, created_at, error, COALESCE(queue_order, id)
			FROM conversation_queue
			WHERE task_id=? AND status IN ('queued','dispatching','failed','uncertain')
			ORDER BY COALESCE(queue_order, id), id LIMIT 50`, taskID)
		if err != nil {
			return err
		}
		defer rows.Close()
		out = []map[string]any{}
		for rows.Next() {
			var id, qOrder int64
			var reqID, prompt, kind, status, createdAt string
			var errTxt sql.NullString
			if rows.Scan(&id, &reqID, &prompt, &kind, &status, &createdAt, &errTxt, &qOrder) == nil {
				var errVal any
				if errTxt.Valid {
					errVal = errTxt.String
				}
				out = append(out, map[string]any{
					"id":          id,
					"request_id":  reqID,
					"prompt":      prompt,
					"kind":        kind,
					"status":      status,
					"created_at":  createdAt,
					"error":       errVal,
					"queue_order": qOrder,
				})
			}
		}
		return rows.Err()
	})
	return out, err
}

func (c *Coordinator) QueueTurn(ctx context.Context, taskID, requestID, fingerprint, prompt, kind string) error {
	if taskID == "" || requestID == "" || fingerprint == "" || strings.TrimSpace(prompt) == "" {
		return errValidation("task_id, request_id, fingerprint, and non-empty prompt are required")
	}
	if kind == "" {
		kind = "message"
	}

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var exists int
		if qerr := conn.QueryRowContext(ctx, "SELECT 1 FROM tasks WHERE id=?", taskID).Scan(&exists); errors.Is(qerr, sql.ErrNoRows) {
			return errNotFound("Unknown conversation")
		} else if qerr != nil {
			return qerr
		}

		existing, gerr := scanRequestRow(conn.QueryRowContext(ctx, selectRequestSQL, requestID))
		if gerr == nil {
			if existing.Fingerprint != fingerprint {
				return errConflict("Request identity was reused with a different message")
			}
			if existing.Status == "delivered" {
				return nil
			}
		} else if !errors.Is(gerr, sql.ErrNoRows) {
			return gerr
		}

		now := utcNowISO()
		if _, err := conn.ExecContext(ctx, `
			INSERT INTO conversation_requests(id, fingerprint, task_id, status, delivered_at, created_at)
			VALUES (?, ?, ?, 'delivered', ?, ?)
			ON CONFLICT(id) DO UPDATE SET task_id=excluded.task_id, status='delivered', delivered_at=excluded.delivered_at, error=NULL`,
			requestID, fingerprint, taskID, now, now,
		); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, `
			INSERT INTO conversation_queue(task_id, request_id, prompt, kind, created_at, queue_order)
			VALUES (?, ?, ?, ?, ?, (SELECT COALESCE(MAX(queue_order),0)+1 FROM conversation_queue WHERE task_id=?))`,
			taskID, requestID, prompt, kind, now, taskID,
		); err != nil {
			return err
		}
		return nil
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	c.Wake()
	return nil
}

func (c *Coordinator) QueueOperation(ctx context.Context, taskID string, queueID int64, action string, confirmUncertain bool) error {
	switch action {
	case "cancel", "retry", "up", "down":
	default:
		return errValidation("Unsupported queue action")
	}
	if queueID <= 0 {
		return errValidation("A numeric queue id is required")
	}

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		var reqID, status string
		qerr := conn.QueryRowContext(ctx,
			"SELECT request_id, status FROM conversation_queue WHERE id=? AND task_id=?",
			queueID, taskID).Scan(&reqID, &status)
		if errors.Is(qerr, sql.ErrNoRows) {
			return errValidation("That queued turn no longer exists")
		}
		if qerr != nil {
			return qerr
		}

		switch action {
		case "cancel":
			if status != "queued" && status != "failed" {
				if status == "uncertain" {
					return errValidation("Delivery may already have reached the agent; it cannot be withdrawn")
				}
				return errValidation("That turn is already being sent to the agent")
			}
			if _, err := conn.ExecContext(ctx,
				"DELETE FROM conversation_queue WHERE id=? AND status IN ('queued','failed')", queueID); err != nil {
				return err
			}
			_, err := conn.ExecContext(ctx,
				"DELETE FROM conversation_requests WHERE id=? AND task_id=?", reqID, taskID)
			return err

		case "retry":
			if status == "uncertain" && !confirmUncertain {
				return errValidation("Confirm that this delivery may already have reached the agent before retrying")
			}
			if status != "failed" && status != "uncertain" {
				return errValidation("Only a failed or confirmed uncertain turn can be retried")
			}
			_, err := conn.ExecContext(ctx, `
				UPDATE conversation_queue
				SET status='queued', delivered_at=NULL, error=NULL,
				    queue_order=(SELECT COALESCE(MAX(queue_order),0)+1 FROM conversation_queue WHERE task_id=?)
				WHERE id=? AND status IN ('failed','uncertain')`,
				taskID, queueID)
			return err

		case "up", "down":
			if status != "queued" {
				return errValidation("Only a turn still waiting to be sent can be reordered")
			}
			rows, rerr := conn.QueryContext(ctx, `
				SELECT id, COALESCE(queue_order, id)
				FROM conversation_queue
				WHERE task_id=? AND status='queued'
				ORDER BY COALESCE(queue_order, id), id`, taskID)
			if rerr != nil {
				return rerr
			}
			type slot struct {
				id    int64
				order int64
			}
			var waiting []slot
			for rows.Next() {
				var s slot
				if rows.Scan(&s.id, &s.order) == nil {
					waiting = append(waiting, s)
				}
			}
			rows.Close()
			idx := -1
			for i, w := range waiting {
				if w.id == queueID {
					idx = i
					break
				}
			}
			if idx == -1 {
				return errValidation("That turn is no longer waiting to be sent")
			}
			target := idx - 1
			if action == "down" {
				target = idx + 1
			}
			if target < 0 || target >= len(waiting) {
				return errValidation("That turn is already at the end of the queue")
			}
			cur := waiting[idx]
			other := waiting[target]
			if _, err := conn.ExecContext(ctx, "UPDATE conversation_queue SET queue_order=? WHERE id=?", other.order, cur.id); err != nil {
				return err
			}
			_, err := conn.ExecContext(ctx, "UPDATE conversation_queue SET queue_order=? WHERE id=?", cur.order, other.id)
			return err
		}
		return nil
	})
	if err != nil {
		return err
	}
	c.afterMutation(ctx, taskID)
	if action == "retry" {
		c.Wake()
	}
	return nil
}

// DispatchOnce looks for the next ready queued turn, marks it dispatching atomically,
// releases SQLite locks while DeliverTurn runs, then commits delivered/failed status.
func (c *Coordinator) DispatchOnce(ctx context.Context) (bool, error) {
	if c.cfg.DeliverTurn == nil {
		return false, nil
	}

	var candidate *QueuedTurn
	var droppedTaskID string
	var droppedMsg string
	var droppedID int64

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		rows, rerr := conn.QueryContext(ctx, `
			SELECT q.id, q.task_id, q.request_id, q.prompt, q.kind, q.status, q.created_at, COALESCE(q.queue_order, q.id)
			FROM conversation_queue q
			WHERE q.status='queued'
			ORDER BY COALESCE(q.queue_order, q.id), q.id`)
		if rerr != nil {
			return rerr
		}
		var queued []QueuedTurn
		for rows.Next() {
			var qt QueuedTurn
			if rows.Scan(&qt.ID, &qt.TaskID, &qt.RequestID, &qt.Prompt, &qt.Kind, &qt.Status, &qt.CreatedAt, &qt.QueueOrder) == nil {
				queued = append(queued, qt)
			}
		}
		rows.Close()

		for _, item := range queued {
			var tStatus string
			var tArch, natID, mArch, mPendSettings, mNatAct, mPendPrompt sql.NullString
			qerr := conn.QueryRowContext(ctx, `
				SELECT t.status, t.archived_at, t.native_session_id,
				       m.archived_at, m.pending_settings, m.native_activity, m.pending_prompt
				FROM tasks t LEFT JOIN conversation_meta m ON m.task_id=t.id
				WHERE t.id=?`, item.TaskID).Scan(
				&tStatus, &tArch, &natID, &mArch, &mPendSettings, &mNatAct, &mPendPrompt,
			)
			if errors.Is(qerr, sql.ErrNoRows) {
				droppedID = item.ID
				droppedTaskID = item.TaskID
				droppedMsg = "The conversation is unavailable"
				_, _ = conn.ExecContext(ctx,
					"UPDATE conversation_queue SET status='failed', delivered_at=?, error=? WHERE id=? AND status='queued'",
					utcNowISO(), droppedMsg, item.ID)
				return nil
			}
			if qerr != nil {
				return qerr
			}

			isBusy := tStatus == "running" || tStatus == "queued" || tStatus == "waiting" ||
				strings.TrimSpace(mPendSettings.String) != "" ||
				mNatAct.String == "working" || mNatAct.String == "pending" ||
				strings.TrimSpace(mPendPrompt.String) != ""
			if isBusy {
				continue
			}

			isArchived := strings.TrimSpace(tArch.String) != "" || strings.TrimSpace(mArch.String) != ""
			if tStatus != "finished" || isArchived || strings.TrimSpace(natID.String) == "" {
				droppedID = item.ID
				droppedTaskID = item.TaskID
				droppedMsg = "The current turn ended before this message could be sent."
				if _, uerr := conn.ExecContext(ctx,
					"UPDATE conversation_queue SET status='failed', delivered_at=?, error=? WHERE id=? AND status='queued'",
					utcNowISO(), droppedMsg, item.ID); uerr != nil {
					return uerr
				}
				_ = c.appendEventTx(ctx, conn, item.TaskID, "system", "Queued turn failed: "+droppedMsg)
				return nil
			}

			res, uerr := conn.ExecContext(ctx,
				"UPDATE conversation_queue SET status='dispatching' WHERE id=? AND status='queued'",
				item.ID)
			if uerr != nil {
				return uerr
			}
			if n, _ := res.RowsAffected(); n == 0 {
				continue
			}
			cp := item
			candidate = &cp
			return nil
		}
		return nil
	})
	if err != nil {
		return false, err
	}
	if droppedID > 0 {
		c.afterMutation(ctx, droppedTaskID)
		return true, nil
	}
	if candidate == nil {
		return false, nil
	}

	c.notify(candidate.TaskID)
	deliverErr := c.cfg.DeliverTurn(ctx, *candidate)

	err = c.withWriteConn(ctx, func(conn *sql.Conn) error {
		now := utcNowISO()
		if deliverErr == nil {
			_, uerr := conn.ExecContext(ctx,
				"UPDATE conversation_queue SET status='delivered', delivered_at=?, error=NULL WHERE id=?",
				now, candidate.ID)
			return uerr
		}
		var curStatus string
		_ = conn.QueryRowContext(ctx, "SELECT status FROM tasks WHERE id=?", candidate.TaskID).Scan(&curStatus)
		if curStatus == "running" || curStatus == "queued" || curStatus == "waiting" {
			_, uerr := conn.ExecContext(ctx,
				"UPDATE conversation_queue SET status='delivered', delivered_at=? WHERE id=?",
				now, candidate.ID)
			return uerr
		}
		safe := redactSafe(deliverErr.Error())
		if _, uerr := conn.ExecContext(ctx,
			"UPDATE conversation_queue SET status='failed', delivered_at=?, error=? WHERE id=?",
			now, safe, candidate.ID); uerr != nil {
			return uerr
		}
		return c.appendEventTx(ctx, conn, candidate.TaskID, "system", "Queued turn failed: "+safe)
	})
	if err != nil {
		return true, err
	}
	c.afterMutation(ctx, candidate.TaskID)
	return true, nil
}

func (c *Coordinator) Wake() {
	select {
	case c.wakeCh <- struct{}{}:
	default:
	}
}

func (c *Coordinator) StartDispatcher(ctx context.Context) {
	c.stopMu.Lock()
	defer c.stopMu.Unlock()
	if c.doneCh != nil {
		return
	}
	dctx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	c.stopCancel = cancel
	c.doneCh = done

	go func() {
		defer close(done)
		ticker := time.NewTicker(c.cfg.DispatchInterval)
		defer ticker.Stop()
		for {
			for {
				dispatched, err := c.DispatchOnce(dctx)
				if err != nil {
					log.Printf("conversations coordinator dispatch error: %v", err)
				}
				if !dispatched || dctx.Err() != nil {
					break
				}
			}
			select {
			case <-dctx.Done():
				return
			case <-c.wakeCh:
			case <-ticker.C:
			}
		}
	}()
}

func (c *Coordinator) DispatcherAlive() bool {
	if c == nil {
		return false
	}
	c.stopMu.Lock()
	done := c.doneCh
	c.stopMu.Unlock()
	if done == nil {
		return false
	}
	select {
	case <-done:
		return false
	default:
		return true
	}
}

func (c *Coordinator) Stop() {
	c.stopMu.Lock()
	cancel := c.stopCancel
	done := c.doneCh
	c.stopMu.Unlock()

	if cancel != nil {
		cancel()
	}
	if done != nil {
		<-done
	}
	c.stopMu.Lock()
	if c.doneCh == done {
		c.stopCancel = nil
		c.doneCh = nil
	}
	c.stopMu.Unlock()
}
