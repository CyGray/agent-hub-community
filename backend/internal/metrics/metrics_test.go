package metrics

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestNormalizeRoute(t *testing.T) {
	cases := []struct {
		method, path, want string
	}{
		{"GET", "/api/conversations", "GET /api/conversations"},
		{"GET", "/api/conversations/task-123/messages", "GET /api/conversations/:id/messages"},
		{"POST", "/api/conversations/task-123/queue/42/retry", "POST /api/conversations/:id/queue/:item/retry"},
		{"GET", "/api/projects/p1/icon", "GET /api/projects/:id/icon"},
		{"GET", "/api/uploads/proj1/image.png", "GET /api/uploads/:project/:file"},
		{"GET", "/api/tasks/t-9/claims", "GET /api/tasks/:id/claims"},
		{"GET", "/api/performance", "GET /api/performance"},
		{"GET", "/api/performance/tasks", "GET /api/performance/tasks"},
		{"GET", "/api/performance/tasks/task-123", "GET /api/performance/tasks/:id"},
	}
	for _, tc := range cases {
		if got := NormalizeRoute(tc.method, tc.path); got != tc.want {
			t.Errorf("NormalizeRoute(%q, %q) = %q, want %q", tc.method, tc.path, got, tc.want)
		}
	}
}

func TestRecorderSnapshotAndWrap(t *testing.T) {
	rec := New()
	for i := 1; i <= 20; i++ {
		status := http.StatusOK
		if i == 19 {
			status = http.StatusBadRequest
		} else if i == 20 {
			status = http.StatusInternalServerError
		}
		rec.Record("GET", "/api/conversations/task-abc/messages", status, time.Duration(i*30)*time.Millisecond)
	}

	snap := rec.Snapshot(4)
	if snap.TotalRequests != 20 || snap.Errors4xx != 1 || snap.Errors5xx != 1 || snap.LiveStreams != 4 {
		t.Fatalf("unexpected totals: %+v", snap)
	}
	if len(snap.Routes) != 1 {
		t.Fatalf("expected 1 normalized route, got %d", len(snap.Routes))
	}
	route := snap.Routes[0]
	if route.Route != "GET /api/conversations/:id/messages" {
		t.Fatalf("route = %q", route.Route)
	}
	if route.P50Ms < 290 || route.P50Ms > 330 {
		t.Fatalf("p50 = %v, want ~315", route.P50Ms)
	}
	if route.P95Ms < 550 || route.P95Ms > 600 {
		t.Fatalf("p95 = %v, want ~571.5", route.P95Ms)
	}
	if route.SlowCount != 4 {
		t.Fatalf("slowCount = %d, want 4 (>=500ms: 510,540,570,600)", route.SlowCount)
	}

	wrapped := rec.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusCreated)
	}), func(r *http.Request) bool {
		return r.URL.Path == "/api/events"
	})

	rr := httptest.NewRecorder()
	wrapped.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/api/events", nil))
	wrapped.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/api/conversations", nil))

	snap2 := rec.Snapshot(1)
	if snap2.StreamsOpened != 1 {
		t.Fatalf("streamsOpened = %d, want 1", snap2.StreamsOpened)
	}
	if snap2.TotalRequests != 21 {
		t.Fatalf("totalRequests = %d, want 21 (stream excluded)", snap2.TotalRequests)
	}
}
