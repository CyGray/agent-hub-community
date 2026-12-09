package stream

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func testHandler(worker http.Handler) *Handler {
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		w := httptest.NewRecorder()
		worker.ServeHTTP(w, r)
		if err := r.Context().Err(); err != nil {
			return nil, err
		}
		return w.Result(), nil
	})}
	h := New(client)
	h.conversationActivePoll = 5 * time.Millisecond
	h.conversationTerminalIdlePoll = 5 * time.Millisecond
	h.conversationIdlePoll = 5 * time.Millisecond
	h.eventPoll = 5 * time.Millisecond
	h.conversationHeartbeat = time.Hour
	h.eventHeartbeat = time.Hour
	h.requestTimeout = time.Second
	h.retryBackoffs = []time.Duration{5 * time.Millisecond, 5 * time.Millisecond, 5 * time.Millisecond}
	return h
}

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func jsonResponse(w http.ResponseWriter, value any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(value)
}

func readSSEFrame(r *bufio.Reader) (string, error) {
	var lines []string
	for {
		line, err := r.ReadString('\n')
		if err != nil {
			return "", err
		}
		line = strings.TrimSuffix(strings.TrimSuffix(line, "\n"), "\r")
		if line == "" {
			return strings.Join(lines, "\n"), nil
		}
		lines = append(lines, line)
	}
}

type pipeResponseWriter struct {
	header http.Header
	writer *io.PipeWriter
	status int
}

func newPipeResponse() (*pipeResponseWriter, *bufio.Reader, *io.PipeReader) {
	reader, writer := io.Pipe()
	return &pipeResponseWriter{header: make(http.Header), writer: writer}, bufio.NewReader(reader), reader
}

func (w *pipeResponseWriter) Header() http.Header { return w.header }
func (w *pipeResponseWriter) WriteHeader(status int) {
	if w.status == 0 {
		w.status = status
	}
}
func (w *pipeResponseWriter) Write(data []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.writer.Write(data)
}
func (w *pipeResponseWriter) Flush() {}

func TestMatchesRoutes(t *testing.T) {
	for _, target := range []string{
		"GET /api/events",
		"GET /api/tasks/t-1/events",
		"GET /api/conversations/c-1/events?after=3",
	} {
		method, path, _ := strings.Cut(target, " ")
		r := httptest.NewRequest(method, path, nil)
		if !Matches(r) {
			t.Errorf("Matches(%q) = false", target)
		}
	}
	for _, target := range []string{"POST /api/events", "GET /api/events/", "GET /api/tasks/events", "GET /api/conversations/c/events/other"} {
		method, path, _ := strings.Cut(target, " ")
		if Matches(httptest.NewRequest(method, path, nil)) {
			t.Errorf("Matches(%q) = true", target)
		}
	}
}

func TestConversationCursorQueryWinsAndUpdateWireFormat(t *testing.T) {
	var calls atomic.Int32
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/conversations/task/stream-page" {
			t.Errorf("worker path = %q", r.URL.Path)
		}
		if r.URL.Query().Get("after") != "7" || r.URL.Query().Get("devAfter") != "4" {
			t.Errorf("worker query = %s", r.URL.RawQuery)
		}
		if calls.Add(1) == 1 {
			w.WriteHeader(200)
			_, _ = io.WriteString(w, `{"conversation":{"status":"running","terminal_live":true},"messages":[{"id":7,"text":"first"}],"cursor":7,"dev_logs":[],"dev_cursor":4,"has_more":false}`)
			return
		}
		w.WriteHeader(200)
		_, _ = io.WriteString(w, `{"conversation":{"status":"running","terminal_live":true},"messages":[{"id":8,"text":"second"}],"cursor":8,"dev_logs":[],"dev_cursor":4,"has_more":false}`)
	})
	h := testHandler(worker)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events?after=7&devAfter=4", nil).WithContext(ctx)
	req.Header.Set("Last-Event-ID", "1:1")
	w, reader, pipeReader := newPipeResponse()
	defer pipeReader.Close()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, req); close(done); _ = w.writer.Close() }()
	first, err := readSSEFrame(reader)
	if err != nil {
		t.Fatalf("first frame: status=%d headers=%v err=%v", w.status, w.header, err)
	}
	if !strings.Contains(first, "id: 7:4") || !strings.Contains(first, "event: update") || !strings.Contains(first, `"text":"first"`) {
		t.Fatalf("first SSE frame = %q", first)
	}
	second, err := readSSEFrame(reader)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(second, "id: 8:4") || !strings.Contains(second, `"text":"second"`) {
		t.Fatalf("second SSE frame = %q", second)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
}

