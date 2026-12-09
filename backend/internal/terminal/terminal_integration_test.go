package terminal

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"agent-hub/internal/edge"
	"github.com/coder/websocket"
)

func TestTerminalPTYOverWebSocket(t *testing.T) {
	tmux, err := exec.LookPath("tmux")
	if err != nil {
		t.Skip("tmux executable is not installed")
	}
	label := fmt.Sprintf("hubtest-%d-%d", os.Getpid(), time.Now().UnixNano())
	name := "terminal-e2e"
	run := func(args ...string) ([]byte, error) {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		return exec.CommandContext(ctx, tmux, append([]string{"-L", label}, args...)...).CombinedOutput()
	}
	if out, err := run("-f", "/dev/null", "new-session", "-d", "-s", name, "/bin/cat"); err != nil {
		t.Fatalf("create isolated tmux session: %v: %s", err, out)
	}
	t.Cleanup(func() { _, _ = run("kill-server") })

	dir := t.TempDir()
	binDir := filepath.Join(dir, "bin")
	if err := os.Mkdir(binDir, 0700); err != nil {
		t.Fatal(err)
	}
	pidFile := filepath.Join(dir, "attach.pid")
	wrapper := `#!/bin/sh
if [ "$1" = "attach-session" ]; then
  if [ "$2" != "-t" ] || [ "$3" != "=$TMUX_EXPECTED_NAME" ]; then
    echo "bad target: $*" > "$TMUX_ATTACH_ARGS_FILE"
    exit 87
  fi
	  printf '%s\n' "$$" >> "$TMUX_ATTACH_PID_FILE"
	  printf '%s\n' "$*" >> "$TMUX_ATTACH_ARGS_FILE"
fi
exec "$TMUX_REAL_BINARY" -L "$TMUX_SOCKET_LABEL" "$@"
`
	if err := os.WriteFile(filepath.Join(binDir, "tmux"), []byte(wrapper), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("TMUX_REAL_BINARY", tmux)
	t.Setenv("TMUX_SOCKET_LABEL", label)
	t.Setenv("TMUX_EXPECTED_NAME", name)
	t.Setenv("TMUX_ATTACH_PID_FILE", pidFile)
	t.Setenv("TMUX_ATTACH_ARGS_FILE", filepath.Join(dir, "attach.args"))
	t.Setenv("PATH", binDir+string(os.PathListSeparator)+os.Getenv("PATH"))

	archived := atomic.Bool{}
	transientErr := atomic.Bool{}
	checkMissing := atomic.Bool{}
	mismatch := atomic.Bool{}
	lookups := atomic.Int64{}
	targetLookups := atomic.Int64{}
	checkLookups := atomic.Int64{}
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		lookups.Add(1)
		if r.Method != http.MethodGet || r.URL.Host != "localhost" || r.Host != "localhost" {
			return nil, fmt.Errorf("unexpected private request: %s Host=%s", r.URL, r.Host)
		}
		switch r.URL.Path {
		case "/internal/conversations/conv/terminal-target":
			targetLookups.Add(1)
		case "/internal/conversations/conv/terminal-check":
			checkLookups.Add(1)
			if checkMissing.Load() {
				return &http.Response{StatusCode: http.StatusNotFound, Body: io.NopCloser(strings.NewReader(`{"error":"Not found"}`)), Header: make(http.Header)}, nil
			}
		default:
			return nil, fmt.Errorf("unexpected private target request: %s Host=%s", r.URL, r.Host)
		}
		if transientErr.Load() {
			return &http.Response{StatusCode: http.StatusBadGateway, Body: io.NopCloser(strings.NewReader(`{"error":"worker busy"}`)), Header: make(http.Header)}, nil
		}
		if archived.Load() {
			return &http.Response{StatusCode: http.StatusBadRequest, Body: io.NopCloser(strings.NewReader(`{"error":"Restore this conversation to use its terminal"}`)), Header: make(http.Header)}, nil
		}
		if mismatch.Load() {
			return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(`{"name":"other-session"}`)), Header: make(http.Header)}, nil
		}
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(`{"name":"terminal-e2e"}`)), Header: make(http.Header)}, nil
	})}
	terminalHandler := New(client)
	terminalHandler.recheckInterval = 60 * time.Millisecond
	done := make(chan struct{}, 20)
	backend := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer func() { done <- struct{}{} }()
		if terminalHandler.Matches(r) {
			terminalHandler.ServeHTTP(w, r)
			return
		}
		http.NotFound(w, r)
	})
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	public, err := edge.New(edge.Config{Root: dir, AllowedHosts: []string{"localhost", "127.0.0.1"}, LoopbackPort: port, Backend: backend})
	if err != nil {
		t.Fatal(err)
	}
	serverContext, cancelServer := context.WithCancel(context.Background())
	defer cancelServer()
	server := httptest.NewUnstartedServer(public)
	server.Listener = listener
	server.Config.BaseContext = func(net.Listener) context.Context { return serverContext }
	server.Start()
	defer server.Close()
	wsURL := "ws" + strings.TrimPrefix(server.URL, "http") + "/api/conversations/conv/terminal/ws"
	dial := func(origin string) (*websocket.Conn, *http.Response, error) {
		headers := make(http.Header)
		if origin != "" {
			headers.Set("Origin", origin)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		return websocket.Dial(ctx, wsURL, &websocket.DialOptions{HTTPHeader: headers})
	}
	if _, resp, err := dial("http://evil.example"); err == nil || resp == nil || resp.StatusCode != http.StatusForbidden {
		if resp != nil && resp.Body != nil {
			_ = resp.Body.Close()
		}
		t.Fatalf("untrusted Origin: response=%v error=%v", resp, err)
	}
	if _, resp, err := dial(""); err == nil || resp == nil || resp.StatusCode != http.StatusBadRequest {
		if resp != nil && resp.Body != nil {
			_ = resp.Body.Close()
		}
		t.Fatalf("missing Origin: response=%v error=%v", resp, err)
	}
	if lookups.Load() != 0 {
		t.Fatal("rejected Origins reached the private worker")
	}
	waitHandler(t, done)

	connect := func() *websocket.Conn {
		t.Helper()
		conn, resp, err := dial(server.URL)
		if err != nil {
			if resp != nil && resp.Body != nil {
				_ = resp.Body.Close()
			}
			t.Fatalf("connect terminal: response=%v error=%v", resp, err)
		}
		return conn
	}
	var connections []*websocket.Conn
	defer func() {
		for _, conn := range connections {
			_ = conn.CloseNow()
		}
	}()
	conn := connect()
	connections = append(connections, conn)
	waitFor(t, 3*time.Second, func() bool {
		out, err := run("list-clients", "-F", "#{client_width},#{client_height}")
		return err == nil && strings.TrimSpace(string(out)) != ""
	})
	if err := conn.Write(context.Background(), websocket.MessageText, []byte(`{"type":"resize","cols":100,"rows":40}`)); err != nil {
		t.Fatalf("send resize: %v", err)
	}
	var size string
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		out, err := run("list-panes", "-F", "#{pane_width},#{pane_height}", "-t", "="+name)
		size = strings.TrimSpace(string(out))
		if err == nil && size == "100,39" {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if size != "100,39" {
		clients, _ := run("list-clients", "-F", "#{client_width},#{client_height}")
		t.Fatalf("PTY resize did not reach tmux pane: pane=%q clients=%q", size, clients)
	}
	marker := "utf8-marker-雪\tline"
	targetsBefore := targetLookups.Load()
	// Input/resize must not block on synchronous target checks and must survive transient 502s on background rechecks.
	transientErr.Store(true)
	if err := conn.Write(context.Background(), websocket.MessageText, mustJSON(t, map[string]string{"type": "input", "data": marker + "\n"})); err != nil {
		t.Fatalf("send terminal input: %v", err)
	}
	readUntil(t, conn, "utf8-marker-雪", 5*time.Second)
	if targetLookups.Load() != targetsBefore {
		t.Fatalf("input/resize triggered synchronous /terminal-target lookups: before=%d after=%d", targetsBefore, targetLookups.Load())
	}
	checksBefore := checkLookups.Load()
	waitFor(t, 2*time.Second, func() bool {
		return checkLookups.Load() >= checksBefore+3
	})
	// Connection must still be alive and echoing after multiple 502 background rechecks.
	if err := conn.Write(context.Background(), websocket.MessageText, mustJSON(t, map[string]string{"type": "input", "data": "still-alive\n"})); err != nil {
		t.Fatalf("terminal closed on transient 502 recheck: %v", err)
	}
	readUntil(t, conn, "still-alive", 5*time.Second)

	// Legacy fixture fallback: 404 Not found on /terminal-check falls back to /terminal-target.
	transientErr.Store(false)
	checkMissing.Store(true)
	targetsBefore = targetLookups.Load()
	waitFor(t, 2*time.Second, func() bool {
		return targetLookups.Load() > targetsBefore
	})
	checkMissing.Store(false)
	if err := conn.Write(context.Background(), websocket.MessageText, mustJSON(t, map[string]string{"type": "input", "data": "fallback-ok\n"})); err != nil {
		t.Fatalf("terminal closed during /terminal-check fallback: %v", err)
	}
	readUntil(t, conn, "fallback-ok", 5*time.Second)
	for i := 1; i < 9; i++ {
		connections = append(connections, connect())
	}
	waitFor(t, 3*time.Second, func() bool {
		out, err := run("list-clients", "-F", "#{client_pid}")
		return err == nil && len(strings.Fields(string(out))) == 9
	})
	for _, conn := range connections {
		if err := conn.Close(websocket.StatusNormalClosure, "detach"); err != nil {
			t.Fatalf("close browser: %v", err)
		}
		waitHandler(t, done)
	}
	waitFor(t, 3*time.Second, func() bool { return !processAlive(t, pidFile) })
	if out, err := run("has-session", "-t", "="+name); err != nil {
		t.Fatalf("browser disconnect removed tmux session: %v: %s", err, out)
	}

	if err := os.Remove(pidFile); err != nil {
		t.Fatal(err)
	}
	connections = nil
	conn = connect()
	connections = append(connections, conn)
	waitFor(t, 3*time.Second, func() bool {
		_, err := os.Stat(pidFile)
		return err == nil
	})
	archived.Store(true)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	var closeErr error
	for {
		_, _, readErr := conn.Read(ctx)
		if readErr != nil {
			closeErr = readErr
			break
		}
	}
	cancel()
	if websocket.CloseStatus(closeErr) != websocket.StatusPolicyViolation {
		t.Fatalf("archived terminal close status=%v error=%v", websocket.CloseStatus(closeErr), closeErr)
	}
	waitHandler(t, done)
	waitFor(t, 3*time.Second, func() bool { return !processAlive(t, pidFile) })
	if out, err := run("has-session", "-t", "="+name); err != nil {
		t.Fatalf("archived disconnect removed tmux session: %v: %s", err, out)
	}

	// Name mismatch on background recheck also closes with StatusPolicyViolation.
	archived.Store(false)
	if err := os.Remove(pidFile); err != nil {
		t.Fatal(err)
	}
	conn = connect()
	connections = append(connections, conn)
	waitFor(t, 3*time.Second, func() bool {
		_, err := os.Stat(pidFile)
		return err == nil
	})
	mismatch.Store(true)
	ctx, cancel = context.WithTimeout(context.Background(), 5*time.Second)
	for {
		_, _, readErr := conn.Read(ctx)
		if readErr != nil {
			closeErr = readErr
			break
		}
	}
	cancel()
	if websocket.CloseStatus(closeErr) != websocket.StatusPolicyViolation {
		t.Fatalf("mismatched terminal close status=%v error=%v", websocket.CloseStatus(closeErr), closeErr)
	}
	waitHandler(t, done)
	waitFor(t, 3*time.Second, func() bool { return !processAlive(t, pidFile) })
	mismatch.Store(false)

	archived.Store(false)
	if err := os.Remove(pidFile); err != nil {
		t.Fatal(err)
	}
	connections = nil
	conn = connect()
	connections = append(connections, conn)
	waitFor(t, 3*time.Second, func() bool {
		_, err := os.Stat(pidFile)
		return err == nil
	})
	cancelServer()
	ctx, cancel = context.WithTimeout(context.Background(), 5*time.Second)
	for {
		_, _, err = conn.Read(ctx)
		if err != nil {
			break
		}
	}
	cancel()
	if err == nil || errors.Is(err, context.DeadlineExceeded) {
		t.Fatal("WebSocket remained open after server context cancellation")
	}
	waitHandler(t, done)
	waitFor(t, 3*time.Second, func() bool { return !processAlive(t, pidFile) })
	if out, err := run("has-session", "-t", "="+name); err != nil {
		t.Fatalf("server shutdown removed tmux session: %v: %s", err, out)
	}
}

func mustJSON(t *testing.T, value any) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func readUntil(t *testing.T, conn *websocket.Conn, wanted string, timeout time.Duration) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	var output strings.Builder
	for !strings.Contains(output.String(), wanted) {
		typ, data, err := conn.Read(ctx)
		if err != nil {
			t.Fatalf("read terminal output: %v (received %q)", err, output.String())
		}
		if typ != websocket.MessageBinary {
			t.Fatalf("terminal output message type = %v", typ)
		}
		output.Write(data)
	}
}

func waitFor(t *testing.T, timeout time.Duration, condition func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if condition() {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatal("condition did not become true before timeout")
}

func waitHandler(t *testing.T, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("terminal handler remained blocked after WebSocket close")
	}
}

func processAlive(t *testing.T, pidFile string) bool {
	t.Helper()
	data, err := os.ReadFile(pidFile)
	if err != nil {
		return false
	}
	for _, line := range strings.Fields(string(data)) {
		var pid int
		if _, err := fmt.Sscanf(line, "%d", &pid); err != nil {
			t.Fatal(err)
		}
		if syscall.Kill(pid, 0) == nil {
			return true
		}
	}
	return false
}
