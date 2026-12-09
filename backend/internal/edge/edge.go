package edge

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

type Config struct {
	Root           string
	AllowedHosts   []string
	AllowedOrigins []string
	LoopbackPort   int
	Backend        http.Handler
}

var static = map[string]struct{ file, mime string }{
	"/":                          {"index.html", "text/html; charset=utf-8"},
	"/manifest.webmanifest":      {"manifest.webmanifest", "application/manifest+json"},
	"/sw.js":                     {"sw.js", "application/javascript; charset=utf-8"},
	"/icon.svg":                  {"icon.svg", "image/svg+xml"},
	"/icon-192.png":              {"icon-192.png", "image/png"},
	"/icon-512.png":              {"icon-512.png", "image/png"},
	"/badge-96.png":              {"badge-96.png", "image/png"},
	"/app.js":                    {"app.js", "application/javascript; charset=utf-8"},
	"/app.css":                   {"app.css", "text/css; charset=utf-8"},
	"/activity-ui.js":            {"activity-ui.js", "application/javascript; charset=utf-8"},
	"/activity-ui.css":           {"activity-ui.css", "text/css; charset=utf-8"},
	"/usage-ui.js":               {"usage-ui.js", "application/javascript; charset=utf-8"},
	"/usage-ui.css":              {"usage-ui.css", "text/css; charset=utf-8"},
	"/inbox-ui.js":               {"inbox-ui.js", "application/javascript; charset=utf-8"},
	"/inbox-ui.css":              {"inbox-ui.css", "text/css; charset=utf-8"},
	"/polish.css":                {"polish.css", "text/css; charset=utf-8"},
	"/file-viewer.css":           {"file-viewer.css", "text/css; charset=utf-8"},
	"/file-viewer.js":            {"file-viewer.js", "application/javascript; charset=utf-8"},
	"/shell-ui.js":               {"shell-ui.js", "application/javascript; charset=utf-8"},
	"/vendor/xterm/xterm.js":     {"vendor/xterm/xterm.js", "application/javascript; charset=utf-8"},
	"/vendor/xterm/addon-fit.js": {"vendor/xterm/addon-fit.js", "application/javascript; charset=utf-8"},
	"/vendor/xterm/xterm.css":    {"vendor/xterm/xterm.css", "text/css; charset=utf-8"},
	"/icons/codex.svg":           {"icons/codex.svg", "image/svg+xml"},
	"/icons/agy.svg":             {"icons/agy.svg", "image/svg+xml"},
	"/icons/cmd.svg":             {"icons/cmd.svg", "image/svg+xml"},
	"/icons/claude.svg":          {"icons/claude.svg", "image/svg+xml"},
}

const (
	maxStaticCacheEntries = 32
	maxStaticCacheBytes   = 16 << 20
	maxStaticCacheFile    = 4 << 20
)

type cacheEntry struct {
	modTime int64
	size    int64
	raw     []byte
	packed  []byte
	hasPack bool
}

type edgeHandler struct {
	root       string
	allowed    map[string]bool
	origins    map[string]bool
	backend    http.Handler
	mu         sync.Mutex
	packed     map[string]cacheEntry
	cacheBytes int64
}

