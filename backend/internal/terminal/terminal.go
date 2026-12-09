package terminal

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"syscall"
	"time"

	"github.com/coder/websocket"
	"github.com/creack/pty"
)

const (
	maxInput               = 128 << 10
	maxSnapshot            = 4096
	clientWriteTTL         = 15 * time.Second
	targetLookupTimeout    = 5 * time.Second
	defaultRecheckInterval = 15 * time.Second
	defaultPingInterval    = 20 * time.Second
	defaultPingTimeout     = 15 * time.Second
	defaultMaxMissedPings  = 3
)

var terminalName = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)

type Handler struct {
	client          *http.Client
	recheckInterval time.Duration
	pingInterval    time.Duration
	pingTimeout     time.Duration
	maxMissedPings  int
}

func New(client *http.Client) *Handler {
	if client == nil {
		client = http.DefaultClient
	}
	return &Handler{
		client:          client,
		recheckInterval: defaultRecheckInterval,
		pingInterval:    defaultPingInterval,
		pingTimeout:     defaultPingTimeout,
		maxMissedPings:  defaultMaxMissedPings,
	}
}

func Matches(r *http.Request) bool {
	if r == nil || r.Method != http.MethodGet {
		return false
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	return len(parts) == 5 && parts[0] == "api" && parts[1] == "conversations" && parts[2] != "" && parts[3] == "terminal" && parts[4] == "ws"
}

func (h *Handler) Matches(r *http.Request) bool { return Matches(r) }

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !Matches(r) {
		http.NotFound(w, r)
		return
	}
	if origins := r.Header.Values("Origin"); len(origins) != 1 || strings.TrimSpace(origins[0]) == "" {
		writeError(w, http.StatusBadRequest, "Terminal connection requires an Origin header")
		return
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	id, err := url.PathUnescape(parts[2])
	if err != nil || id == "" {
		writeError(w, http.StatusNotFound, "Not found")
		return
	}
	name, status, err := h.target(r.Context(), id)
	if err != nil {
		writeError(w, status, "Terminal is not available")
		return
	}
	conn, err := websocket.Accept(w, r, &websocket.AcceptOptions{InsecureSkipVerify: true})
	if err != nil {
		return
	}
	defer conn.CloseNow()
	conn.SetReadLimit(maxInput)
	h.run(conn, r.Context(), id, name)
}

func writeError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": message})
}

func (h *Handler) target(parent context.Context, id string) (string, int, error) {
	name, status, _, err := h.fetchTargetPath(parent, "/internal/conversations/"+url.PathEscape(id)+"/terminal-target")
	return name, status, err
}

func (h *Handler) checkTarget(parent context.Context, id string) (string, int, error) {
	name, status, body, err := h.fetchTargetPath(parent, "/internal/conversations/"+url.PathEscape(id)+"/terminal-check")
	if err == nil {
		return name, 0, nil
	}
	if status == http.StatusNotFound && isRouteNotFound(body) {
		return h.target(parent, id)
	}
	return "", status, err
}

func (h *Handler) fetchTargetPath(parent context.Context, path string) (string, int, []byte, error) {
	ctx, cancel := context.WithTimeout(parent, targetLookupTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost"+path, nil)
	if err != nil {
		return "", http.StatusBadGateway, nil, err
	}
	req.Host = "localhost"
	resp, err := h.client.Do(req)
	if err != nil {
		return "", http.StatusBadGateway, nil, err
	}
	defer resp.Body.Close()
	data, readErr := io.ReadAll(io.LimitReader(resp.Body, maxSnapshot+1))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		status := resp.StatusCode
		if status < 400 || status > 599 {
			status = http.StatusBadGateway
		}
		return "", status, data, fmt.Errorf("terminal target rejected: %s", resp.Status)
	}
	if readErr != nil || len(data) > maxSnapshot {
		return "", http.StatusBadGateway, nil, errors.New("invalid terminal target response")
	}
	var target struct {
		Name string `json:"name"`
	}
	if err := json.Unmarshal(data, &target); err != nil || !terminalName.MatchString(target.Name) {
		return "", http.StatusBadGateway, nil, errors.New("invalid terminal target name")
	}
	return target.Name, 0, nil, nil
}

func isRouteNotFound(body []byte) bool {
	var payload struct {
		Error string `json:"error"`
	}
	if json.Unmarshal(body, &payload) == nil && payload.Error != "" {
		return payload.Error == "Not found"
	}
	return strings.Contains(string(body), "Not found")
}

func isAuthoritativeRejection(status int) bool {
	return status == http.StatusBadRequest ||
		status == http.StatusForbidden ||
		status == http.StatusNotFound ||
		status == http.StatusGone
}

type message struct {
	Type string  `json:"type"`
	Data *string `json:"data"`
	Cols *int    `json:"cols"`
	Rows *int    `json:"rows"`
}

func parseMessage(raw []byte) (message, error) {
	var msg message
	if len(raw) > maxInput {
		return msg, errors.New("Terminal message is too large")
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return msg, errors.New("Terminal message must be an object")
	}
	if err := json.Unmarshal(raw, &msg); err != nil {
		return msg, errors.New("Invalid terminal message")
	}
	switch msg.Type {
	case "input":
		if msg.Data == nil {
			return msg, errors.New("Invalid terminal input")
		}
		if len(*msg.Data) > maxInput {
			return msg, errors.New("Terminal input is too large")
		}
	case "resize":
		if msg.Cols == nil || msg.Rows == nil || *msg.Cols < 2 || *msg.Cols > 500 || *msg.Rows < 2 || *msg.Rows > 250 {
			return msg, errors.New("Terminal size must be 2–500 columns and 2–250 rows")
		}
	default:
		return msg, errors.New("Unknown terminal message")
	}
	return msg, nil
}

