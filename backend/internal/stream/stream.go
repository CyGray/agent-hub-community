// Package stream serves the Hub's public SSE endpoints using snapshots from the
// private Python domain worker.
package stream

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const maxSnapshotBytes = 64 << 20

type taskWake struct {
	ch   chan struct{}
	refs int
}

type Handler struct {
	client *http.Client

	mu        sync.Mutex
	wakeAll   chan struct{}
	wakeEvent chan struct{}
	wakeTasks map[string]*taskWake
	live      atomic.Int64

	conversationActivePoll       time.Duration
	conversationTerminalIdlePoll time.Duration
	conversationIdlePoll         time.Duration
	conversationHeartbeat        time.Duration
	eventPoll                    time.Duration
	eventHeartbeat               time.Duration
	requestTimeout               time.Duration
	retryBackoffs                []time.Duration
}

// New creates an SSE handler. The client should use the private worker's Unix
// socket transport; each request is made with the incoming stream's context.
func New(client *http.Client) *Handler {
	if client == nil {
		client = http.DefaultClient
	}
	return &Handler{
		client:                       client,
		wakeAll:                      make(chan struct{}),
		wakeEvent:                    make(chan struct{}),
		wakeTasks:                    make(map[string]*taskWake),
		conversationActivePoll:       250 * time.Millisecond,
		conversationTerminalIdlePoll: 1500 * time.Millisecond,
		conversationIdlePoll:         5 * time.Second,
		conversationHeartbeat:        10 * time.Second,
		eventPoll:                    100 * time.Millisecond,
		eventHeartbeat:               10 * time.Second,
		requestTimeout:               30 * time.Second,
		retryBackoffs:                []time.Duration{500 * time.Millisecond, time.Second, 2 * time.Second},
	}
}

// Notify wakes active streams after a mutation. An empty taskID wakes all
// streams; a specific taskID wakes streams for that task plus global /api/events
// streams. The next snapshot remains the source of truth, so notifications may
// safely coalesce.
func (h *Handler) Notify(taskID string) {
	h.mu.Lock()
	close(h.wakeEvent)
	h.wakeEvent = make(chan struct{})
	if taskID == "" {
		close(h.wakeAll)
		h.wakeAll = make(chan struct{})
	} else if tw, ok := h.wakeTasks[taskID]; ok {
		close(tw.ch)
		tw.ch = make(chan struct{})
	}
	h.mu.Unlock()
}

// Live reports open conversation streams, matching the legacy health counter.
func (h *Handler) Live() int64 { return h.live.Load() }

func (h *Handler) acquireTask(taskID string) {
	if taskID == "" {
		return
	}
	h.mu.Lock()
	tw, ok := h.wakeTasks[taskID]
	if !ok {
		tw = &taskWake{ch: make(chan struct{})}
		h.wakeTasks[taskID] = tw
	}
	tw.refs++
	h.mu.Unlock()
}

func (h *Handler) releaseTask(taskID string) {
	if taskID == "" {
		return
	}
	h.mu.Lock()
	if tw, ok := h.wakeTasks[taskID]; ok {
		tw.refs--
		if tw.refs <= 0 {
			delete(h.wakeTasks, taskID)
		}
	}
	h.mu.Unlock()
}

func (h *Handler) wakeChannels(taskID string) (<-chan struct{}, <-chan struct{}) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if taskID == "" {
		return h.wakeEvent, nil
	}
	var taskCh <-chan struct{}
	if tw, ok := h.wakeTasks[taskID]; ok {
		taskCh = tw.ch
	}
	return h.wakeAll, taskCh
}

