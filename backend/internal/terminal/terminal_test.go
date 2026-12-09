package terminal

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestMatchesExactUpgradeRoute(t *testing.T) {
	for _, tc := range []struct {
		method, path string
		want         bool
	}{
		{http.MethodGet, "/api/conversations/id/terminal/ws", true},
		{http.MethodPost, "/api/conversations/id/terminal/ws", false},
		{http.MethodGet, "/api/conversations/id/terminal/ws/extra", false},
		{http.MethodGet, "/api/conversations//terminal/ws", false},
		{http.MethodGet, "/api/conversations/id/terminal", false},
	} {
		r := httptest.NewRequest(tc.method, tc.path, nil)
		if got := Matches(r); got != tc.want {
			t.Errorf("Matches(%s %s)=%v, want %v", tc.method, tc.path, got, tc.want)
		}
	}
}

func TestParseMessage(t *testing.T) {
	for _, tc := range []struct {
		raw string
		ok  bool
	}{
		{`{"type":"input","data":"hello"}`, true},
		{`{"type":"input","data":""}`, true},
		{`{"type":"resize","cols":80,"rows":24}`, true},
		{`[]`, false},
		{`{"type":"input","data":1}`, false},
		{`{"type":"input"}`, false},
		{`{"type":"resize","cols":1,"rows":24}`, false},
		{`{"type":"resize","cols":501,"rows":24}`, false},
		{`{"type":"resize","cols":80,"rows":251}`, false},
		{`{"type":"unknown"}`, false},
	} {
		_, err := parseMessage([]byte(tc.raw))
		if (err == nil) != tc.ok {
			t.Errorf("parseMessage(%s) err=%v, want ok=%v", tc.raw, err, tc.ok)
		}
	}
	if _, err := parseMessage([]byte(`{"type":"input","data":"` + strings.Repeat("x", maxInput) + `"}`)); err == nil {
		t.Fatal("oversized websocket message accepted")
	}
}

func TestServeRequiresOriginBeforePrivateLookup(t *testing.T) {
	called := false
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		called = true
		t.Fatal("private lookup ran without Origin")
		return nil, nil
	})}
	h := New(client)
	r := httptest.NewRequest("GET", "/api/conversations/id/terminal/ws", nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusBadRequest || called {
		t.Fatalf("missing Origin: status=%d privateLookup=%v", w.Code, called)
	}
}

func TestInvalidPrivateTargetIsRejected(t *testing.T) {
	called := false
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		called = true
		if r.URL.Host != "localhost" || r.Host != "localhost" || r.URL.Path != "/internal/conversations/id/terminal-target" {
			t.Fatalf("private request target: URL=%s Host=%s", r.URL, r.Host)
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"name":"invalid/name"}`)), Header: make(http.Header)}, nil
	})}
	h := New(client)
	r := httptest.NewRequest("GET", "/api/conversations/id/terminal/ws", nil)
	r.Host = "localhost"
	r.Header.Set("Origin", "http://localhost")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if !called || w.Code != http.StatusBadGateway {
		t.Fatalf("invalid private target: status=%d privateLookup=%v", w.Code, called)
	}
}

func TestTargetRejectsFailedUpstream(t *testing.T) {
	h := New(&http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 410, Body: io.NopCloser(strings.NewReader("{}")), Header: make(http.Header)}, nil
	})})
	_, status, err := h.target(context.Background(), "id")
	if err == nil || status != 410 {
		t.Fatalf("target status=%d error=%v", status, err)
	}
}

func TestCheckTargetFallbackAndAuthoritativeRejection(t *testing.T) {
	t.Run("uses terminal-check when available", func(t *testing.T) {
		var sawCheck, sawTarget bool
		h := New(&http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			switch r.URL.Path {
			case "/internal/conversations/id/terminal-check":
				sawCheck = true
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"name":"sess-1"}`)), Header: make(http.Header)}, nil
			case "/internal/conversations/id/terminal-target":
				sawTarget = true
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"name":"sess-1"}`)), Header: make(http.Header)}, nil
			default:
				t.Fatalf("unexpected path %s", r.URL.Path)
				return nil, nil
			}
		})})
		name, status, err := h.checkTarget(context.Background(), "id")
		if err != nil || status != 0 || name != "sess-1" || !sawCheck || sawTarget {
			t.Fatalf("got name=%q status=%d err=%v sawCheck=%v sawTarget=%v", name, status, err, sawCheck, sawTarget)
		}
	})

	t.Run("falls back to terminal-target on 404 Not found", func(t *testing.T) {
		var sawTarget bool
		h := New(&http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			switch r.URL.Path {
			case "/internal/conversations/id/terminal-check":
				return &http.Response{StatusCode: 404, Body: io.NopCloser(strings.NewReader(`{"error":"Not found"}`)), Header: make(http.Header)}, nil
			case "/internal/conversations/id/terminal-target":
				sawTarget = true
				return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"name":"legacy-sess"}`)), Header: make(http.Header)}, nil
			default:
				t.Fatalf("unexpected path %s", r.URL.Path)
				return nil, nil
			}
		})})
		name, status, err := h.checkTarget(context.Background(), "id")
		if err != nil || status != 0 || name != "legacy-sess" || !sawTarget {
			t.Fatalf("fallback failed: name=%q status=%d err=%v sawTarget=%v", name, status, err, sawTarget)
		}
	})

	t.Run("authoritative 4xx vs transient 5xx/network", func(t *testing.T) {
		for _, tc := range []struct {
			code          int
			body          string
			err           error
			authoritative bool
		}{
			{400, `{"error":"archived"}`, nil, true},
			{403, `{"error":"forbidden"}`, nil, true},
			{404, `{"error":"Conversation not found"}`, nil, true},
			{500, `{"error":"boom"}`, nil, false},
			{502, `{"error":"bad gateway"}`, nil, false},
			{0, "", errors.New("dial timeout"), false},
		} {
			h := New(&http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				if tc.err != nil {
					return nil, tc.err
				}
				return &http.Response{StatusCode: tc.code, Body: io.NopCloser(strings.NewReader(tc.body)), Header: make(http.Header)}, nil
			})})
			_, status, err := h.checkTarget(context.Background(), "id")
			if err == nil {
				t.Fatalf("tc %+v unexpectedly succeeded", tc)
			}
			if got := isAuthoritativeRejection(status); got != tc.authoritative {
				t.Fatalf("tc %+v status=%d authoritative=%v, want %v", tc, status, got, tc.authoritative)
			}
		}
	})
}