func TestGlobalEventsWireAndCursorReplay(t *testing.T) {
	var calls atomic.Int32
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/internal/events-page" || r.URL.Query().Get("after") != "9" {
			t.Errorf("worker request = %s?%s", r.URL.Path, r.URL.RawQuery)
		}
		if calls.Add(1) == 1 {
			jsonResponse(w, map[string]any{"events": []any{}, "cursor": 9})
			return
		}
		jsonResponse(w, map[string]any{"events": []any{map[string]any{
			"event": map[string]any{"id": 10, "text": "done"},
			"task":  map[string]any{"id": "task"}, "name": "completion",
		}}, "cursor": 10})
	})
	h := testHandler(worker)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req := httptest.NewRequest(http.MethodGet, "/api/events?after=9", nil).WithContext(ctx)
	req.Header.Set("Last-Event-ID", "3")
	w, reader, pipeReader := newPipeResponse()
	defer pipeReader.Close()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, req); close(done); _ = w.writer.Close() }()
	connected, err := readSSEFrame(reader)
	if err != nil || connected != ": connected" {
		t.Fatalf("connected frame = %q, err=%v", connected, err)
	}
	frame, err := readSSEFrame(reader)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(frame, "id: 10") || !strings.Contains(frame, "event: completion") || !strings.Contains(frame, `"text":"done"`) {
		t.Fatalf("event frame = %q", frame)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
}

func TestInitialSnapshotErrorPreservesStatusAndBody(t *testing.T) {
	worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.Header().Set("Retry-After", "3")
		w.WriteHeader(http.StatusNotFound)
		_, _ = io.WriteString(w, `{"error":"conversation missing"}`)
	})
	h := testHandler(worker)
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/missing/events", nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusNotFound || w.Body.String() != `{"error":"conversation missing"}` || w.Header().Get("Retry-After") != "3" {
		t.Fatalf("response: status=%d headers=%v body=%q", w.Code, w.Header(), w.Body.String())
	}
}

func TestCancellationInterruptsWaitAndWorkerRequest(t *testing.T) {
	started := make(chan struct{}, 1)
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case started <- struct{}{}:
		default:
		}
		<-r.Context().Done()
	})
	h := testHandler(worker)
	rctx, cancel := context.WithCancel(context.Background())
	r := httptest.NewRequest(http.MethodGet, "/api/events", nil).WithContext(rctx)
	w := httptest.NewRecorder()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, r); close(done) }()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("worker request did not start")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("handler did not stop after cancellation")
	}
}

func TestNotifyWakesIdleConversationImmediately(t *testing.T) {
	var calls atomic.Int32
	worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		effort := "low"
		if calls.Add(1) > 1 {
			effort = "high"
		}
		jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "finished", "last_turn_settings": map[string]any{"reasoning_effort": effort}}, "messages": []any{}, "cursor": 0, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
	})
	h := testHandler(worker)
	h.conversationIdlePoll = time.Hour
	ctx, cancel := context.WithCancel(context.Background())
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil).WithContext(ctx)
	w, reader, pipeReader := newPipeResponse()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
	first, err := readSSEFrame(reader)
	if err != nil || !strings.Contains(first, `"reasoning_effort":"low"`) {
		t.Fatalf("first frame = %q, err=%v", first, err)
	}
	deadline := time.Now().Add(time.Second)
	for calls.Load() < 1 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	started := time.Now()
	h.Notify("task")
	second, err := readSSEFrame(reader)
	if err != nil || !strings.Contains(second, `"reasoning_effort":"high"`) || time.Since(started) > time.Second {
		t.Fatalf("notified frame = %q, err=%v", second, err)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
}

