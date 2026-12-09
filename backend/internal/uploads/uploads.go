// Package uploads stores and serves project-scoped image attachments.
package uploads

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	maxImageBytes = 8 << 20
	maxBodyBytes  = 12 << 20
	maxTargetSize = 4096
)

var filenamePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,140}$`)
var slugPattern = regexp.MustCompile(`[^a-z0-9]+`)

var suffixMIME = map[string]string{
	".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
	".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp", ".tiff": "image/tiff",
}

type Handler struct{ client *http.Client }

func New(client *http.Client) *Handler {
	if client == nil {
		client = http.DefaultClient
	}
	return &Handler{client: client}
}

func Matches(r *http.Request) bool {
	if r == nil || r.URL == nil {
		return false
	}
	if r.Method == http.MethodPost && r.URL.Path == "/api/uploads" {
		return true
	}
	parts := strings.Split(strings.Trim(r.URL.EscapedPath(), "/"), "/")
	return r.Method == http.MethodGet && len(parts) == 4 && parts[0] == "api" && parts[1] == "uploads" && parts[2] != "" && parts[3] != ""
}

func (h *Handler) Matches(r *http.Request) bool { return Matches(r) }

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if !Matches(r) {
		http.NotFound(w, r)
		return
	}
	if r.Method == http.MethodPost {
		h.upload(w, r)
		return
	}
	parts := strings.Split(strings.Trim(r.URL.EscapedPath(), "/"), "/")
	projectID, err := url.PathUnescape(parts[2])
	if err != nil || projectID == "" {
		writeError(w, http.StatusNotFound, "Not found")
		return
	}
	filename, err := url.PathUnescape(parts[3])
	if err != nil {
		writeError(w, http.StatusNotFound, "Image not found")
		return
	}
	root, status, err := h.projectRoot(r.Context(), projectID)
	if err != nil {
		writeError(w, status, "Image not found")
		return
	}
	defer root.Close()
	file, mime, err := openImage(root, filename)
	if err != nil {
		writeError(w, http.StatusNotFound, "Image not found")
		return
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		writeError(w, http.StatusNotFound, "Image not found")
		return
	}
	w.Header().Set("Content-Type", mime)
	w.Header().Set("Content-Length", strconv.FormatInt(info.Size(), 10))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	_, _ = io.Copy(w, file)
}

func (h *Handler) upload(w http.ResponseWriter, r *http.Request) {
	if mediaType := strings.ToLower(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0])); mediaType != "application/json" {
		writeError(w, http.StatusUnsupportedMediaType, "JSON requests required")
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, maxBodyBytes+1))
	if err != nil || len(body) > maxBodyBytes {
		writeError(w, http.StatusRequestEntityTooLarge, "Request too large")
		return
	}
	body = bytes.TrimSpace(body)
	if len(body) == 0 || body[0] != '{' {
		writeError(w, http.StatusBadRequest, "JSON object required")
		return
	}
	var input struct {
		ProjectID string `json:"projectId"`
		Name      string `json:"name"`
		Data      string `json:"data"`
	}
	if err := json.Unmarshal(body, &input); err != nil {
		writeError(w, http.StatusBadRequest, "Invalid JSON")
		return
	}
	if input.ProjectID == "" {
		writeError(w, http.StatusBadRequest, "A project is required")
		return
	}
	encoded := input.Data
	if comma := strings.IndexByte(encoded, ','); comma >= 0 {
		encoded = encoded[comma+1:]
	}
	data, err := base64.StdEncoding.Strict().DecodeString(encoded)
	if err != nil {
		writeError(w, http.StatusBadRequest, "Invalid base64 image data")
		return
	}
	if len(data) == 0 {
		writeError(w, http.StatusBadRequest, "The image is empty")
		return
	}
	if len(data) > maxImageBytes {
		writeError(w, http.StatusBadRequest, "The image is larger than 8 MB")
		return
	}
	suffix := sniffSuffix(data)
	if suffix == "" {
		writeError(w, http.StatusBadRequest, "Only PNG, JPEG, GIF, WebP, BMP and TIFF images are supported")
		return
	}
	root, status, err := h.projectRoot(r.Context(), input.ProjectID)
	if err != nil {
		if status >= 500 {
			writeError(w, status, "Project is not available")
		} else {
			writeError(w, http.StatusBadRequest, "Project is not available")
		}
		return
	}
	defer root.Close()
	stored, err := store(root, input.ProjectID, input.Name, data, suffix)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "Image could not be stored")
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusCreated)
	_ = json.NewEncoder(w).Encode(stored)
}

type storedImage struct {
	Name  string `json:"name"`
	Path  string `json:"path"`
	URL   string `json:"url"`
	MIME  string `json:"mime"`
	Bytes int    `json:"bytes"`
}

func (h *Handler) projectRoot(parent context.Context, id string) (*os.Root, int, error) {
	ctx, cancel := context.WithTimeout(parent, 3*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost/internal/projects/"+url.PathEscape(id)+"/directory", nil)
	if err != nil {
		return nil, http.StatusBadGateway, err
	}
	req.Host = "localhost"
	resp, err := h.client.Do(req)
	if err != nil {
		return nil, http.StatusBadGateway, err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		status := resp.StatusCode
		if status < 400 || status > 599 {
			status = http.StatusBadGateway
		}
		return nil, status, errors.New("project directory lookup failed")
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxTargetSize+1))
	if err != nil || len(data) > maxTargetSize {
		return nil, http.StatusBadGateway, errors.New("invalid project directory response")
	}
	var target struct {
		Path json.RawMessage `json:"path"`
	}
	if err := json.Unmarshal(data, &target); err != nil || hasUnpairedSurrogate(target.Path) {
		return nil, http.StatusBadGateway, errors.New("invalid project directory response")
	}
	var projectPath string
	if err := json.Unmarshal(target.Path, &projectPath); err != nil || !filepath.IsAbs(projectPath) {
		return nil, http.StatusBadGateway, errors.New("invalid project directory response")
	}
	root, err := os.OpenRoot(projectPath)
	if err != nil {
		return nil, http.StatusBadGateway, fmt.Errorf("open registered project: %w", err)
	}
	info, err := root.Stat(".")
	if err != nil || !info.IsDir() {
		root.Close()
		return nil, http.StatusBadGateway, errors.New("registered project is not a directory")
	}
	return root, 0, nil
}

func hasUnpairedSurrogate(raw json.RawMessage) bool {
	if len(raw) < 2 || raw[0] != '"' {
		return false
	}
	for i := 1; i < len(raw)-1; i++ {
		if raw[i] != '\\' {
			continue
		}
		i++
		if raw[i] != 'u' || i+4 >= len(raw) {
			continue
		}
		value, err := strconv.ParseUint(string(raw[i+1:i+5]), 16, 16)
		if err != nil {
			continue
		}
		if value >= 0xDC00 && value <= 0xDFFF {
			return true
		}
		if value >= 0xD800 && value <= 0xDBFF {
			if i+10 >= len(raw) || raw[i+5] != '\\' || raw[i+6] != 'u' {
				return true
			}
			low, err := strconv.ParseUint(string(raw[i+7:i+11]), 16, 16)
			if err != nil || low < 0xDC00 || low > 0xDFFF {
				return true
			}
			i += 10
		}
	}
	return false
}

func store(project *os.Root, projectID, name string, data []byte, suffix string) (storedImage, error) {
	if err := project.MkdirAll("assets/upload", 0755); err != nil {
		return storedImage{}, err
	}
	directory, err := project.OpenRoot("assets/upload")
	if err != nil {
		return storedImage{}, err
	}
	defer directory.Close()
	var nonce [3]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return storedImage{}, err
	}
	stamp := time.Now().UTC().Format("20060102-150405")
	filename := stamp + "-" + hex.EncodeToString(nonce[:]) + "-" + slug(name) + suffix
	temporary := "." + filename + ".tmp"
	file, err := directory.OpenFile(temporary, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return storedImage{}, err
	}
	if _, err = file.Write(data); err != nil {
		file.Close()
		directory.Remove(temporary)
		return storedImage{}, err
	}
	if err = file.Close(); err != nil {
		directory.Remove(temporary)
		return storedImage{}, err
	}
	if err = directory.Rename(temporary, filename); err != nil {
		directory.Remove(temporary)
		return storedImage{}, err
	}
	return storedImage{
		Name: filename, Path: "assets/upload/" + filename,
		URL:  "/api/uploads/" + url.PathEscape(projectID) + "/" + filename,
		MIME: suffixMIME[suffix], Bytes: len(data),
	}, nil
}

func openImage(project *os.Root, filename string) (*os.File, string, error) {
	if !filenamePattern.MatchString(filename) {
		return nil, "", os.ErrNotExist
	}
	mime := suffixMIME[strings.ToLower(filepath.Ext(filename))]
	if mime == "" {
		return nil, "", os.ErrNotExist
	}
	directory, err := project.OpenRoot("assets/upload")
	if err != nil {
		return nil, "", err
	}
	defer directory.Close()
	before, err := directory.Lstat(filename)
	if err != nil || !before.Mode().IsRegular() {
		return nil, "", os.ErrNotExist
	}
	file, err := directory.Open(filename)
	if err != nil {
		return nil, "", err
	}
	after, err := file.Stat()
	if err != nil || !after.Mode().IsRegular() || !os.SameFile(before, after) {
		file.Close()
		return nil, "", os.ErrNotExist
	}
	return file, mime, nil
}

func sniffSuffix(data []byte) string {
	switch {
	case bytes.HasPrefix(data, []byte("\x89PNG\r\n\x1a\n")):
		return ".png"
	case bytes.HasPrefix(data, []byte{0xff, 0xd8, 0xff}):
		return ".jpg"
	case bytes.HasPrefix(data, []byte("GIF87a")), bytes.HasPrefix(data, []byte("GIF89a")):
		return ".gif"
	case len(data) >= 12 && string(data[:4]) == "RIFF" && string(data[8:12]) == "WEBP":
		return ".webp"
	case bytes.HasPrefix(data, []byte("BM")):
		return ".bmp"
	case bytes.HasPrefix(data, []byte{'I', 'I', '*', 0}), bytes.HasPrefix(data, []byte{'M', 'M', 0, '*'}):
		return ".tiff"
	default:
		return ""
	}
}

func slug(name string) string {
	base := filepath.Base(name)
	if dot := strings.LastIndexByte(base, '.'); dot > 0 {
		base = base[:dot]
	}
	value := strings.Trim(slugPattern.ReplaceAllString(strings.ToLower(base), "-"), "-")
	if len(value) > 40 {
		value = value[:40]
	}
	value = strings.Trim(value, "-")
	if value == "" {
		return "image"
	}
	return value
}

func writeError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": message})
}
