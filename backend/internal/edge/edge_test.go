package edge

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newEdge(t *testing.T, backend http.Handler) http.Handler {
	t.Helper()
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "index.html"), []byte(strings.Repeat("static shell ", 100)), 0600); err != nil {
		t.Fatal(err)
	}
	h, err := New(Config{
		Root: root, AllowedHosts: []string{"localhost", "127.0.0.1"},
		AllowedOrigins: []string{"http://localhost:1234", "http://127.0.0.1:9090", "https://hub.example.invalid"},
		LoopbackPort:   1234, Backend: backend,
	})
	if err != nil {
		t.Fatal(err)
	}
	return h
}

func req(h http.Handler, method, target string, headers map[string]string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, target, nil)
	r.Host = "localhost:1234"
	for k, v := range headers {
		r.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

func TestHostOriginAndStaticOriginRules(t *testing.T) {
	called := false
	h := newEdge(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { called = true; w.WriteHeader(204) }))
	for _, tc := range []struct {
		path, origin, fetch string
		status              int
	}{
		{"/api/x", "http://evil.example", "", 403},
		{"/api/x", "", "cross-site", 403},
		{"/", "null", "cross-site", 200},
		{"/api/x", "http://localhost:1234", "", 204},
		{"/api/x", "https://localhost:1234", "", 403},
		{"/api/x", "http://localhost:9999", "", 403},
		{"/api/x", "https://hub.example.invalid", "", 204},
		{"/api/x", "https://hub.example.invalid:444", "", 403},
	} {
		called = false
		r := map[string]string{}
		if tc.origin != "" {
			r["Origin"] = tc.origin
		}
		if tc.fetch != "" {
			r["Sec-Fetch-Site"] = tc.fetch
		}
		got := req(h, "GET", tc.path, r)
		if got.Code != tc.status {
			t.Errorf("%s Origin=%q Fetch=%q: got %d want %d", tc.path, tc.origin, tc.fetch, got.Code, tc.status)
		}
		if tc.status == 204 && !called {
			t.Error("trusted API request did not reach backend")
		}
		if tc.status == 403 && called {
			t.Error("untrusted request reached backend")
		}
		for _, name := range []string{"X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options", "Content-Security-Policy"} {
			if got.Header().Get(name) == "" {
				t.Errorf("missing %s on %s", name, tc.path)
			}
		}
	}
	bad := httptest.NewRequest("GET", "http://evil.example/", nil)
	bad.Host = "evil.example"
	w := httptest.NewRecorder()
	h.ServeHTTP(w, bad)
	if w.Code != 403 {
		t.Fatalf("untrusted host got %d", w.Code)
	}
	dupOrigin := httptest.NewRequest("GET", "/", nil)
	dupOrigin.Host = "localhost"
	dupOrigin.Header.Add("Origin", "http://localhost")
	dupOrigin.Header.Add("Origin", "http://localhost")
	w = httptest.NewRecorder()
	h.ServeHTTP(w, dupOrigin)
	if w.Code != 403 {
		t.Fatalf("duplicate static Origin got %d", w.Code)
	}
	reflected := httptest.NewRequest("GET", "/api/x", nil)
	reflected.Host = "localhost:9999"
	reflected.Header.Set("Origin", "http://localhost:9999")
	w = httptest.NewRecorder()
	h.ServeHTTP(w, reflected)
	if w.Code != 403 {
		t.Fatalf("request Host reflection bypassed origin allowlist: %d", w.Code)
	}
}

func TestOriginAllowlistUsesActualEphemeralLoopbackPort(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "index.html"), []byte("shell"), 0600); err != nil {
		t.Fatal(err)
	}
	h, err := New(Config{Root: root, AllowedHosts: []string{"127.0.0.1", "localhost"}, LoopbackPort: port, Backend: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })})
	if err != nil {
		t.Fatal(err)
	}
	s := httptest.NewUnstartedServer(h)
	s.Listener = listener
	s.Start()
	defer s.Close()
	client := &http.Client{Timeout: time.Second}
	request, err := http.NewRequest(http.MethodGet, s.URL+"/api/x", nil)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Origin", s.URL)
	resp, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != 204 {
		t.Fatalf("actual ephemeral origin got %d", resp.StatusCode)
	}
	request, _ = http.NewRequest(http.MethodGet, s.URL+"/api/x", nil)
	request.Header.Set("Origin", "http://127.0.0.1:1")
	resp, err = client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != 403 {
		t.Fatalf("unconfigured ephemeral origin got %d", resp.StatusCode)
	}
}