func (h *Handler) run(conn *websocket.Conn, parent context.Context, id, name string) {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	cmd := exec.Command("tmux", "attach-session", "-t", "="+name)
	cmd.Env = append(envWithout(envWithout(os.Environ(), "TMUX"), "TERM"), "TERM=xterm-256color")
	master, err := pty.StartWithSize(cmd, &pty.Winsize{Cols: 80, Rows: 24})
	if err != nil {
		_ = conn.Close(websocket.StatusCode(1011), "Terminal could not be started")
		return
	}
	outputDone := make(chan struct{})
	go func() {
		defer close(outputDone)
		copyOutput(ctx, conn, master)
	}()
	heartbeatDone := make(chan struct{})
	go func() {
		defer close(heartbeatDone)
		h.pingLoop(ctx, cancel, conn)
	}()
	recheckDone := make(chan struct{})
	go func() {
		defer close(recheckDone)
		h.recheckLoop(ctx, cancel, conn, id, name)
	}()
	defer func() {
		cancel()
		_ = conn.CloseNow()
		_ = master.Close()
		stopAttach(cmd)
		<-outputDone
		<-heartbeatDone
		<-recheckDone
	}()

	for {
		typ, raw, err := conn.Read(ctx)
		if err != nil {
			return
		}
		if typ != websocket.MessageText {
			_ = conn.Close(websocket.StatusPolicyViolation, "Terminal input must use JSON text messages")
			return
		}
		msg, err := parseMessage(raw)
		if err != nil {
			_ = conn.Close(websocket.StatusPolicyViolation, err.Error())
			return
		}
		if msg.Type == "resize" {
			if err := pty.Setsize(master, &pty.Winsize{Cols: uint16(*msg.Cols), Rows: uint16(*msg.Rows)}); err != nil {
				_ = conn.Close(websocket.StatusInternalError, "Terminal resize failed")
				return
			}
			continue
		}
		if err := writeAll(master, []byte(*msg.Data)); err != nil {
			return
		}
	}
}

func (h *Handler) recheckLoop(ctx context.Context, cancel context.CancelFunc, conn *websocket.Conn, id, name string) {
	interval := h.recheckInterval
	if interval <= 0 {
		interval = defaultRecheckInterval
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			liveName, status, err := h.checkTarget(ctx, id)
			if ctx.Err() != nil {
				return
			}
			if err != nil {
				if isAuthoritativeRejection(status) {
					_ = conn.Close(websocket.StatusPolicyViolation, "Terminal is no longer available")
					cancel()
					return
				}
				continue
			}
			if liveName != name {
				_ = conn.Close(websocket.StatusPolicyViolation, "Terminal is no longer available")
				cancel()
				return
			}
		}
	}
}

func copyOutput(ctx context.Context, conn *websocket.Conn, reader io.Reader) {
	buf := make([]byte, 32*1024)
	for {
		n, err := reader.Read(buf)
		if n > 0 {
			writeCtx, cancel := context.WithTimeout(ctx, clientWriteTTL)
			writeErr := conn.Write(writeCtx, websocket.MessageBinary, buf[:n])
			cancel()
			if writeErr != nil {
				return
			}
		}
		if err != nil {
			if ctx.Err() != nil {
				return
			}
			_ = conn.Close(websocket.StatusCode(1000), "Terminal detached")
			return
		}
	}
}

func (h *Handler) pingLoop(ctx context.Context, cancel context.CancelFunc, conn *websocket.Conn) {
	interval := h.pingInterval
	if interval <= 0 {
		interval = defaultPingInterval
	}
	timeout := h.pingTimeout
	if timeout <= 0 {
		timeout = defaultPingTimeout
	}
	maxMissed := h.maxMissedPings
	if maxMissed <= 0 {
		maxMissed = defaultMaxMissedPings
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	missed := 0
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			pingCtx, pingCancel := context.WithTimeout(ctx, timeout)
			err := conn.Ping(pingCtx)
			pingCancel()
			if ctx.Err() != nil {
				return
			}
			if err == nil {
				missed = 0
				continue
			}
			missed++
			if missed >= maxMissed {
				_ = conn.Close(websocket.StatusGoingAway, "Terminal ping timeout")
				cancel()
				return
			}
		}
	}
}

func writeAll(w io.Writer, data []byte) error {
	for len(data) != 0 {
		n, err := w.Write(data)
		if n > 0 {
			data = data[n:]
		}
		if err != nil {
			return err
		}
		if n == 0 {
			return io.ErrShortWrite
		}
	}
	return nil
}

func envWithout(env []string, key string) []string {
	result := make([]string, 0, len(env)+1)
	prefix := key + "="
	for _, item := range env {
		if !strings.HasPrefix(item, prefix) {
			result = append(result, item)
		}
	}
	return result
}

func stopAttach(cmd *exec.Cmd) {
	if cmd.Process == nil || cmd.ProcessState != nil {
		return
	}
	_ = cmd.Process.Signal(syscall.SIGTERM)
	done := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		_ = cmd.Process.Kill()
		<-done
	}
}
