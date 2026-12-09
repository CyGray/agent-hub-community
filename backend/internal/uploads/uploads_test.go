package uploads

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func clientFor(t *testing.T, project string) *http.Client {
	t.Helper()
	return &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if r.Method != http.MethodGet || r.URL.Host != "localhost" || r.Host != "localhost" || r.URL.Path != "/internal/projects/proj-1/directory" {
			t.Fatalf("unexpected private request: %s host=%s", r.URL, r.Host)
		}
		body, _ := json.Marshal(map[string]string{"path": project})
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(string(body))), Header: make(http.Header)}, nil
	})}
}

func png() []byte { return []byte("\x89PNG\r\n\x1a\nfixture") }

func TestSniffSuffixSupportedFormats(t *testing.T) {
	for _, tc := range []struct {
		data   []byte
		suffix string
	}{
		{[]byte("\x89PNG\r\n\x1a\nrest"), ".png"},
		{[]byte{0xff, 0xd8, 0xff, 0xe0}, ".jpg"},
		{[]byte("GIF87a"), ".gif"},
		{[]byte("GIF89a"), ".gif"},
		{[]byte("RIFFxxxxWEBP"), ".webp"},
		{[]byte("BM"), ".bmp"},
		{[]byte{'I', 'I', '*', 0}, ".tiff"},
		{[]byte{'M', 'M', 0, '*'}, ".tiff"},
	} {
		if got := sniffSuffix(tc.data); got != tc.suffix {
			t.Errorf("sniffSuffix(%q)=%q, want %q", tc.data, got, tc.suffix)
		}
	}
	for _, data := range [][]byte{nil, []byte("<html>"), []byte("RIFFxxxxAVI ")} {
		if got := sniffSuffix(data); got != "" {
			t.Errorf("sniffSuffix(%q)=%q, want unsupported", data, got)
		}
	}
}

func TestMatchesUploadAndImageRoutes(t *testing.T) {
	for _, tc := range []struct {
		method, path string
		want         bool
	}{
		{http.MethodPost, "/api/uploads", true},
		{http.MethodGet, "/api/uploads/proj-1/photo.png", true},
		{http.MethodPut, "/api/uploads", false},
		{http.MethodGet, "/api/uploads/proj-1", false},
		{http.MethodGet, "/api/uploads/proj-1/photo.png/extra", false},
	} {
		if got := Matches(httptest.NewRequest(tc.method, tc.path, nil)); got != tc.want {
			t.Errorf("Matches(%s %s)=%v, want %v", tc.method, tc.path, got, tc.want)
		}
	}
}

func TestSlugMatchesPythonPathStemCases(t *testing.T) {
	for _, tc := range []struct{ name, want string }{
		{"../../etc/passwd", "passwd"},
		{"My Photo (1).PNG", "my-photo-1"},
		{".png", "png"},
		{".profile", "profile"},
		{".foo.bar", "foo"},
		{"", "image"},
		{strings.Repeat("a", 400), strings.Repeat("a", 40)},
	} {
		if got := slug(tc.name); got != tc.want {
			t.Errorf("slug(%q)=%q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestUploadStoresPrivateFileAndReturnsContract(t *testing.T) {
	project := t.TempDir()
	h := New(clientFor(t, project))
	body, _ := json.Marshal(map[string]string{"projectId": "proj-1", "name": "My Photo.PNG", "mime": "text/html", "data": "data:image/png;base64," + base64.StdEncoding.EncodeToString(png())})
	r := httptest.NewRequest(http.MethodPost, "/api/uploads", strings.NewReader(string(body)))
	r.Header.Set("Content-Type", "application/json; charset=utf-8")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusCreated {
		t.Fatalf("status=%d body=%s", w.Code, w.Body)
	}
	var got storedImage
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got.Path != "assets/upload/"+got.Name || got.URL != "/api/uploads/proj-1/"+got.Name || got.MIME != "image/png" || got.Bytes != len(png()) || !strings.Contains(got.Name, "my-photo") || w.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("unexpected response: %+v", got)
	}
	path := filepath.Join(project, filepath.FromSlash(got.Path))
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("stored file mode/stat: info=%v err=%v", info, err)
	}
	if data, err := os.ReadFile(path); err != nil || string(data) != string(png()) {
		t.Fatalf("stored bytes=%q err=%v", data, err)
	}
	entries, err := os.ReadDir(filepath.Dir(path))
	if err != nil || len(entries) != 1 || entries[0].Name() != got.Name {
		t.Fatalf("upload directory contains partial files: entries=%v err=%v", entries, err)
	}
}

func TestUploadRejectsBadJSONContentTypeAndImageLimits(t *testing.T) {
	project := t.TempDir()
	h := New(clientFor(t, project))
	for _, tc := range []struct {
		contentType, body string
		status            int
	}{
		{"text/plain", `{}`, http.StatusUnsupportedMediaType},
		{"application/json", `[]`, http.StatusBadRequest},
		{"application/json", `{"data":`, http.StatusBadRequest},
		{"application/json", `{"projectId":"proj-1","data":""}`, http.StatusBadRequest},
		{"application/json", `{"projectId":"proj-1","data":"not base64"}`, http.StatusBadRequest},
	} {
		r := httptest.NewRequest(http.MethodPost, "/api/uploads", strings.NewReader(tc.body))
		r.Header.Set("Content-Type", tc.contentType)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != tc.status {
			t.Errorf("request %q: status=%d, want %d", tc.body, w.Code, tc.status)
		}
	}
	largeImage := append(png(), make([]byte, maxImageBytes)...)
	body, _ := json.Marshal(map[string]string{"projectId": "proj-1", "data": base64.StdEncoding.EncodeToString(largeImage)})
	r := httptest.NewRequest(http.MethodPost, "/api/uploads", strings.NewReader(string(body)))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusBadRequest || strings.Contains(w.Body.String(), "project") {
		t.Fatalf("oversized image status=%d body=%s", w.Code, w.Body)
	}
	if _, err := os.Stat(filepath.Join(project, "assets/upload")); !os.IsNotExist(err) {
		t.Fatalf("rejected uploads created directory: err=%v", err)
	}
}

func TestUploadRejectsOversizedJSONBody(t *testing.T) {
	h := New(nil)
	r := httptest.NewRequest(http.MethodPost, "/api/uploads", strings.NewReader(strings.Repeat("x", maxBodyBytes+1)))
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status=%d body=%s", w.Code, w.Body)
	}
}