// Matches reports whether r targets one of the public SSE endpoints owned by
// this handler.
func Matches(r *http.Request) bool {
	if r == nil || r.Method != http.MethodGet {
		return false
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	return r.URL.Path == "/api/events" ||
		(len(parts) == 4 && parts[0] == "api" && parts[1] == "conversations" && parts[2] != "" && parts[3] == "events") ||
		(len(parts) == 4 && parts[0] == "api" && parts[1] == "tasks" && parts[2] != "" && parts[3] == "events")
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !Matches(r) {
		http.NotFound(w, r)
		return
	}

	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	switch {
	case r.URL.Path == "/api/events":
		h.serveEvents(w, r, "", eventCursor(r))
	case parts[1] == "conversations":
		id, err := url.PathUnescape(parts[2])
		if err != nil || id == "" {
			http.NotFound(w, r)
			return
		}
		after, devAfter := conversationCursors(r)
		h.serveConversation(w, r, id, after, devAfter)
	case parts[1] == "tasks":
		id, err := url.PathUnescape(parts[2])
		if err != nil || id == "" {
			http.NotFound(w, r)
			return
		}
		h.serveEvents(w, r, id, eventCursor(r))
	}
}

func parseCursor(value string) (int64, bool) {
	if value == "" {
		return 0, false
	}
	v, err := strconv.ParseInt(value, 10, 64)
	if err != nil {
		return 0, false
	}
	if v < 0 {
		return 0, true
	}
	return v, true
}

func queryCursor(r *http.Request, key string) (int64, bool) {
	values, ok := r.URL.Query()[key]
	if !ok || len(values) == 0 || values[0] == "" {
		return 0, false
	}
	return parseCursor(values[0])
}

func conversationCursors(r *http.Request) (int64, int64) {
	lastMessage, lastDev, _ := strings.Cut(r.Header.Get("Last-Event-ID"), ":")
	after, ok := queryCursor(r, "after")
	if !ok {
		after, _ = parseCursor(lastMessage)
	}
	devAfter, ok := queryCursor(r, "devAfter")
	if !ok {
		devAfter, _ = parseCursor(lastDev)
	}
	return after, devAfter
}

func eventCursor(r *http.Request) int64 {
	after, ok := queryCursor(r, "after")
	if !ok {
		after, _ = parseCursor(r.Header.Get("Last-Event-ID"))
	}
	return after
}

func (h *Handler) snapshot(ctx context.Context, path string, out any) (*http.Response, error) {
	ctx, cancel := context.WithTimeout(ctx, h.requestTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost"+path, nil)
	if err != nil {
		return nil, err
	}
	resp, err := h.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxSnapshotBytes+1))
	if err != nil {
		return resp, err
	}
	if len(body) > maxSnapshotBytes {
		return resp, fmt.Errorf("snapshot too large")
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		resp.Body = io.NopCloser(strings.NewReader(string(body)))
		return resp, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	if err := decoder.Decode(out); err != nil {
		return resp, err
	}
	return resp, nil
}

func snapshotPath(id string, after, devAfter int64) string {
	return "/internal/conversations/" + url.PathEscape(id) + "/stream-page?after=" + strconv.FormatInt(after, 10) + "&devAfter=" + strconv.FormatInt(devAfter, 10)
}

func eventPagePath(taskID string, after int64) string {
	path := "/internal/events-page?after=" + strconv.FormatInt(after, 10)
	if taskID != "" {
		path += "&taskId=" + url.QueryEscape(taskID)
	}
	return path
}

func serveSSEHeaders(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache, no-transform")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)
}

func flush(w http.ResponseWriter) bool {
	return http.NewResponseController(w).Flush() == nil
}

func prepareWrite(w http.ResponseWriter) error {
	err := http.NewResponseController(w).SetWriteDeadline(time.Now().Add(15 * time.Second))
	if errors.Is(err, http.ErrNotSupported) {
		return nil
	}
	return err
}

func sendEvent(w http.ResponseWriter, name string, value any, id string) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	if err := prepareWrite(w); err != nil {
		return err
	}
	if id != "" {
		if _, err := fmt.Fprintf(w, "id: %s\n", id); err != nil {
			return err
		}
	}
	if _, err := fmt.Fprintf(w, "event: %s\ndata: %s\n\n", name, data); err != nil {
		return err
	}
	if !flush(w) {
		return fmt.Errorf("stream flushing is unavailable")
	}
	return nil
}

func writeInitialError(w http.ResponseWriter, resp *http.Response, err error) {
	if resp != nil && resp.StatusCode >= 300 {
		for _, name := range []string{"Content-Type", "Cache-Control", "Retry-After"} {
			if value := resp.Header.Get(name); value != "" {
				w.Header().Set(name, value)
			}
		}
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, resp.Body)
		return
	}
	http.Error(w, `{"error":"Stream snapshot unavailable"}`, http.StatusBadGateway)
}

func isFatalStreamStatus(resp *http.Response) bool {
	return resp != nil && resp.StatusCode >= 300 && resp.StatusCode < 500
}

func sleepBackoff(ctx context.Context, duration time.Duration) bool {
	timer := time.NewTimer(duration)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	}
}