func TestStaticAllowlistAndInternalBlock(t *testing.T) {
	called := false
	h := newEdge(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		if r.URL.Path == "/internal" || strings.HasPrefix(r.URL.Path, "/internal/") {
			t.Errorf("private path reached backend: %s", r.URL.Path)
		}
		if r.URL.Path == "/internalx" {
			w.WriteHeader(204)
			return
		}
		http.NotFound(w, r)
	}))
	for _, path := range []string{"/missing.js", "/../server.py", "/internal", "/internal/state", "/internalx", "//internal/events-page", "///internal/conversations/task/stream-page", "/%69nternal/events-page", "/internal%2fevents-page"} {
		called = false
		w := req(h, "GET", path, nil)
		if w.Code != 404 || called {
			t.Errorf("%s: status=%d backend=%v", path, w.Code, called)
		}
	}
}

func TestStaticGzipAndNoGzipQuality(t *testing.T) {
	h := newEdge(t, http.NotFoundHandler())
	w := req(h, "GET", "/", map[string]string{"Accept-Encoding": "gzip"})
	if w.Code != 200 || w.Header().Get("Content-Encoding") != "gzip" || !strings.Contains(w.Header().Get("Vary"), "Accept-Encoding") {
		t.Fatalf("gzip response: %d headers=%v", w.Code, w.Header())
	}
	zr, err := gzip.NewReader(w.Body)
	if err != nil {
		t.Fatal(err)
	}
	plain, err := io.ReadAll(zr)
	if err != nil {
		t.Fatal(err)
	}
	_ = zr.Close()
	if string(plain) != strings.Repeat("static shell ", 100) {
		t.Fatal("gzip body changed")
	}
	w = req(h, "GET", "/", map[string]string{"Accept-Encoding": "gzip;q=0, *;q=1"})
	if w.Header().Get("Content-Encoding") != "" {
		t.Fatal("gzip q=0 was ignored")
	}
	w = req(h, "GET", "/", map[string]string{"Accept-Encoding": "gzip;q=0.5"})
	if w.Header().Get("Content-Encoding") != "gzip" {
		t.Fatal("positive gzip quality was ignored")
	}
}

func TestPostGuardsAndBackendForwarding(t *testing.T) {
	var gotPath, gotBody string
	backend := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		data, err := io.ReadAll(r.Body)
		if err != nil {
			http.Error(w, "body limit", 413)
			return
		}
		gotBody = string(data)
		w.WriteHeader(202)
	})
	h := newEdge(t, backend)
	for _, tc := range []struct {
		path    string
		headers map[string]string
		length  int64
		status  int
	}{
		{"/api/x", map[string]string{}, 2, 415},
		{"/api/x", map[string]string{"Content-Type": "application/json"}, 256*1024 + 1, 413},
		{"/api/files", map[string]string{"Content-Type": "application/json"}, 512 * 1024, 202},
		{"/api/files", map[string]string{"Content-Type": "application/json"}, 2*1024*1024 + 1, 413},
		{"/api/conversations/task-1/file", map[string]string{"Content-Type": "application/json"}, 512 * 1024, 202},
		{"/api/conversations/task-1/file", map[string]string{"Content-Type": "application/json"}, 2*1024*1024 + 1, 413},
		{"/api/transcribe", map[string]string{"Content-Type": "application/json"}, 25*1024*1024 + 1, 413},
		{"/api/uploads", map[string]string{"Content-Type": "application/json"}, 12*1024*1024 + 1, 413},
		{"/api/x", map[string]string{"Content-Type": "application/json"}, 2, 202},
	} {
		r := httptest.NewRequest("POST", tc.path, strings.NewReader("{}"))
		r.Host = "localhost"
		r.Header.Set("Content-Type", tc.headers["Content-Type"])
		r.ContentLength = tc.length
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tc.status {
			t.Errorf("%s length=%d: got %d want %d", tc.path, tc.length, w.Code, tc.status)
		}
	}
	if gotPath != "/api/x" || gotBody != "{}" {
		t.Fatalf("backend got path %q body %q", gotPath, gotBody)
	}
	r := httptest.NewRequest("POST", "/api/x", strings.NewReader("{}"))
	r.Host = "localhost"
	r.Header.Set("Content-Type", "application/json")
	r.TransferEncoding = []string{"chunked"}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 400 {
		t.Fatalf("chunked framing got %d", w.Code)
	}
}