func TestHasMoreDrainsAndReplaysDevCursor(t *testing.T) {
	var calls atomic.Int32
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if n == 1 {
			if r.URL.Query().Get("after") != "0" || r.URL.Query().Get("devAfter") != "0" {
				t.Errorf("first query = %s", r.URL.RawQuery)
			}
			_, _ = io.WriteString(w, `{"conversation":{"status":"running"},"messages":[{"id":1}],"cursor":1,"dev_logs":[],"dev_cursor":0,"has_more":true}`)
			return
		}
		if r.URL.Query().Get("after") != "1" || r.URL.Query().Get("devAfter") != "0" {
			t.Errorf("second query = %s", r.URL.RawQuery)
		}
		_, _ = io.WriteString(w, `{"conversation":{"status":"running"},"messages":[{"id":2}],"cursor":2,"dev_logs":[{"id":6,"text":"preview"}],"dev_cursor":6,"has_more":false}`)
	})
	h := testHandler(worker)
	ctx, cancel := context.WithCancel(context.Background())
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil).WithContext(ctx)
	w, reader, pipeReader := newPipeResponse()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
	_, err := readSSEFrame(reader)
	if err != nil {
		t.Fatal(err)
	}
	next, err := readSSEFrame(reader)
	if err != nil || !strings.Contains(next, "id: 2:6") || !strings.Contains(next, `"text":"preview"`) {
		t.Fatalf("drained frame = %q, err=%v", next, err)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
}

func TestConversationHeartbeatAndLiveCount(t *testing.T) {
	worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "finished"}, "messages": []any{}, "cursor": 0, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
	})
	h := testHandler(worker)
	h.conversationIdlePoll = 5 * time.Millisecond
	h.conversationHeartbeat = 20 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil).WithContext(ctx)
	w, reader, pipeReader := newPipeResponse()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
	deadline := time.Now().Add(time.Second)
	for h.Live() != 1 && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if h.Live() != 1 {
		t.Fatalf("live count = %d", h.Live())
	}
	if _, err := readSSEFrame(reader); err != nil {
		t.Fatal(err)
	}
	heartbeat, err := readSSEFrame(reader)
	if err != nil || !strings.Contains(heartbeat, "event: update") {
		t.Fatalf("heartbeat update = %q, err=%v", heartbeat, err)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
	if h.Live() != 0 {
		t.Fatalf("live count after disconnect = %d", h.Live())
	}
}

func TestGlobalHeartbeat(t *testing.T) {
	worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		jsonResponse(w, map[string]any{"events": []any{}, "cursor": 0})
	})
	h := testHandler(worker)
	h.eventHeartbeat = 20 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	r := httptest.NewRequest(http.MethodGet, "/api/events", nil).WithContext(ctx)
	w, reader, pipeReader := newPipeResponse()
	done := make(chan struct{})
	go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
	if _, err := readSSEFrame(reader); err != nil {
		t.Fatal(err)
	}
	heartbeat, err := readSSEFrame(reader)
	if err != nil || heartbeat != ": heartbeat" {
		t.Fatalf("heartbeat = %q, err=%v", heartbeat, err)
	}
	cancel()
	_ = pipeReader.Close()
	<-done
}

func TestMoreThanLegacyStreamCapCanConnect(t *testing.T) {
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		jsonResponse(w, map[string]any{"events": []any{}, "cursor": 0})
	})
	h := testHandler(worker)
	h.eventPoll = time.Hour
	const clients = 70
	type streamClient struct {
		reader *bufio.Reader
		pipe   *io.PipeReader
		writer *pipeResponseWriter
		cancel context.CancelFunc
		done   chan struct{}
	}
	streams := make([]streamClient, clients)
	errs := make(chan error, clients)
	var group sync.WaitGroup
	for i := 0; i < clients; i++ {
		group.Add(1)
		go func(i int) {
			defer group.Done()
			ctx, cancel := context.WithCancel(context.Background())
			r := httptest.NewRequest(http.MethodGet, "/api/events?after="+strconv.Itoa(i), nil).WithContext(ctx)
			w, reader, pipeReader := newPipeResponse()
			done := make(chan struct{})
			streams[i] = streamClient{reader: reader, pipe: pipeReader, writer: w, cancel: cancel, done: done}
			go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		}(i)
	}
	group.Wait()
	for i, stream := range streams {
		frame, err := readSSEFrame(stream.reader)
		if err != nil || frame != ": connected" {
			errs <- fmt.Errorf("client %d: frame=%q err=%v", i, frame, err)
		}
		stream.cancel()
		_ = stream.pipe.Close()
	}
	for _, stream := range streams {
		<-stream.done
	}
	close(errs)
	for err := range errs {
		t.Error(err)
	}
}

