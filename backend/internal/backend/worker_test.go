package backend

import (
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const fixture = `import argparse, http.server, os, signal, socketserver, threading
p = argparse.ArgumentParser()
p.add_argument('--socket')
args = p.parse_args()
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        if self.path == '/crash': os._exit(7)
        body = (self.headers['Host'] + ' ' + self.path).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
s = Server(args.socket, Handler)
signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=s.shutdown, daemon=True).start())
s.serve_forever(poll_interval=0.01)
s.server_close()
`

func TestWorkerProxyAndShutdown(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "go_worker.py"), []byte(fixture), 0600); err != nil {
		t.Fatal(err)
	}
	w, err := Start(context.Background(), "/usr/bin/python3", root, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(w.Stop)
	privateDir := w.dir
	info, err := os.Stat(privateDir)
	if err != nil || info.Mode().Perm() != 0700 {
		t.Fatalf("private worker directory: %v, %v", info, err)
	}
	r := httptest.NewRequest("GET", "/api/management?x=1", nil)
	r.Host = "private.example:8443"
	rw := httptest.NewRecorder()
	w.Proxy.ServeHTTP(rw, r)
	if rw.Code != 200 || rw.Body.String() != "private.example:8443 /api/management?x=1" {
		t.Fatalf("Host/path not preserved: %d %q", rw.Code, rw.Body.String())
	}
	w.Stop()
	select {
	case <-w.Done():
	default:
		t.Fatal("worker survived shutdown")
	}
	if _, err := os.Stat(privateDir); !os.IsNotExist(err) {
		t.Fatalf("worker directory not cleaned: %v", err)
	}
	rw = httptest.NewRecorder()
	w.Proxy.ServeHTTP(rw, r)
	if rw.Code != http.StatusBadGateway || !strings.Contains(rw.Body.String(), "Domain worker unavailable") {
		t.Fatalf("worker failure exposed internals: %d %s", rw.Code, rw.Body.String())
	}
}

func TestWorkerCrashIsObservable(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "go_worker.py"), []byte(fixture), 0600); err != nil {
		t.Fatal(err)
	}
	w, err := Start(context.Background(), "/usr/bin/python3", root, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Stop()
	resp, _ := w.Client.Get("http://worker/crash")
	if resp != nil {
		resp.Body.Close()
	}
	select {
	case <-w.Done():
		if w.Err() == nil {
			t.Fatal("crashed worker has no failure")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("worker crash not detected")
	}
}

func TestWorkerStartupFailure(t *testing.T) {
	root := t.TempDir()
	if _, err := Start(context.Background(), "/usr/bin/python3", root, io.Discard); err == nil {
		t.Fatal("accepted missing worker")
	}
	if err := os.WriteFile(filepath.Join(root, "go_worker.py"), []byte("raise SystemExit(5)"), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	started := time.Now()
	if _, err := Start(ctx, "/usr/bin/python3", root, io.Discard); err == nil || !strings.Contains(err.Error(), "exited during startup") {
		t.Fatalf("failed worker did not exit immediately: %v", err)
	} else if elapsed := time.Since(started); elapsed > time.Second {
		t.Fatalf("worker exit was not prompt: %s", elapsed)
	}
}

func TestWorkerWaitsForDelayedSocketStartup(t *testing.T) {
	root := t.TempDir()
	delayedFixture := "import time\ntime.sleep(0.15)\n" + fixture
	if err := os.WriteFile(filepath.Join(root, "go_worker.py"), []byte(delayedFixture), 0600); err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	var output bytes.Buffer
	w, err := Start(context.Background(), "/usr/bin/python3", root, &output)
	if err != nil {
		t.Fatalf("delayed worker startup: %v (%s)", err, output.String())
	}
	defer w.Stop()
	if elapsed := time.Since(started); elapsed < 100*time.Millisecond {
		t.Fatalf("worker did not wait for its delayed socket: %s", elapsed)
	}
}

func TestWorkerStartupTimeoutCoversInitialMigration(t *testing.T) {
	if workerStartupTimeout < 3*time.Minute {
		t.Fatalf("worker startup timeout = %s, want at least 3 minutes", workerStartupTimeout)
	}
}

func TestWorkerIdleConnTimeoutAlignedBelowPythonKeepAlive(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "go_worker.py"), []byte(fixture), 0600); err != nil {
		t.Fatal(err)
	}
	w, err := Start(context.Background(), "/usr/bin/python3", root, io.Discard)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Stop()
	tr, ok := w.Client.Transport.(*http.Transport)
	if !ok {
		t.Fatalf("unexpected transport type %T", w.Client.Transport)
	}
	if tr.IdleConnTimeout != 20*time.Second {
		t.Fatalf("IdleConnTimeout = %s, want 20s", tr.IdleConnTimeout)
	}
}