func (h *Handler) serveConversation(w http.ResponseWriter, r *http.Request, taskID string, after, devAfter int64) {
	h.live.Add(1)
	defer h.live.Add(-1)
	h.acquireTask(taskID)
	defer h.releaseTask(taskID)
	wakeAll, wakeTask := h.wakeChannels(taskID)
	var page conversationPage
	resp, err := h.snapshot(r.Context(), snapshotPath(taskID, after, devAfter), &page)
	if err != nil || (resp != nil && resp.StatusCode >= 300) {
		writeInitialError(w, resp, err)
		return
	}
	serveSSEHeaders(w)
	if err := writeConversationEvent(w, page); err != nil {
		return
	}
	after, devAfter = page.Cursor, page.DevCursor
	previous := page.signature()
	heartbeat := time.Now()
	consecutiveErrors := 0
	for {
		if consecutiveErrors == 0 {
			if page.HasMore {
				// Drain backlog immediately while still honoring client cancellation.
			} else {
				delay := page.pollDelay(h.conversationActivePoll, h.conversationTerminalIdlePoll, h.conversationIdlePoll)
				if !wait(r.Context(), delay, wakeAll, wakeTask) {
					return
				}
			}
		}
		wakeAll, wakeTask = h.wakeChannels(taskID)
		var next conversationPage
		resp, err := h.snapshot(r.Context(), snapshotPath(taskID, after, devAfter), &next)
		if r.Context().Err() != nil {
			return
		}
		if err != nil || (resp != nil && resp.StatusCode >= 300) {
			if isFatalStreamStatus(resp) || consecutiveErrors >= len(h.retryBackoffs) {
				_ = sendEvent(w, "stream-error", map[string]string{"error": "Conversation stream temporarily unavailable"}, "")
				return
			}
			backoff := h.retryBackoffs[consecutiveErrors]
			consecutiveErrors++
			if !sleepBackoff(r.Context(), backoff) {
				return
			}
			continue
		}
		consecutiveErrors = 0
		changed := next.Cursor != after || next.signature() != previous || len(next.DevLogs) != 0 || next.devSignature() != page.devSignature()
		if changed || time.Since(heartbeat) >= h.conversationHeartbeat {
			after, devAfter = next.Cursor, next.DevCursor
			if err := writeConversationEvent(w, next); err != nil {
				return
			}
			previous = next.signature()
			heartbeat = time.Now()
		}
		page = next
	}
}

func writeConversationEvent(w http.ResponseWriter, page conversationPage) error {
	return sendEvent(w, "update", map[string]any{
		"conversation": page.Conversation,
		"messages":     page.Messages,
		"cursor":       page.Cursor,
		"dev_logs":     page.DevLogs,
		"dev_cursor":   page.DevCursor,
	}, fmt.Sprintf("%d:%d", page.Cursor, page.DevCursor))
}

func wait(ctx context.Context, duration time.Duration, wakeAll, wakeTask <-chan struct{}) bool {
	timer := time.NewTimer(duration)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return false
	case <-timer.C:
		return true
	case <-wakeAll:
		return true
	case <-wakeTask:
		return true
	}
}

type conversationPage struct {
	Conversation map[string]any `json:"conversation"`
	Messages     []any          `json:"messages"`
	Cursor       int64          `json:"cursor"`
	DevLogs      []any          `json:"dev_logs"`
	DevCursor    int64          `json:"dev_cursor"`
	HasMore      bool           `json:"has_more"`
}

func (p conversationPage) active() bool {
	status, _ := p.Conversation["status"].(string)
	if status == "running" || status == "queued" || status == "waiting" {
		return true
	}
	activity, _ := p.Conversation["activity_status"].(string)
	return activity == "working" || activity == "pending"
}

func (p conversationPage) pollDelay(activePoll, terminalIdlePoll, idlePoll time.Duration) time.Duration {
	if p.active() {
		return activePoll
	}
	if p.Conversation["terminal_live"] == true {
		return terminalIdlePoll
	}
	return idlePoll
}

func (p conversationPage) signature() string {
	conversation := make(map[string]any, 26)
	for _, key := range []string{
		"status", "activity_status", "terminal_live", "terminal_verified", "title", "archived_at", "error", "error_signature", "error_resolved", "project_id", "queued_count", "queue_error", "model", "reasoning_effort", "service_tier", "can_send", "checkpoint_at", "checkpoint_source", "summary", "attention_reason", "agent_done_at", "last_turn_settings", "pending_settings", "settings_error", "completion_stamp", "review_required", "reviewed_completion_stamp",
	} {
		conversation[key] = p.Conversation[key]
	}
	conversation["queued_messages"] = queueSignature(p.Conversation["queued_messages"])
	conversation["pending_prompt"] = promptSignature(p.Conversation["pending_prompt"])
	conversation["subagents"] = p.Conversation["subagents"]
	conversation["swarm"] = p.Conversation["swarm"]
	value, _ := json.Marshal(conversation)
	return string(value)
}