func TestParseCursorFallback(t *testing.T) {
	r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events?after=bad&devAfter=-8", nil)
	r.Header.Set("Last-Event-ID", "12:14")
	after, devAfter := conversationCursors(r)
	if after != 12 || devAfter != 0 {
		t.Fatalf("cursors = %d:%d", after, devAfter)
	}
	if got := eventCursor(httptest.NewRequest(http.MethodGet, "/api/events?after=0", nil)); got != 0 {
		t.Fatalf("event cursor = %d", got)
	}
}

func TestConversationSignatureIncludesReviewAndLastTurnSettings(t *testing.T) {
	base := conversationPage{Conversation: map[string]any{"review_required": true}}
	for _, key := range []string{"last_turn_settings", "completion_stamp", "review_required", "reviewed_completion_stamp"} {
		updated := map[string]any{"review_required": true}
		updated[key] = "changed"
		if key == "review_required" {
			updated[key] = false
		}
		page := conversationPage{Conversation: updated}
		if page.signature() == base.signature() {
			t.Errorf("conversation signature ignored %q", key)
		}
	}
}

func TestNotifyScopedPerTaskAndGlobalEvents(t *testing.T) {
	var callsA, callsB, callsGlobal atomic.Int32
	worker := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/internal/conversations/task-a/stream-page":
			n := callsA.Add(1)
			jsonResponse(w, map[string]any{
				"conversation": map[string]any{"status": "finished", "summary": fmt.Sprintf("a-%d", n)},
				"messages":     []any{}, "cursor": int64(n), "dev_logs": []any{}, "dev_cursor": 0, "has_more": false,
			})
		case "/internal/conversations/task-b/stream-page":
			n := callsB.Add(1)
			jsonResponse(w, map[string]any{
				"conversation": map[string]any{"status": "finished", "summary": fmt.Sprintf("b-%d", n)},
				"messages":     []any{}, "cursor": int64(n), "dev_logs": []any{}, "dev_cursor": 0, "has_more": false,
			})
		case "/internal/events-page":
			n := callsGlobal.Add(1)
			if n == 1 {
				jsonResponse(w, map[string]any{"events": []any{}, "cursor": 0})
				return
			}
			jsonResponse(w, map[string]any{"events": []any{map[string]any{
				"event": map[string]any{"id": n, "text": "ev"},
				"task":  map[string]any{"id": "task-a"}, "name": "update",
			}}, "cursor": n})
		default:
			http.NotFound(w, r)
		}
	})
	h := testHandler(worker)
	h.conversationIdlePoll = time.Hour
	h.eventPoll = time.Hour

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	openConv := func(id string) (*bufio.Reader, *io.PipeReader, chan struct{}) {
		r := httptest.NewRequest(http.MethodGet, "/api/conversations/"+id+"/events", nil).WithContext(ctx)
		w, reader, pipeReader := newPipeResponse()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatalf("initial %s frame: %v", id, err)
		}
		return reader, pipeReader, done
	}

	readerA, pipeA, doneA := openConv("task-a")
	defer pipeA.Close()
	readerB, pipeB, doneB := openConv("task-b")
	defer pipeB.Close()

	reqG := httptest.NewRequest(http.MethodGet, "/api/events", nil).WithContext(ctx)
	wG, readerG, pipeG := newPipeResponse()
	defer pipeG.Close()
	doneG := make(chan struct{})
	go func() { h.ServeHTTP(wG, reqG); close(doneG); _ = wG.writer.Close() }()
	if _, err := readSSEFrame(readerG); err != nil {
		t.Fatalf("initial global frame: %v", err)
	}

	// Notify("task-a") must wake task-a and global /api/events, NOT task-b.
	h.Notify("task-a")
	frameA, err := readSSEFrame(readerA)
	if err != nil || !strings.Contains(frameA, `"summary":"a-2"`) {
		t.Fatalf("task-a did not wake: frame=%q err=%v", frameA, err)
	}
	frameG, err := readSSEFrame(readerG)
	if err != nil || !strings.Contains(frameG, "event: update") {
		t.Fatalf("global /api/events did not wake: frame=%q err=%v", frameG, err)
	}
	time.Sleep(30 * time.Millisecond)
	if callsB.Load() != 1 {
		t.Fatalf("task-b woke up on Notify(task-a): callsB=%d", callsB.Load())
	}

	// Notify("") must wake task-b as well.
	h.Notify("")
	frameB, err := readSSEFrame(readerB)
	if err != nil || !strings.Contains(frameB, `"summary":"b-2"`) {
		t.Fatalf("task-b did not wake on Notify(\"\"): frame=%q err=%v", frameB, err)
	}

	cancel()
	_ = pipeA.Close()
	_ = pipeB.Close()
	_ = pipeG.Close()
	<-doneA
	<-doneB
	<-doneG
}