func New(cfg Config) (http.Handler, error) {
	if cfg.Root == "" || cfg.Backend == nil || len(cfg.AllowedHosts) == 0 {
		return nil, fmt.Errorf("edge requires Root, AllowedHosts, and Backend")
	}
	root, err := filepath.Abs(cfg.Root)
	if err != nil {
		return nil, fmt.Errorf("resolve static root: %w", err)
	}
	info, err := os.Stat(root)
	if err != nil || !info.IsDir() {
		return nil, fmt.Errorf("static root is not a directory: %s", root)
	}
	allowed := make(map[string]bool, len(cfg.AllowedHosts))
	for _, host := range cfg.AllowedHosts {
		host = strings.ToLower(strings.TrimSpace(host))
		if host == "" {
			continue
		}
		if net.ParseIP(host) == nil && strings.ContainsAny(host, "/:@?#") {
			return nil, fmt.Errorf("invalid allowed host %q", host)
		}
		allowed[host] = true
	}
	if len(allowed) == 0 {
		return nil, fmt.Errorf("edge requires an allowed host")
	}
	origins := make(map[string]bool, len(cfg.AllowedOrigins)+len(allowed))
	for _, origin := range cfg.AllowedOrigins {
		if strings.TrimSpace(origin) == "" {
			continue
		}
		canonical, err := canonicalOrigin(origin, true)
		if err != nil {
			return nil, fmt.Errorf("invalid allowed origin %q: %w", origin, err)
		}
		origins[canonical] = true
	}
	if cfg.LoopbackPort < 0 || cfg.LoopbackPort > 65535 {
		return nil, fmt.Errorf("invalid loopback origin port")
	}
	if cfg.LoopbackPort > 0 {
		for host := range allowed {
			if host == "localhost" || net.ParseIP(host) != nil && net.ParseIP(host).IsLoopback() {
				hostPort := net.JoinHostPort(host, strconv.Itoa(cfg.LoopbackPort))
				origins["http://"+hostPort] = true
			}
		}
	}
	return &edgeHandler{root: root, allowed: allowed, origins: origins, backend: cfg.Backend, packed: make(map[string]cacheEntry)}, nil
}

func (h *edgeHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	setSecurityHeaders(w.Header())
	path := r.URL.Path
	_, isStatic := static[path]
	if !h.trusted(r, isStatic) {
		w.Header().Set("Connection", "close")
		jsonError(w, `{"error":"Untrusted host or origin"}`, http.StatusForbidden)
		return
	}
	if r.Method == http.MethodGet && isStatic {
		h.serveStatic(w, r, path)
		return
	}
	if path == "/api/desktop/latest" || path == "/api/desktop/download" {
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", http.MethodGet)
			jsonError(w, `{"error":"Method not allowed"}`, http.StatusMethodNotAllowed)
			return
		}
		if path == "/api/desktop/latest" {
			h.serveDesktopLatest(w)
		} else {
			h.serveDesktopDownload(w, r)
		}
		return
	}
	// Python collapses leading //; forward only the public API namespace.
	if !strings.HasPrefix(path, "/api/") {
		jsonError(w, `{"error":"Not found"}`, http.StatusNotFound)
		return
	}
	if r.Method == http.MethodPost {
		controller := http.NewResponseController(w)
		_ = controller.SetReadDeadline(time.Now().Add(15 * time.Second))
		defer func() { _ = controller.SetReadDeadline(time.Time{}) }()
		if mediaType := strings.ToLower(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0])); mediaType != "application/json" {
			w.Header().Set("Connection", "close")
			jsonError(w, `{"error":"JSON requests required"}`, http.StatusUnsupportedMediaType)
			return
		}
		if len(r.TransferEncoding) != 0 {
			w.Header().Set("Connection", "close")
			jsonError(w, `{"error":"Ambiguous request framing"}`, http.StatusBadRequest)
			return
		}
		limit := int64(256 * 1024)
		if path == "/api/transcribe" {
			limit = 25 * 1024 * 1024
		} else if path == "/api/uploads" {
			limit = 12 * 1024 * 1024
		} else if path == "/api/files" || isConversationFilePath(path) {
			limit = 2 * 1024 * 1024
		}
		if r.ContentLength > limit {
			w.Header().Set("Connection", "close")
			jsonError(w, `{"error":"Request too large"}`, http.StatusRequestEntityTooLarge)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, limit)
	}
	h.backend.ServeHTTP(&securityWriter{ResponseWriter: w}, r)
}

func isConversationFilePath(path string) bool {
	if !strings.HasPrefix(path, "/api/conversations/") || !strings.HasSuffix(path, "/file") {
		return false
	}
	trimmed := strings.Trim(path, "/")
	parts := strings.Split(trimmed, "/")
	return len(parts) == 4 && parts[0] == "api" && parts[1] == "conversations" && parts[2] != "" && parts[3] == "file"
}

func jsonError(w http.ResponseWriter, body string, status int) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_, _ = io.WriteString(w, body)
}

