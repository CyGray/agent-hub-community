package conversations

import (
	"context"
	"database/sql"
	"errors"
)

type RequestParams struct {
	RequestID    string
	Fingerprint  string
	TaskID       string
	Prompt       string
	Kind         string
	NativeOffset *int64
	SessionName  string
}

type RequestRecord struct {
	ID           string  `json:"id"`
	Fingerprint  string  `json:"fingerprint"`
	TaskID       *string `json:"task_id"`
	Status       string  `json:"status"`
	Prompt       *string `json:"prompt"`
	Kind         *string `json:"kind"`
	NativeOffset *int64  `json:"native_offset"`
	CreatedAt    *string `json:"created_at"`
	DeliveredAt  *string `json:"delivered_at"`
	Error        *string `json:"error"`
	SessionName  *string `json:"session_name"`
}

func scanRequestRow(scanner interface{ Scan(...any) error }) (*RequestRecord, error) {
	var rec RequestRecord
	var tid, prompt, kind, createdAt, deliveredAt, errTxt, sessName sql.NullString
	var offset sql.NullInt64
	if err := scanner.Scan(
		&rec.ID, &rec.Fingerprint, &tid, &rec.Status, &prompt, &kind, &offset,
		&createdAt, &deliveredAt, &errTxt, &sessName,
	); err != nil {
		return nil, err
	}
	if tid.Valid {
		v := tid.String
		rec.TaskID = &v
	}
	if prompt.Valid {
		v := prompt.String
		rec.Prompt = &v
	}
	if kind.Valid {
		v := kind.String
		rec.Kind = &v
	}
	if offset.Valid {
		v := offset.Int64
		rec.NativeOffset = &v
	}
	if createdAt.Valid {
		v := createdAt.String
		rec.CreatedAt = &v
	}
	if deliveredAt.Valid {
		v := deliveredAt.String
		rec.DeliveredAt = &v
	}
	if errTxt.Valid {
		v := errTxt.String
		rec.Error = &v
	}
	if sessName.Valid {
		v := sessName.String
		rec.SessionName = &v
	}
	return &rec, nil
}

const selectRequestSQL = `
	SELECT id, fingerprint, task_id, status, prompt, kind, native_offset,
	       created_at, delivered_at, error, session_name
	FROM conversation_requests WHERE id=?`

func (c *Coordinator) GetRequest(ctx context.Context, requestID string) (*RequestRecord, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.db == nil {
		return nil, ErrUnavailable
	}
	rec, err := scanRequestRow(c.db.QueryRowContext(ctx, selectRequestSQL, requestID))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, errNotFound("Request not found")
	}
	return rec, err
}

// BeginRequest performs idempotency registration or returns the existing record.
// Second return value is true when the request was already delivered with matching fingerprint.
func (c *Coordinator) BeginRequest(ctx context.Context, p RequestParams) (*RequestRecord, bool, error) {
	if p.RequestID == "" || p.Fingerprint == "" {
		return nil, false, errValidation("requestId and fingerprint are required")
	}
	var out *RequestRecord
	var alreadyDelivered bool

	err := c.withWriteConn(ctx, func(conn *sql.Conn) error {
		existing, gerr := scanRequestRow(conn.QueryRowContext(ctx, selectRequestSQL, p.RequestID))
		if gerr == nil {
			if existing.Fingerprint != p.Fingerprint {
				return errConflict("Request identity was reused with a different message")
			}
			out = existing
			alreadyDelivered = existing.Status == "delivered"
			return nil
		}
		if !errors.Is(gerr, sql.ErrNoRows) {
			return gerr
		}

		var tidArg, promptArg, kindArg, sessArg any
		if p.TaskID != "" {
			tidArg = p.TaskID
		}
		if p.Prompt != "" {
			promptArg = p.Prompt
		}
		if p.Kind != "" {
			kindArg = p.Kind
		}
		if p.SessionName != "" {
			sessArg = p.SessionName
		}
		if _, err := conn.ExecContext(ctx, `
			INSERT OR IGNORE INTO conversation_requests
				(id, fingerprint, task_id, status, prompt, kind, native_offset, created_at, session_name)
			VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)`,
			p.RequestID, p.Fingerprint, tidArg, promptArg, kindArg, p.NativeOffset, utcNowISO(), sessArg,
		); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, `
			UPDATE conversation_requests
			SET task_id=COALESCE(task_id, ?), prompt=COALESCE(prompt, ?),
			    kind=COALESCE(kind, ?), native_offset=COALESCE(native_offset, ?),
			    session_name=COALESCE(session_name, ?)
			WHERE id=?`,
			tidArg, promptArg, kindArg, p.NativeOffset, sessArg, p.RequestID,
		); err != nil {
			return err
		}
		rec, rerr := scanRequestRow(conn.QueryRowContext(ctx, selectRequestSQL, p.RequestID))
		if rerr != nil {
			return rerr
		}
		out = rec
		return nil
	})
	return out, alreadyDelivered, err
}

func (c *Coordinator) MarkRequestDelivered(ctx context.Context, requestID, taskID string) error {
	return c.withWriteConn(ctx, func(conn *sql.Conn) error {
		_, err := conn.ExecContext(ctx, `
			UPDATE conversation_requests
			SET task_id=?, status='delivered', delivered_at=?, error=NULL
			WHERE id=?`,
			taskID, utcNowISO(), requestID,
		)
		return err
	})
}

func (c *Coordinator) MarkRequestUncertain(ctx context.Context, requestID, message string, retryable bool) error {
	status := "uncertain"
	if retryable {
		status = "failed"
	}
	safe := redactSafe(message)
	return c.withWriteConn(ctx, func(conn *sql.Conn) error {
		_, err := conn.ExecContext(ctx, `
			UPDATE conversation_requests SET status=?, error=? WHERE id=?`,
			status, safe, requestID,
		)
		return err
	})
}