func TestConversationPollCadence(t *testing.T) {
	h := New(nil)
	if h.conversationActivePoll != 250*time.Millisecond ||
		h.conversationTerminalIdlePoll != 1500*time.Millisecond ||
		h.conversationIdlePoll != 5*time.Second {
		t.Fatalf("unexpected default poll intervals: active=%v termIdle=%v idle=%v",
			h.conversationActivePoll, h.conversationTerminalIdlePoll, h.conversationIdlePoll)
	}
	for _, tc := range []struct {
		name string
		conv map[string]any
		want time.Duration
	}{
		{"running status", map[string]any{"status": "running"}, h.conversationActivePoll},
		{"queued status", map[string]any{"status": "queued"}, h.conversationActivePoll},
		{"waiting status", map[string]any{"status": "waiting"}, h.conversationActivePoll},
		{"working activity while finished", map[string]any{"status": "finished", "activity_status": "working"}, h.conversationActivePoll},
		{"pending activity while finished", map[string]any{"status": "finished", "activity_status": "pending"}, h.conversationActivePoll},
		{"terminal live idle", map[string]any{"status": "finished", "activity_status": "idle", "terminal_live": true}, h.conversationTerminalIdlePoll},
		{"completely idle", map[string]any{"status": "finished", "activity_status": "idle", "terminal_live": false}, h.conversationIdlePoll},
	} {
		page := conversationPage{Conversation: tc.conv}
		if got := page.pollDelay(h.conversationActivePoll, h.conversationTerminalIdlePoll, h.conversationIdlePoll); got != tc.want {
			t.Errorf("%s: got %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestConversationTransientErrorRetriesAndFatal4xx(t *testing.T) {
	t.Run("recovers after 3 transient 502s", func(t *testing.T) {
		var calls atomic.Int32
		worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			n := calls.Add(1)
			if n == 1 {
				jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "running"}, "messages": []any{}, "cursor": 1, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
				return
			}
			if n >= 2 && n <= 4 {
				w.WriteHeader(http.StatusBadGateway)
				_, _ = io.WriteString(w, `{"error":"transient"}`)
				return
			}
			jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "finished"}, "messages": []any{map[string]any{"id": 2, "text": "recovered"}}, "cursor": 2, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
		})
		h := testHandler(worker)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil).WithContext(ctx)
		w, reader, pipeReader := newPipeResponse()
		defer pipeReader.Close()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatal(err)
		}
		second, err := readSSEFrame(reader)
		if err != nil || !strings.Contains(second, `"text":"recovered"`) {
			t.Fatalf("expected recovered update after 3 transient errors, got frame=%q err=%v", second, err)
		}
		cancel()
		_ = pipeReader.Close()
		<-done
	})

	t.Run("emits stream-error after exceeding 3 transient errors", func(t *testing.T) {
		var calls atomic.Int32
		worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if calls.Add(1) == 1 {
				jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "running"}, "messages": []any{}, "cursor": 1, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
				return
			}
			w.WriteHeader(http.StatusServiceUnavailable)
		})
		h := testHandler(worker)
		r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil)
		w, reader, pipeReader := newPipeResponse()
		defer pipeReader.Close()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatal(err)
		}
		errFrame, err := readSSEFrame(reader)
		if err != nil || !strings.Contains(errFrame, "event: stream-error") {
			t.Fatalf("expected stream-error frame, got %q err=%v", errFrame, err)
		}
		<-done
		if got := calls.Load(); got != 5 {
			t.Fatalf("expected 1 initial + 4 failed attempts (3 retries), got %d calls", got)
		}
	})

	t.Run("fails immediately on 404 without retrying", func(t *testing.T) {
		var calls atomic.Int32
		worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if calls.Add(1) == 1 {
				jsonResponse(w, map[string]any{"conversation": map[string]any{"status": "running"}, "messages": []any{}, "cursor": 1, "dev_logs": []any{}, "dev_cursor": 0, "has_more": false})
				return
			}
			w.WriteHeader(http.StatusNotFound)
		})
		h := testHandler(worker)
		r := httptest.NewRequest(http.MethodGet, "/api/conversations/task/events", nil)
		w, reader, pipeReader := newPipeResponse()
		defer pipeReader.Close()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatal(err)
		}
		errFrame, err := readSSEFrame(reader)
		if err != nil || !strings.Contains(errFrame, "event: stream-error") {
			t.Fatalf("expected immediate stream-error on 404, got %q err=%v", errFrame, err)
		}
		<-done
		if got := calls.Load(); got != 2 {
			t.Fatalf("expected 1 initial + 1 404 call without retries, got %d", got)
		}
	})
}