func (h *edgeHandler) trusted(r *http.Request, isStatic bool) bool {
	host, err := requestHostname(r.Host)
	if err != nil || !h.allowed[host] {
		return false
	}
	origins := r.Header.Values("Origin")
	if len(origins) > 1 {
		return false
	}
	if r.Method == http.MethodGet && isStatic {
		return true
	}
	if len(origins) == 1 {
		canonical, err := canonicalOrigin(origins[0], false)
		return err == nil && h.origins[canonical]
	}
	return !strings.EqualFold(r.Header.Get("Sec-Fetch-Site"), "cross-site")
}

func canonicalOrigin(value string, allowRootPath bool) (string, error) {
	u, err := url.Parse(value)
	if err != nil {
		return "", err
	}
	scheme := strings.ToLower(u.Scheme)
	if (scheme != "http" && scheme != "https") || u.Opaque != "" || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || strings.HasSuffix(u.Host, ":") {
		return "", fmt.Errorf("expected an HTTP origin")
	}
	if u.Path != "" && !(allowRootPath && u.Path == "/") {
		return "", fmt.Errorf("origin must not have a path")
	}
	host := strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
	if host == "" {
		return "", fmt.Errorf("origin host is empty")
	}
	port := u.Port()
	if port != "" {
		n, err := strconv.Atoi(port)
		if err != nil || n < 1 || n > 65535 {
			return "", fmt.Errorf("invalid origin port")
		}
		if scheme == "http" && n == 80 || scheme == "https" && n == 443 {
			port = ""
		}
	}
	if strings.Contains(host, ":") {
		host = "[" + host + "]"
	}
	if port != "" {
		host += ":" + port
	}
	return scheme + "://" + host, nil
}

func requestHostname(hostport string) (string, error) {
	u, err := url.Parse("//" + hostport)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" || strings.HasSuffix(u.Host, ":") {
		return "", fmt.Errorf("invalid host")
	}
	if rawPort := u.Port(); rawPort != "" {
		port, err := strconv.Atoi(rawPort)
		if err != nil || port < 1 || port > 65535 {
			return "", fmt.Errorf("invalid host port")
		}
	}
	return strings.ToLower(u.Hostname()), nil
}

func setSecurityHeaders(header http.Header) {
	header.Set("X-Content-Type-Options", "nosniff")
	header.Set("Referrer-Policy", "no-referrer")
	header.Set("X-Frame-Options", "DENY")
	header.Set("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")
}

type securityWriter struct{ http.ResponseWriter }

func (w *securityWriter) WriteHeader(code int) {
	setSecurityHeaders(w.Header())
	w.ResponseWriter.WriteHeader(code)
}

func (w *securityWriter) Write(p []byte) (int, error) {
	setSecurityHeaders(w.Header())
	return w.ResponseWriter.Write(p)
}

func (w *securityWriter) Flush() {
	if f, ok := w.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}

func (w *securityWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *securityWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	h, ok := w.ResponseWriter.(http.Hijacker)
	if !ok {
		return nil, nil, fmt.Errorf("response writer does not support hijacking")
	}
	return h.Hijack()
}

func (h *edgeHandler) serveStatic(w http.ResponseWriter, r *http.Request, path string) {
	entry := static[path]
	filename := filepath.Join(h.root, filepath.FromSlash(entry.file))
	info, err := os.Stat(filename)
	if err != nil || info.IsDir() {
		http.NotFound(w, r)
		return
	}
	modTime, size := info.ModTime().UnixNano(), info.Size()
	etag := fmt.Sprintf(`"%x-%x"`, modTime, size)
	setSecurityHeaders(w.Header())
	w.Header().Set("ETag", etag)
	w.Header().Set("Cache-Control", "no-cache")
	mayCompress := compressible(entry.mime) && size >= 600
	if mayCompress {
		w.Header().Add("Vary", "Accept-Encoding")
	}
	if ifNoneMatch(r.Header.Get("If-None-Match"), etag) {
		w.WriteHeader(http.StatusNotModified)
		return
	}

	cached, hit := h.getStaticCache(filename, modTime, size)
	var raw []byte
	if hit {
		raw = cached.raw
	} else {
		var readErr error
		raw, readErr = os.ReadFile(filename)
		if readErr != nil {
			http.NotFound(w, r)
			return
		}
	}

	payload := raw
	wantGzip := mayCompress && len(raw) >= 600 && acceptsGzip(r.Header.Get("Accept-Encoding"))
	if wantGzip {
		if hit && cached.hasPack {
			if len(cached.packed) > 0 && len(cached.packed) < len(raw) {
				payload = cached.packed
				w.Header().Set("Content-Encoding", "gzip")
			}
		} else {
			packed, ok := gzipCompress(raw)
			if ok && len(packed) < len(raw) {
				payload = packed
				w.Header().Set("Content-Encoding", "gzip")
			} else {
				packed = nil
			}
			if int64(len(raw)) == size {
				h.putStaticCache(filename, cacheEntry{
					modTime: modTime,
					size:    size,
					raw:     raw,
					packed:  packed,
					hasPack: true,
				})
			}
		}
	} else if !hit && int64(len(raw)) == size {
		h.putStaticCache(filename, cacheEntry{
			modTime: modTime,
			size:    size,
			raw:     raw,
		})
	}

	w.Header().Set("Content-Type", entry.mime)
	w.Header().Set("Content-Length", strconv.Itoa(len(payload)))
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(payload)
}