func TestNewRequiresUsableConfig(t *testing.T) {
	if _, err := New(Config{}); err == nil {
		t.Fatal("empty config accepted")
	}
	if _, err := New(Config{Root: t.TempDir(), AllowedHosts: []string{"localhost"}}); err == nil {
		t.Fatal("missing backend accepted")
	}
}

func TestConfiguredHostsAcceptIPv6AndIgnoreEmptyEntries(t *testing.T) {
	h, err := New(Config{Root: t.TempDir(), AllowedHosts: []string{"", " localhost ", "::1", ""}, Backend: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) })})
	if err != nil {
		t.Fatal(err)
	}
	for _, host := range []string{"localhost:8787", "[::1]:8787"} {
		r := httptest.NewRequest("GET", "/api/test", nil)
		r.Host = host
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 204 {
			t.Fatalf("configured host %s rejected: %d", host, w.Code)
		}
	}
	if _, err := New(Config{Root: t.TempDir(), AllowedHosts: []string{"", " "}, Backend: http.NotFoundHandler()}); err == nil {
		t.Fatal("empty host allowlist accepted")
	}
}

func TestStaticETagConditional304AndInMemoryCache(t *testing.T) {
	root := t.TempDir()
	indexPath := filepath.Join(root, "index.html")
	initial := strings.Repeat("static shell ", 100)
	if err := os.WriteFile(indexPath, []byte(initial), 0600); err != nil {
		t.Fatal(err)
	}
	h, err := New(Config{
		Root: root, AllowedHosts: []string{"localhost"},
		LoopbackPort: 1234, Backend: http.NotFoundHandler(),
	})
	if err != nil {
		t.Fatal(err)
	}

	// First request warms raw+gzip cache and returns ETag + Cache-Control: no-cache.
	w := req(h, "GET", "/", map[string]string{"Accept-Encoding": "gzip"})
	if w.Code != http.StatusOK {
		t.Fatalf("initial GET / status = %d", w.Code)
	}
	etag := w.Header().Get("ETag")
	if etag == "" {
		t.Fatal("missing ETag header on static response")
	}
	if got := w.Header().Get("Cache-Control"); got != "no-cache" {
		t.Fatalf("Cache-Control = %q, want no-cache", got)
	}
	if w.Header().Get("Content-Encoding") != "gzip" {
		t.Fatalf("expected gzip encoding, got %q", w.Header().Get("Content-Encoding"))
	}

	// Matching If-None-Match returns 304 Not Modified with security headers and ETag.
	w304 := req(h, "GET", "/", map[string]string{"If-None-Match": etag, "Accept-Encoding": "gzip"})
	if w304.Code != http.StatusNotModified {
		t.Fatalf("conditional GET status = %d, want 304", w304.Code)
	}
	if w304.Body.Len() != 0 {
		t.Fatalf("304 response unexpectedly had %d body bytes", w304.Body.Len())
	}
	if w304.Header().Get("ETag") != etag || w304.Header().Get("Cache-Control") != "no-cache" {
		t.Fatalf("304 headers missing ETag/Cache-Control: %v", w304.Header())
	}
	for _, name := range []string{"X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options", "Content-Security-Policy"} {
		if w304.Header().Get(name) == "" {
			t.Errorf("304 response missing %s", name)
		}
	}

	// Remove read permission while keeping (modTime, size) unchanged: cache hits must NOT re-read disk.
	if os.Geteuid() != 0 {
		t.Cleanup(func() { _ = os.Chmod(indexPath, 0600) })
		if err := os.Chmod(indexPath, 0000); err != nil {
			t.Fatal(err)
		}
		wRaw := req(h, "GET", "/", nil)
		if wRaw.Code != http.StatusOK || wRaw.Body.String() != initial {
			t.Fatalf("raw cache hit failed when file unreadable: status=%d len=%d", wRaw.Code, wRaw.Body.Len())
		}
		wGzip := req(h, "GET", "/", map[string]string{"Accept-Encoding": "gzip"})
		if wGzip.Code != http.StatusOK || wGzip.Header().Get("Content-Encoding") != "gzip" {
			t.Fatalf("gzip cache hit failed when file unreadable: status=%d headers=%v", wGzip.Code, wGzip.Header())
		}
		if err := os.Chmod(indexPath, 0600); err != nil {
			t.Fatal(err)
		}
	}

	// Updating the file changes (modTime, size), invalidating the ETag and cache entry.
	updated := strings.Repeat("updated shell ", 110)
	if err := os.WriteFile(indexPath, []byte(updated), 0600); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(2 * time.Second)
	if err := os.Chtimes(indexPath, future, future); err != nil {
		t.Fatal(err)
	}
	wUpdated := req(h, "GET", "/", map[string]string{"If-None-Match": etag})
	if wUpdated.Code != http.StatusOK || wUpdated.Body.String() != updated {
		t.Fatalf("stale ETag after update: status=%d bodyLen=%d", wUpdated.Code, wUpdated.Body.Len())
	}
	if wUpdated.Header().Get("ETag") == etag {
		t.Fatalf("ETag did not change after file update: %q", etag)
	}
}