func TestEventsTransientErrorRetriesAndFatal4xx(t *testing.T) {
	t.Run("recovers after 3 transient errors", func(t *testing.T) {
		var calls atomic.Int32
		worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			n := calls.Add(1)
			if n == 1 {
				jsonResponse(w, map[string]any{"events": []any{}, "cursor": 0})
				return
			}
			if n >= 2 && n <= 4 {
				w.WriteHeader(http.StatusBadGateway)
				return
			}
			jsonResponse(w, map[string]any{"events": []any{map[string]any{
				"event": map[string]any{"id": 1, "text": "ok"},
				"task":  map[string]any{"id": "t"}, "name": "recovered",
			}}, "cursor": 1})
		})
		h := testHandler(worker)
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		r := httptest.NewRequest(http.MethodGet, "/api/events", nil).WithContext(ctx)
		w, reader, pipeReader := newPipeResponse()
		defer pipeReader.Close()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatal(err)
		}
		frame, err := readSSEFrame(reader)
		if err != nil || !strings.Contains(frame, "event: recovered") {
			t.Fatalf("expected recovered event frame, got %q err=%v", frame, err)
		}
		cancel()
		_ = pipeReader.Close()
		<-done
	})

	t.Run("fails immediately on 400 without retrying", func(t *testing.T) {
		var calls atomic.Int32
		worker := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if calls.Add(1) == 1 {
				jsonResponse(w, map[string]any{"events": []any{}, "cursor": 0})
				return
			}
			w.WriteHeader(http.StatusBadRequest)
		})
		h := testHandler(worker)
		r := httptest.NewRequest(http.MethodGet, "/api/events", nil)
		w, reader, pipeReader := newPipeResponse()
		defer pipeReader.Close()
		done := make(chan struct{})
		go func() { h.ServeHTTP(w, r); close(done); _ = w.writer.Close() }()
		if _, err := readSSEFrame(reader); err != nil {
			t.Fatal(err)
		}
		errFrame, err := readSSEFrame(reader)
		if err != nil || !strings.Contains(errFrame, "event: stream-error") {
			t.Fatalf("expected immediate stream-error on 400, got %q err=%v", errFrame, err)
		}
		<-done
		if got := calls.Load(); got != 2 {
			t.Fatalf("expected 2 calls without retries on 400, got %d", got)
		}
	})
}