func TestPingLoopGraceRetriesAndGoingAway(t *testing.T) {
	runPingServer := func(t *testing.T, interval, timeout time.Duration, handler func(ctx context.Context, conn *websocket.Conn, cancel context.CancelFunc)) *httptest.Server {
		t.Helper()
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			conn, err := websocket.Accept(w, r, &websocket.AcceptOptions{InsecureSkipVerify: true})
			if err != nil {
				return
			}
			defer conn.CloseNow()
			ctx, cancel := context.WithCancel(r.Context())
			defer cancel()
			h := New(nil)
			h.pingInterval = interval
			h.pingTimeout = timeout
			h.maxMissedPings = 3
			readDone := make(chan struct{})
			go func() {
				defer close(readDone)
				for {
					if _, _, err := conn.Read(ctx); err != nil {
						return
					}
				}
			}()
			done := make(chan struct{})
			go func() {
				defer close(done)
				h.pingLoop(ctx, cancel, conn)
			}()
			handler(ctx, conn, cancel)
			cancel()
			_ = conn.CloseNow()
			<-done
			<-readDone
		}))
	}

	t.Run("recovers after two missed pings", func(t *testing.T) {
		var ctxCancelled atomic.Bool
		srv := runPingServer(t, 80*time.Millisecond, 30*time.Millisecond, func(_ context.Context, conn *websocket.Conn, _ context.CancelFunc) {
			time.Sleep(350 * time.Millisecond)
			if conn.Close(websocket.StatusNormalClosure, "ok") != nil {
				ctxCancelled.Store(true)
			}
		})
		defer srv.Close()

		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
		conn, _, err := websocket.Dial(ctx, wsURL, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer conn.CloseNow()

		// Miss 2 pings (80+30=110ms, 160+30=190ms), then start reading before 3rd ping times out (~270ms).
		time.Sleep(200 * time.Millisecond)
		_, _, readErr := conn.Read(ctx)
		if websocket.CloseStatus(readErr) != websocket.StatusNormalClosure {
			t.Fatalf("expected normal closure after recovering from missed pings, got status=%v err=%v", websocket.CloseStatus(readErr), readErr)
		}
		if ctxCancelled.Load() {
			t.Fatal("server closed connection prematurely")
		}
	})

	t.Run("closes with StatusGoingAway after 3 consecutive missed pings", func(t *testing.T) {
		srv := runPingServer(t, 25*time.Millisecond, 20*time.Millisecond, func(ctx context.Context, _ *websocket.Conn, _ context.CancelFunc) {
			<-ctx.Done()
		})
		defer srv.Close()

		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		wsURL := "ws" + strings.TrimPrefix(srv.URL, "http")
		conn, _, err := websocket.Dial(ctx, wsURL, nil)
		if err != nil {
			t.Fatal(err)
		}
		defer conn.CloseNow()

		// Do not read for > 3 * (25ms + 20ms) = 135ms so 3 pings time out.
		time.Sleep(220 * time.Millisecond)
		_, _, readErr := conn.Read(ctx)
		if websocket.CloseStatus(readErr) != websocket.StatusGoingAway {
			t.Fatalf("close status = %v, want StatusGoingAway (err=%v)", websocket.CloseStatus(readErr), readErr)
		}
	})
}