func TestProjectRootRejectsUnpairedSurrogatePath(t *testing.T) {
	parent := t.TempDir()
	if err := os.Mkdir(filepath.Join(parent, "�"), 0755); err != nil {
		t.Fatal(err)
	}
	parentJSON, _ := json.Marshal(parent)
	body := `{"path":` + string(parentJSON[:len(parentJSON)-1]) + `/\udcff"}`
	h := New(&http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/internal/projects/proj-1/directory" || r.Host != "localhost" {
			t.Fatalf("unexpected private request: %s host=%s", r.URL, r.Host)
		}
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body)), Header: make(http.Header)}, nil
	})})
	root, status, err := h.projectRoot(context.Background(), "proj-1")
	if root != nil {
		root.Close()
	}
	if err == nil || status != http.StatusBadGateway {
		t.Fatalf("surrogate path accepted: root=%v status=%d err=%v", root, status, err)
	}
}

func TestServeImageAndRejectUnsafeOrMissingFiles(t *testing.T) {
	project := t.TempDir()
	root, err := os.OpenRoot(project)
	if err != nil {
		t.Fatal(err)
	}
	stored, err := store(root, "proj-1", "photo.png", png(), ".png")
	root.Close()
	if err != nil {
		t.Fatal(err)
	}
	h := New(clientFor(t, project))
	r := httptest.NewRequest(http.MethodGet, stored.URL, nil)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusOK || w.Header().Get("Content-Type") != "image/png" || w.Header().Get("Content-Length") != "15" || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" || w.Body.String() != string(png()) {
		t.Fatalf("serve response: status=%d headers=%v body=%q", w.Code, w.Header(), w.Body)
	}
	for _, path := range []string{"/api/uploads/proj-1/missing.png", "/api/uploads/proj-1/%2e%2e%2fsecret.png", "/api/uploads/proj-1/secret.txt"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
		if w.Code != http.StatusNotFound || w.Header().Get("Cache-Control") != "no-store" {
			t.Errorf("GET %s status=%d cache=%q", path, w.Code, w.Header().Get("Cache-Control"))
		}
	}
}

func TestOpenImageRejectsFileAndDirectorySymlinkEscapes(t *testing.T) {
	base := t.TempDir()
	project := filepath.Join(base, "project")
	outside := filepath.Join(base, "outside")
	if err := os.Mkdir(project, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(outside, 0755); err != nil {
		t.Fatal(err)
	}
	secret := filepath.Join(outside, "secret.png")
	if err := os.WriteFile(secret, png(), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(project, "assets/upload"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(secret, filepath.Join(project, "assets/upload/linked.png")); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(project)
	if err != nil {
		t.Fatal(err)
	}
	if f, _, err := openImage(root, "linked.png"); err == nil {
		f.Close()
		t.Fatal("opened symlinked image")
	}
	root.Close()
	if err := os.RemoveAll(filepath.Join(project, "assets")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(project, "assets")); err != nil {
		t.Fatal(err)
	}
	root, err = os.OpenRoot(project)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store(root, "proj-1", "photo.png", png(), ".png"); err == nil {
		t.Fatal("stored into symlinked upload directory")
	}
	root.Close()
}