func (p conversationPage) devSignature() string {
	dev, _ := p.Conversation["dev"].(map[string]any)
	if dev == nil {
		return "{}"
	}
	signature := make(map[string]any, 5)
	for _, key := range []string{"status", "running", "preview_url", "error", "cursor"} {
		signature[key] = dev[key]
	}
	value, _ := json.Marshal(signature)
	return string(value)
}

func queueSignature(value any) []map[string]any {
	items, _ := value.([]any)
	out := make([]map[string]any, 0, len(items))
	for _, item := range items {
		row, _ := item.(map[string]any)
		out = append(out, map[string]any{"request_id": row["request_id"], "queue_status": row["queue_status"]})
	}
	return out
}

func promptSignature(value any) map[string]any {
	prompt, _ := value.(map[string]any)
	return map[string]any{"id": prompt["id"], "kind": prompt["kind"], "hosted": prompt["hosted"] == true, "reason": prompt["reason"]}
}

type eventPage struct {
	Events []struct {
		Event map[string]any `json:"event"`
		Task  map[string]any `json:"task"`
		Name  string         `json:"name"`
	} `json:"events"`
	Cursor int64 `json:"cursor"`
}

func (h *Handler) serveEvents(w http.ResponseWriter, r *http.Request, taskID string, cursor int64) {
	h.acquireTask(taskID)
	defer h.releaseTask(taskID)
	wakeAll, wakeTask := h.wakeChannels(taskID)
	var page eventPage
	resp, err := h.snapshot(r.Context(), eventPagePath(taskID, cursor), &page)
	if err != nil || (resp != nil && resp.StatusCode >= 300) {
		writeInitialError(w, resp, err)
		return
	}
	serveSSEHeaders(w)
	if err := prepareWrite(w); err != nil {
		return
	}
	if _, err := io.WriteString(w, ": connected\n\n"); err != nil || !flush(w) {
		return
	}
	heartbeat := time.Now()
	if wrote, err := writeEventPage(w, page, &cursor); err != nil {
		return
	} else if wrote {
		heartbeat = time.Now()
	}
	consecutiveErrors := 0
	for {
		if consecutiveErrors == 0 {
			if !wait(r.Context(), h.eventPoll, wakeAll, wakeTask) {
				return
			}
		}
		wakeAll, wakeTask = h.wakeChannels(taskID)
		var next eventPage
		resp, err := h.snapshot(r.Context(), eventPagePath(taskID, cursor), &next)
		if r.Context().Err() != nil {
			return
		}
		if err != nil || (resp != nil && resp.StatusCode >= 300) {
			if isFatalStreamStatus(resp) || consecutiveErrors >= len(h.retryBackoffs) {
				_ = sendEvent(w, "stream-error", map[string]string{"error": "Event stream temporarily unavailable"}, "")
				return
			}
			backoff := h.retryBackoffs[consecutiveErrors]
			consecutiveErrors++
			if !sleepBackoff(r.Context(), backoff) {
				return
			}
			continue
		}
		consecutiveErrors = 0
		wrote, err := writeEventPage(w, next, &cursor)
		if err != nil {
			return
		}
		if wrote {
			heartbeat = time.Now()
		}
		if time.Since(heartbeat) >= h.eventHeartbeat {
			if err := prepareWrite(w); err != nil {
				return
			}
			if _, err := io.WriteString(w, ": heartbeat\n\n"); err != nil || !flush(w) {
				return
			}
			heartbeat = time.Now()
		}
	}
}

func writeEventPage(w http.ResponseWriter, page eventPage, cursor *int64) (bool, error) {
	for _, item := range page.Events {
		id, ok := item.Event["id"].(json.Number)
		if !ok {
			return false, fmt.Errorf("event page has invalid id")
		}
		parsed, err := id.Int64()
		if err != nil || parsed < 0 {
			return false, fmt.Errorf("event page has invalid id")
		}
		if err := prepareWrite(w); err != nil {
			return false, err
		}
		if _, err := fmt.Fprintf(w, "id: %s\nevent: %s\n", id.String(), item.Name); err != nil {
			return false, err
		}
		data, err := json.Marshal(map[string]any{"event": item.Event, "task": item.Task})
		if err != nil {
			return false, err
		}
		if _, err := fmt.Fprintf(w, "data: %s\n\n", data); err != nil || !flush(w) {
			if err != nil {
				return false, err
			}
			return false, fmt.Errorf("stream flushing failed")
		}
		*cursor = parsed
	}
	return len(page.Events) != 0, nil
}