func newEdgeWithRoot(t *testing.T, backend http.Handler) (http.Handler, string) {
	t.Helper()
	root := t.TempDir()
	h, err := New(Config{
		Root: root, AllowedHosts: []string{"localhost", "127.0.0.1"},
		AllowedOrigins: []string{"http://localhost:1234"},
		LoopbackPort:   1234, Backend: backend,
	})
	if err != nil {
		t.Fatal(err)
	}
	return h, root
}

func writeDesktopRelease(t *testing.T, root, manifestJSON, binaryFilename string, binaryContent []byte) {
	t.Helper()
	distDir := filepath.Join(root, "desktop", "dist")
	if err := os.MkdirAll(distDir, 0755); err != nil {
		t.Fatal(err)
	}
	if manifestJSON != "" {
		if err := os.WriteFile(filepath.Join(distDir, "manifest.json"), []byte(manifestJSON), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if binaryFilename != "" && binaryContent != nil {
		target := filepath.Join(distDir, filepath.FromSlash(binaryFilename))
		if err := os.MkdirAll(filepath.Dir(target), 0755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(target, binaryContent, 0600); err != nil {
			t.Fatal(err)
		}
	}
}

func assertSecurityHeaders(t *testing.T, h http.Header, ctx string) {
	t.Helper()
	for _, name := range []string{"X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options", "Content-Security-Policy"} {
		if h.Get(name) == "" {
			t.Errorf("%s: missing security header %s", ctx, name)
		}
	}
}

func TestDesktopLatestEndpoint(t *testing.T) {
	backendCalled := false
	h, root := newEdgeWithRoot(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		backendCalled = true
		w.WriteHeader(http.StatusNoContent)
	}))

	// 1. Missing manifest -> 200 {"available":false}
	w := req(h, "GET", "/api/desktop/latest", nil)
	if w.Code != http.StatusOK {
		t.Fatalf("missing manifest status = %d, want 200", w.Code)
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("missing manifest Cache-Control = %q, want no-store", w.Header().Get("Cache-Control"))
	}
	assertSecurityHeaders(t, w.Header(), "latest missing")
	var missingResp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &missingResp); err != nil {
		t.Fatal(err)
	}
	if missingResp["available"] != false || len(missingResp) != 1 {
		t.Fatalf("missing manifest body = %v, want {available:false}", missingResp)
	}
	if backendCalled {
		t.Fatal("desktop latest request was forwarded to backend")
	}

	// 2. Path traversal or invalid filenames in manifest -> 200 {"available":false}
	secretPath := filepath.Join(root, "desktop", "secret.exe")
	if err := os.MkdirAll(filepath.Dir(secretPath), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(secretPath, []byte("secret"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, badName := range []string{"../secret.exe", `..\secret.exe`, "sub/agent.exe", ".", "..", ""} {
		manifest, _ := json.Marshal(desktopManifest{
			Version:   "0.1.0",
			Filename:  badName,
			Size:      6,
			SHA256:    "abc",
			UpdatedAt: "2026-11-20T00:00:00Z",
		})
		writeDesktopRelease(t, root, string(manifest), "", nil)
		w = req(h, "GET", "/api/desktop/latest", nil)
		if w.Code != http.StatusOK {
			t.Fatalf("bad filename %q status = %d", badName, w.Code)
		}
		var resp map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
			t.Fatal(err)
		}
		if resp["available"] != false {
			t.Fatalf("bad filename %q unexpectedly available: %v", badName, resp)
		}
	}

	// 3. Size mismatch -> 200 {"available":false}
	payload := []byte("MZ-valid-desktop-binary")
	badSizeManifest, _ := json.Marshal(desktopManifest{
		Version:   "0.1.0",
		Filename:  "agent-hub-desktop.exe",
		Size:      int64(len(payload) + 10),
		SHA256:    "deadbeef",
		UpdatedAt: "2026-11-20T01:00:00Z",
	})
	writeDesktopRelease(t, root, string(badSizeManifest), "agent-hub-desktop.exe", payload)
	w = req(h, "GET", "/api/desktop/latest", nil)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"available":false`) {
		t.Fatalf("size mismatch got %d %s", w.Code, w.Body.String())
	}

	// 4. Valid manifest + matching binary -> 200 with all fields & Cache-Control: no-store
	validManifest := desktopManifest{
		Version:   "0.2.0",
		Filename:  "agent-hub-desktop.exe",
		Size:      int64(len(payload)),
		SHA256:    "0123456789abcdef",
		UpdatedAt: "2026-11-20T01:23:45Z",
	}
	rawManifest, _ := json.Marshal(validManifest)
	writeDesktopRelease(t, root, string(rawManifest), "agent-hub-desktop.exe", payload)
	w = req(h, "GET", "/api/desktop/latest", nil)
	if w.Code != http.StatusOK {
		t.Fatalf("valid latest status = %d, body = %s", w.Code, w.Body.String())
	}
	if got := w.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("valid latest Cache-Control = %q, want no-store", got)
	}
	assertSecurityHeaders(t, w.Header(), "latest valid")
	var got desktopLatestResponse
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if !got.Available || got.Version != validManifest.Version || got.Filename != validManifest.Filename ||
		got.Size != validManifest.Size || got.SHA256 != validManifest.SHA256 || got.UpdatedAt != validManifest.UpdatedAt {
		t.Fatalf("valid latest response mismatch: %+v", got)
	}

	// 5. Untrusted Host / Origin -> 403
	untrusted := httptest.NewRequest("GET", "/api/desktop/latest", nil)
	untrusted.Host = "evil.example"
	uw := httptest.NewRecorder()
	h.ServeHTTP(uw, untrusted)
	if uw.Code != http.StatusForbidden {
		t.Fatalf("untrusted host status = %d, want 403", uw.Code)
	}
	assertSecurityHeaders(t, uw.Header(), "latest untrusted host")

	untrustedOrigin := req(h, "GET", "/api/desktop/latest", map[string]string{"Origin": "https://evil.example"})
	if untrustedOrigin.Code != http.StatusForbidden {
		t.Fatalf("untrusted origin status = %d, want 403", untrustedOrigin.Code)
	}

	// 6. Non-GET rejected -> 405
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete, http.MethodHead} {
		mw := req(h, method, "/api/desktop/latest", nil)
		if mw.Code != http.StatusMethodNotAllowed {
			t.Fatalf("%s /api/desktop/latest status = %d, want 405", method, mw.Code)
		}
		if mw.Header().Get("Allow") != http.MethodGet {
			t.Fatalf("%s /api/desktop/latest Allow = %q, want GET", method, mw.Header().Get("Allow"))
		}
	}

	if backendCalled {
		t.Fatal("backend should never be called for /api/desktop/latest")
	}
}

func TestDesktopDownloadEndpoint(t *testing.T) {
	backendCalled := false
	h, root := newEdgeWithRoot(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		backendCalled = true
		w.WriteHeader(http.StatusNoContent)
	}))

	// 1. Missing build -> 404 JSON {"error":"Desktop build not available"}
	w := req(h, "GET", "/api/desktop/download", nil)
	if w.Code != http.StatusNotFound {
		t.Fatalf("missing download status = %d, want 404", w.Code)
	}
	if w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("missing download Cache-Control = %q, want no-store", w.Header().Get("Cache-Control"))
	}
	assertSecurityHeaders(t, w.Header(), "download missing")
	var errResp map[string]string
	if err := json.Unmarshal(w.Body.Bytes(), &errResp); err != nil {
		t.Fatal(err)
	}
	if errResp["error"] != "Desktop build not available" {
		t.Fatalf("missing download error = %q", errResp["error"])
	}

	// 2. Present build (> 4 MB to prove no static cache buffering limit) -> 200 streaming + headers
	payload := bytes.Repeat([]byte("PE\x00\x00GPUI-DESKTOP-EXE-"), 250000) // ~5 MB
	manifest, _ := json.Marshal(desktopManifest{
		Version:   "0.3.0",
		Filename:  "agent-hub-desktop.exe",
		Size:      int64(len(payload)),
		SHA256:    "feedface",
		UpdatedAt: "2026-11-20T01:30:00Z",
	})
	writeDesktopRelease(t, root, string(manifest), "agent-hub-desktop.exe", payload)

	w = req(h, "GET", "/api/desktop/download", nil)
	if w.Code != http.StatusOK {
		t.Fatalf("download status = %d, want 200", w.Code)
	}
	if got := w.Header().Get("Content-Type"); got != "application/octet-stream" {
		t.Fatalf("Content-Type = %q, want application/octet-stream", got)
	}
	if got := w.Header().Get("Content-Disposition"); got != `attachment; filename="agent-hub-desktop.exe"` {
		t.Fatalf("Content-Disposition = %q", got)
	}
	if got := w.Header().Get("X-Content-Type-Options"); got != "nosniff" {
		t.Fatalf("X-Content-Type-Options = %q, want nosniff", got)
	}
	if got := w.Header().Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control = %q, want no-store", got)
	}
	assertSecurityHeaders(t, w.Header(), "download valid")
	if !bytes.Equal(w.Body.Bytes(), payload) {
		t.Fatalf("downloaded body mismatch: got %d bytes, want %d bytes", w.Body.Len(), len(payload))
	}

	// Verify Range support from http.ServeContent.
	rw := req(h, "GET", "/api/desktop/download", map[string]string{"Range": "bytes=0-15"})
	if rw.Code != http.StatusPartialContent {
		t.Fatalf("range download status = %d, want 206", rw.Code)
	}
	if !bytes.Equal(rw.Body.Bytes(), payload[:16]) {
		t.Fatalf("range bytes = %q, want %q", rw.Body.Bytes(), payload[:16])
	}

	// 3. Untrusted host / origin -> 403
	untrusted := httptest.NewRequest("GET", "/api/desktop/download", nil)
	untrusted.Host = "evil.example"
	uw := httptest.NewRecorder()
	h.ServeHTTP(uw, untrusted)
	if uw.Code != http.StatusForbidden {
		t.Fatalf("untrusted host download status = %d, want 403", uw.Code)
	}

	untrustedOrigin := req(h, "GET", "/api/desktop/download", map[string]string{"Origin": "https://evil.example"})
	if untrustedOrigin.Code != http.StatusForbidden {
		t.Fatalf("untrusted origin download status = %d, want 403", untrustedOrigin.Code)
	}

	// 4. Non-GET method rejected -> 405
	for _, method := range []string{http.MethodPost, http.MethodPut, http.MethodDelete, http.MethodHead} {
		mw := req(h, method, "/api/desktop/download", map[string]string{"Content-Type": "application/json"})
		if mw.Code != http.StatusMethodNotAllowed {
			t.Fatalf("%s /api/desktop/download status = %d, want 405", method, mw.Code)
		}
		if mw.Header().Get("Allow") != http.MethodGet {
			t.Fatalf("%s /api/desktop/download Allow = %q, want GET", method, mw.Header().Get("Allow"))
		}
	}

	if backendCalled {
		t.Fatal("backend should never be called for /api/desktop/download")
	}
}

func TestDesktopReleaseRejectsSymlinks(t *testing.T) {
	backendCalled := false
	h, root := newEdgeWithRoot(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		backendCalled = true
		w.WriteHeader(http.StatusNoContent)
	}))

	outsideDir := t.TempDir()
	outsideExe := filepath.Join(outsideDir, "outside.exe")
	outsidePayload := []byte("MZ-outside-secret")
	if err := os.WriteFile(outsideExe, outsidePayload, 0600); err != nil {
		t.Fatal(err)
	}
	outsideManifest := filepath.Join(outsideDir, "manifest.json")
	rawManifest, _ := json.Marshal(desktopManifest{
		Version:   "0.9.0",
		Filename:  "agent-hub-desktop.exe",
		Size:      int64(len(outsidePayload)),
		SHA256:    "abc123",
		UpdatedAt: "2026-11-20T03:00:00Z",
	})
	if err := os.WriteFile(outsideManifest, rawManifest, 0600); err != nil {
		t.Fatal(err)
	}

	distDir := filepath.Join(root, "desktop", "dist")
	if err := os.MkdirAll(distDir, 0755); err != nil {
		t.Fatal(err)
	}

	// 1. Symlinked binary inside dist -> rejected on both latest and download.
	if err := os.WriteFile(filepath.Join(distDir, "manifest.json"), rawManifest, 0600); err != nil {
		t.Fatal(err)
	}
	binLink := filepath.Join(distDir, "agent-hub-desktop.exe")
	if err := os.Symlink(outsideExe, binLink); err != nil {
		t.Fatal(err)
	}
	if w := req(h, "GET", "/api/desktop/latest", nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"available":false`) {
		t.Fatalf("symlink binary latest got %d %s", w.Code, w.Body.String())
	}
	if w := req(h, "GET", "/api/desktop/download", nil); w.Code != http.StatusNotFound {
		t.Fatalf("symlink binary download got %d", w.Code)
	}

	// 2. Real binary + symlinked manifest -> rejected on both latest and download.
	_ = os.Remove(binLink)
	_ = os.Remove(filepath.Join(distDir, "manifest.json"))
	if err := os.WriteFile(binLink, outsidePayload, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideManifest, filepath.Join(distDir, "manifest.json")); err != nil {
		t.Fatal(err)
	}
	if w := req(h, "GET", "/api/desktop/latest", nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"available":false`) {
		t.Fatalf("symlink manifest latest got %d %s", w.Code, w.Body.String())
	}
	if w := req(h, "GET", "/api/desktop/download", nil); w.Code != http.StatusNotFound {
		t.Fatalf("symlink manifest download got %d", w.Code)
	}

	// 3. Symlinked desktop/dist escaping root -> rejected on both latest and download.
	outsideDist := filepath.Join(outsideDir, "dist")
	if err := os.MkdirAll(outsideDist, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(outsideDist, "manifest.json"), rawManifest, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(outsideDist, "agent-hub-desktop.exe"), outsidePayload, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.RemoveAll(distDir); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outsideDist, distDir); err != nil {
		t.Fatal(err)
	}
	if w := req(h, "GET", "/api/desktop/latest", nil); w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"available":false`) {
		t.Fatalf("symlink distDir latest got %d %s", w.Code, w.Body.String())
	}
	if w := req(h, "GET", "/api/desktop/download", nil); w.Code != http.StatusNotFound {
		t.Fatalf("symlink distDir download got %d", w.Code)
	}

	if backendCalled {
		t.Fatal("backend should never be called for symlink desktop release tests")
	}
}