func (h *edgeHandler) getStaticCache(filename string, modTime, size int64) (cacheEntry, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	entry, ok := h.packed[filename]
	if !ok || entry.modTime != modTime || entry.size != size {
		return cacheEntry{}, false
	}
	return entry, true
}

func (h *edgeHandler) putStaticCache(filename string, entry cacheEntry) {
	entrySize := int64(len(entry.raw) + len(entry.packed))
	if entrySize > maxStaticCacheFile {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if old, ok := h.packed[filename]; ok {
		h.cacheBytes -= int64(len(old.raw) + len(old.packed))
		delete(h.packed, filename)
	}
	if len(h.packed) >= maxStaticCacheEntries || h.cacheBytes+entrySize > maxStaticCacheBytes {
		h.packed = make(map[string]cacheEntry)
		h.cacheBytes = 0
	}
	h.packed[filename] = entry
	h.cacheBytes += entrySize
}

func gzipCompress(data []byte) ([]byte, bool) {
	var buf bytes.Buffer
	zw, err := gzip.NewWriterLevel(&buf, gzip.DefaultCompression)
	if err != nil {
		return nil, false
	}
	if _, err = zw.Write(data); err != nil || zw.Close() != nil {
		return nil, false
	}
	return append([]byte(nil), buf.Bytes()...), true
}

func ifNoneMatch(headerVal, etag string) bool {
	if strings.TrimSpace(headerVal) == "" {
		return false
	}
	target := strings.TrimPrefix(etag, "W/")
	for _, part := range strings.Split(headerVal, ",") {
		candidate := strings.TrimSpace(part)
		if candidate == "*" {
			return true
		}
		if strings.TrimPrefix(candidate, "W/") == target {
			return true
		}
	}
	return false
}

func compressible(mime string) bool {
	for _, prefix := range []string{"text/", "application/json", "application/javascript", "application/manifest+json", "image/svg+xml"} {
		if strings.HasPrefix(mime, prefix) {
			return true
		}
	}
	return false
}

func acceptsGzip(value string) bool {
	for _, encoding := range strings.Split(value, ",") {
		parts := strings.Split(strings.TrimSpace(encoding), ";")
		if !strings.EqualFold(strings.TrimSpace(parts[0]), "gzip") {
			continue
		}
		for _, param := range parts[1:] {
			kv := strings.SplitN(strings.TrimSpace(param), "=", 2)
			if len(kv) == 2 && strings.EqualFold(kv[0], "q") {
				quality, err := strconv.ParseFloat(kv[1], 64)
				return err == nil && quality > 0
			}
		}
		return true
	}
	return false
}

type desktopManifest struct {
	Version   string `json:"version"`
	Filename  string `json:"filename"`
	Size      int64  `json:"size"`
	SHA256    string `json:"sha256"`
	UpdatedAt string `json:"updated_at"`
}

type desktopLatestResponse struct {
	Available bool   `json:"available"`
	Version   string `json:"version,omitempty"`
	Filename  string `json:"filename,omitempty"`
	Size      int64  `json:"size,omitempty"`
	SHA256    string `json:"sha256,omitempty"`
	UpdatedAt string `json:"updated_at,omitempty"`
}

func isSafeDesktopFilename(name string) bool {
	if name == "" || name == "." || name == ".." || strings.ContainsAny(name, `/\`) {
		return false
	}
	return filepath.Base(name) == name && filepath.Clean(name) == name
}

func (h *edgeHandler) readDesktopRelease() (desktopManifest, string, bool) {
	resolvedRoot, err := filepath.EvalSymlinks(h.root)
	if err != nil {
		return desktopManifest{}, "", false
	}
	distDir := filepath.Join(h.root, "desktop", "dist")
	resolvedDist, err := filepath.EvalSymlinks(distDir)
	if err != nil {
		return desktopManifest{}, "", false
	}
	relDist, err := filepath.Rel(resolvedRoot, resolvedDist)
	if err != nil || relDist == "." || relDist == ".." || strings.HasPrefix(relDist, ".."+string(filepath.Separator)) || filepath.IsAbs(relDist) {
		return desktopManifest{}, "", false
	}

	manifestPath := filepath.Join(resolvedDist, "manifest.json")
	manifestInfo, err := os.Lstat(manifestPath)
	if err != nil || manifestInfo.Mode()&os.ModeSymlink != 0 || !manifestInfo.Mode().IsRegular() {
		return desktopManifest{}, "", false
	}
	manifestBytes, err := os.ReadFile(manifestPath)
	if err != nil {
		return desktopManifest{}, "", false
	}
	var manifest desktopManifest
	if err := json.Unmarshal(manifestBytes, &manifest); err != nil {
		return desktopManifest{}, "", false
	}
	if !isSafeDesktopFilename(manifest.Filename) || manifest.Size <= 0 {
		return desktopManifest{}, "", false
	}
	binaryPath := filepath.Join(resolvedDist, manifest.Filename)
	rel, err := filepath.Rel(resolvedDist, binaryPath)
	if err != nil || rel != manifest.Filename {
		return desktopManifest{}, "", false
	}
	info, err := os.Lstat(binaryPath)
	if err != nil || info.Mode()&os.ModeSymlink != 0 || !info.Mode().IsRegular() || info.Size() != manifest.Size {
		return desktopManifest{}, "", false
	}
	return manifest, binaryPath, true
}

func (h *edgeHandler) serveDesktopLatest(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	manifest, _, ok := h.readDesktopRelease()
	if !ok {
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, `{"available":false}`)
		return
	}
	payload, err := json.Marshal(desktopLatestResponse{
		Available: true,
		Version:   manifest.Version,
		Filename:  manifest.Filename,
		Size:      manifest.Size,
		SHA256:    manifest.SHA256,
		UpdatedAt: manifest.UpdatedAt,
	})
	if err != nil {
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, `{"available":false}`)
		return
	}
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(payload)
}

func (h *edgeHandler) serveDesktopDownload(w http.ResponseWriter, r *http.Request) {
	manifest, binaryPath, ok := h.readDesktopRelease()
	if !ok {
		w.Header().Set("Cache-Control", "no-store")
		jsonError(w, `{"error":"Desktop build not available"}`, http.StatusNotFound)
		return
	}
	lstat, err := os.Lstat(binaryPath)
	if err != nil || lstat.Mode()&os.ModeSymlink != 0 || !lstat.Mode().IsRegular() {
		w.Header().Set("Cache-Control", "no-store")
		jsonError(w, `{"error":"Desktop build not available"}`, http.StatusNotFound)
		return
	}
	f, err := os.Open(binaryPath)
	if err != nil {
		w.Header().Set("Cache-Control", "no-store")
		jsonError(w, `{"error":"Desktop build not available"}`, http.StatusNotFound)
		return
	}
	defer f.Close()
	stat, err := f.Stat()
	if err != nil || !os.SameFile(lstat, stat) || stat.IsDir() || !stat.Mode().IsRegular() || stat.Size() != manifest.Size {
		w.Header().Set("Cache-Control", "no-store")
		jsonError(w, `{"error":"Desktop build not available"}`, http.StatusNotFound)
		return
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", `attachment; filename="agent-hub-desktop.exe"`)
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	http.ServeContent(w, r, manifest.Filename, stat.ModTime(), f)
}
