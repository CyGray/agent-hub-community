package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"agent-hub/internal/backend"
	"agent-hub/internal/codemode"
	"agent-hub/internal/conversations"
	"agent-hub/internal/edge"
	"agent-hub/internal/gitview"
	"agent-hub/internal/mcpauth"
	"agent-hub/internal/mcpserver"
	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
	"agent-hub/internal/stream"
	"agent-hub/internal/terminal"
	"agent-hub/internal/tools"
	"agent-hub/internal/uploads"
)

func env(key, fallback string) string {
	if value, ok := os.LookupEnv(key); ok {
		return value
	}
	return fallback
}

func listenAddress(host, port string) (string, error) {
	if host != "127.0.0.1" && host != "localhost" && host != "::1" {
		return "", errors.New("Agent Hub refuses non-loopback binds")
	}
	n, err := strconv.Atoi(port)
	if err != nil || n < 0 || n > 65535 {
		return "", errors.New("invalid listen port")
	}
	return net.JoinHostPort(host, strconv.Itoa(n)), nil
}

func buildEmbeddedMCP(
	absRoot string,
	mcpCfg *mcpauth.Config,
	storeCfg store.Config,
	workerClient *http.Client,
	httpMetrics *metrics.Recorder,
	liveStreams func() int64,
) (*mcpserver.Server, func(), error) {
	authStore, err := mcpauth.OpenStore(mcpCfg, nil)
	if err != nil {
		return nil, nil, fmt.Errorf("open MCP OAuth store: %w", err)
	}
	roStore := store.Open(storeCfg)

	wsEnabled := true
	if v, ok := mcpCfg.Workspaces["enabled"].(bool); ok {
		wsEnabled = v
	}
	wsRoot := ""
	if v, ok := mcpCfg.Workspaces["workspace_root"].(string); ok && v != "" {
		wsRoot = mcpauth.ExpandUserPath(v)
	}

	exec := tools.NewExecutor(tools.Config{
		RootDir:           absRoot,
		DocsDir:           filepath.Join(absRoot, "docs", "mcp"),
		WorkspaceRoot:     wsRoot,
		FileAccess:        mcpCfg.FileAccess,
		ShellAccess:       mcpCfg.ShellAccess,
		WorkspacesEnabled: wsEnabled,
		CodeModeEnabled:   mcpCfg.CodeMode,
		CommandTimeout:    mcpCfg.CommandTimeout,
		MaxCommandTimeout: mcpCfg.MaxCommandTimeout,
		MaxReadBytes:      mcpCfg.MaxReadBytes,
		MaxWriteBytes:     mcpCfg.MaxWriteBytes,
		MaxOutputBytes:    mcpCfg.MaxOutputBytes,
		MaxCommands:       mcpCfg.MaxCommands,
	}, roStore, workerClient, httpMetrics, liveStreams)

	var cm *codemode.Engine
	if mcpCfg.CodeMode {
		cm = codemode.NewEngine(exec, codemode.DefaultConfig(mcpCfg.CodeModeConfig))
	}
	authHTTP := mcpauth.NewHTTPHandler(authStore, mcpCfg, filepath.Join(absRoot, "vendor", "firebase"))
	srv := mcpserver.New(mcpCfg, authStore, authHTTP, exec, cm, workerClient)
	cleanup := func() {
		if cm != nil {
			_ = cm.Close()
		}
		_ = roStore.Close()
		_ = authStore.Close()
	}
	return srv, cleanup, nil
}

func validateSeparateMCPAddress(hubAddr string, mcpCfg *mcpauth.Config) (string, error) {
	mcpAddr, err := listenAddress(mcpCfg.ListenHost, strconv.Itoa(mcpCfg.ListenPort))
	if err != nil {
		return "", fmt.Errorf("invalid MCP listen address: %w", err)
	}
	if mcpCfg.ListenPort != 0 && mcpAddr == hubAddr {
		return "", errors.New("Agent Hub MCP listener must use a separate loopback port from the Hub UI")
	}
	return mcpAddr, nil
}

func run() error {
	host := flag.String("host", env("AGENT_HUB_HOST", "127.0.0.1"), "loopback listen host")
	port := flag.String("port", env("AGENT_HUB_PORT", "8787"), "listen port")
	root := flag.String("root", env("AGENT_HUB_ROOT", "."), "Agent Hub source and asset directory")
	python := flag.String("python", env("AGENT_HUB_PYTHON", "/usr/bin/python3"), "domain worker interpreter")
	mcpConfig := flag.String("mcp-config", env("AGENT_HUB_MCP_CONFIG", ""), "optional embedded MCP JSON config path")
	goState := flag.Bool("go-state", isTruthyQueryParam(env("AGENT_HUB_GO_STATE", "")), "own conversation state, queue dispatch, and metrics rollup in Go")
	flag.Parse()
	addr, err := listenAddress(*host, *port)
	if err != nil {
		return err
	}
	absRoot, err := filepath.Abs(*root)
	if err != nil {
		return err
	}
	if *goState {
		if err := os.Setenv("AGENT_HUB_DISABLE_PY_BG_WORKERS", "1"); err != nil {
			return err
		}
	}

	var (
		mcpCfg  *mcpauth.Config
		mcpAddr string
	)
	if rawMCP := strings.TrimSpace(*mcpConfig); rawMCP != "" {
		absMCP, merr := filepath.Abs(mcpauth.ExpandUserPath(rawMCP))
		if merr != nil {
			return merr
		}
		mcpCfg, err = mcpauth.LoadConfig(absMCP)
		if err != nil {
			return fmt.Errorf("load MCP config: %w", err)
		}
		mcpAddr, err = validateSeparateMCPAddress(addr, mcpCfg)
		if err != nil {
			return err
		}
		if err := os.Setenv("AGENT_HUB_MCP_CONFIG", absMCP); err != nil {
			return err
		}
	}

	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	// Bind first: a bad/conflicting port must not start a second queue dispatcher.
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return err
	}
	defer listener.Close()

	var mcpListener net.Listener
	if mcpCfg != nil {
		mcpListener, err = net.Listen("tcp", mcpAddr)
		if err != nil {
			return fmt.Errorf("listen MCP %s: %w", mcpAddr, err)
		}
		defer mcpListener.Close()
	}

	worker, err := backend.Start(ctx, *python, absRoot, os.Stderr)
	if err != nil {
		return err
	}
	defer worker.Stop()
	streams := stream.New(worker.Client)
	terminals := terminal.New(worker.Client)
	gitViews := gitview.New(worker.Client, worker.Proxy)
	attachments := uploads.New(worker.Client)
	httpMetrics := metrics.New()

	var (
		goROStore *store.Store
		coord     *conversations.Coordinator
		rollup    *metrics.RollupWorker
	)
	if *goState {
		goROStore = store.Open(store.Config{})
		defer goROStore.Close()
		coord, err = conversations.Open(conversations.Config{
			OnNotify: streams.Notify,
			InvalidateCache: func(ictx context.Context) {
				_ = postWorkerJSON(ictx, worker.Client, "/internal/invalidate-cache", map[string]any{})
			},
			PauseTerminal: func(pctx context.Context, tid string) error {
				return postWorkerJSON(pctx, worker.Client, "/internal/conversations/"+url.PathEscape(tid)+"/terminal-pause", map[string]any{})
			},
			DeliverTurn: func(dctx context.Context, turn conversations.QueuedTurn) error {
				return postWorkerJSON(dctx, worker.Client, "/internal/conversations/"+url.PathEscape(turn.TaskID)+"/deliver-turn", map[string]any{
					"prompt": turn.Prompt,
					"kind":   turn.Kind,
				})
			},
		})
		if err != nil {
			return fmt.Errorf("open Go conversations coordinator: %w", err)
		}
		defer coord.Close()
		coord.StartDispatcher(ctx)

		rollup, err = metrics.OpenRollup(metrics.RollupConfig{})
		if err != nil {
			return fmt.Errorf("open Go metrics rollup: %w", err)
		}
		defer rollup.Close()
		rollup.Start(ctx)
		log.Printf("agent-hub Go state coordinator + metrics rollup active")
	}

	var (
		mcpSrv     *mcpserver.Server
		mcpCleanup func()
	)
	if mcpCfg != nil {
		mcpSrv, mcpCleanup, err = buildEmbeddedMCP(absRoot, mcpCfg, store.Config{}, worker.Client, httpMetrics, streams.Live)
		if err != nil {
			return err
		}
		defer mcpCleanup()
	}
	rawAPI := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			defer streams.Notify(notifyTaskID(r.URL.Path))
		}
		if stream.Matches(r) {
			streams.ServeHTTP(w, r)
		} else if terminals.Matches(r) {
			terminals.ServeHTTP(w, r)
		} else if gitViews.Matches(r) {
			gitViews.ServeHTTP(w, r)
		} else if attachments.Matches(r) {
			attachments.ServeHTTP(w, r)
		} else if handleGoStateAPI(w, r, coord, goROStore, streams.Notify) {
			return
		} else if r.Method == http.MethodGet && r.URL.Path == "/api/health/live" {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.Header().Set("Cache-Control", "no-store")
			json.NewEncoder(w).Encode(map[string]any{
				"ok": true, "status": "live", "service": "agent-hub", "runtime": "go",
				"time": time.Now().UTC().Format(time.RFC3339Nano),
			})
		} else if r.Method == http.MethodGet && (r.URL.Path == "/api/health" || r.URL.Path == "/api/health/ready") {
			serveHealthWithState(w, r, worker.Client, streams.Live(), coord, rollup)
		} else if r.Method == http.MethodGet && r.URL.Path == "/api/performance/http" {
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.Header().Set("Cache-Control", "no-store")
			json.NewEncoder(w).Encode(httpMetrics.Snapshot(streams.Live()))
		} else if r.Method == http.MethodGet && r.URL.Path == "/api/performance" {
			servePerformanceDirect(w, r, goROStore, rollup, worker.Client, httpMetrics, streams.Live())
		} else {
			worker.Proxy.ServeHTTP(w, r)
		}
	})
	api := httpMetrics.Wrap(rawAPI, func(r *http.Request) bool {
		return stream.Matches(r) || terminals.Matches(r)
	})
	handler, err := edge.New(edge.Config{
		Root: absRoot, Backend: api,
		AllowedHosts:   strings.Split(env("AGENT_HUB_ALLOWED_HOSTS", "127.0.0.1,localhost,::1"), ","),
		AllowedOrigins: strings.Split(env("AGENT_HUB_ALLOWED_ORIGINS", ""), ","),
		LoopbackPort:   listener.Addr().(*net.TCPAddr).Port,
	})
	if err != nil {
		return err
	}
	server := &http.Server{
		Handler: handler, ReadHeaderTimeout: 15 * time.Second, IdleTimeout: 60 * time.Second,
		MaxHeaderBytes: 1 << 20, BaseContext: func(net.Listener) context.Context { return ctx },
	}
	served := make(chan error, 1)
	go func() { served <- server.Serve(listener) }()
	log.Printf("agent-hub Go edge listening on http://%s (Python domain worker)", listener.Addr())

	mcpServed := make(chan error, 1)
	var mcpHTTPServer *http.Server
	if mcpSrv != nil && mcpListener != nil {
		mcpHTTPServer = &http.Server{
			Handler:           mcpSrv.Handler,
			ReadHeaderTimeout: 15 * time.Second,
			IdleTimeout:       60 * time.Second,
			MaxHeaderBytes:    1 << 20,
			BaseContext:       func(net.Listener) context.Context { return ctx },
		}
		go func() { mcpServed <- mcpHTTPServer.Serve(mcpListener) }()
		log.Printf("agent-hub embedded MCP listening on http://%s (Go Streamable HTTP + OAuth + Monty Code Mode)", mcpListener.Addr())
	}

	var failure error
	select {
	case <-ctx.Done():
	case <-worker.Done():
		failure = fmt.Errorf("domain worker stopped: %w", worker.Err())
	case err := <-served:
		if !errors.Is(err, http.ErrServerClosed) {
			failure = err
		}
	case err := <-mcpServed:
		if !errors.Is(err, http.ErrServerClosed) {
			failure = fmt.Errorf("embedded MCP server stopped: %w", err)
		}
	}
	cancel()
	shutdown, stop := context.WithTimeout(context.Background(), 5*time.Second)
	defer stop()
	if mcpHTTPServer != nil {
		if err := mcpHTTPServer.Shutdown(shutdown); err != nil {
			mcpHTTPServer.Close()
		}
	}
	if err := server.Shutdown(shutdown); err != nil {
		server.Close()
	}
	return failure
}

func postWorkerJSON(ctx context.Context, client *http.Client, path string, body any) error {
	if client == nil {
		return nil
	}
	raw, err := json.Marshal(body)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://worker"+path, bytes.NewReader(raw))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 400 {
		msgRaw, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		var doc map[string]any
		if json.Unmarshal(msgRaw, &doc) == nil {
			if msg, ok := doc["error"].(string); ok && msg != "" {
				return errors.New(msg)
			}
		}
		return fmt.Errorf("worker %s returned HTTP %d", path, resp.StatusCode)
	}
	return nil
}

func writeJSONError(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": msg})
}

func buildConversationResponse(ctx context.Context, roStore *store.Store, coord *conversations.Coordinator, tid string) (map[string]any, error) {
	detail, err := roStore.GetConversation(ctx, tid)
	if err != nil {
		return nil, err
	}
	out := make(map[string]any, len(detail.Compact)+8)
	for k, v := range detail.Compact {
		out[k] = v
	}
	if detail.ExitCode != nil {
		out["exit_code"] = *detail.ExitCode
	}
	if detail.Branch != nil {
		out["branch"] = *detail.Branch
	}
	if detail.CommitSHA != nil {
		out["commit_sha"] = *detail.CommitSHA
	}
	if detail.PRURL != nil {
		out["pr_url"] = *detail.PRURL
	}
	if detail.Worktree != nil {
		out["worktree"] = *detail.Worktree
	}
	if coord != nil {
		if qm, qerr := coord.ListQueuedMessages(ctx, tid); qerr == nil {
			out["queued_messages"] = qm
		}
	}
	return out, nil
}

func handleGoStateAPI(
	w http.ResponseWriter,
	r *http.Request,
	coord *conversations.Coordinator,
	roStore *store.Store,
	onNotify func(string),
) bool {
	if coord == nil || roStore == nil || r.Method != http.MethodPost {
		return false
	}
	parts := strings.Split(strings.Trim(r.URL.Path, "/"), "/")
	if len(parts) != 4 || parts[0] != "api" || parts[1] != "conversations" || parts[2] == "" {
		return false
	}
	op := parts[3]
	switch op {
	case "archive", "restore", "rename", "review", "queue":
	default:
		return false
	}
	tid, err := url.PathUnescape(parts[2])
	if err != nil || tid == "" {
		writeJSONError(w, http.StatusBadRequest, "Invalid conversation id")
		return true
	}

	rawBody, err := io.ReadAll(io.LimitReader(r.Body, 1<<20))
	if err != nil {
		writeJSONError(w, http.StatusBadRequest, "Unreadable request body")
		return true
	}
	payload := map[string]any{}
	if len(bytes.TrimSpace(rawBody)) > 0 {
		if jerr := json.Unmarshal(rawBody, &payload); jerr != nil {
			writeJSONError(w, http.StatusBadRequest, "Invalid JSON request body")
			return true
		}
	}

	var opErr error
	switch op {
	case "archive":
		opErr = coord.Archive(r.Context(), tid)
	case "restore":
		opErr = coord.Restore(r.Context(), tid)
	case "rename":
		title, _ := payload["title"].(string)
		opErr = coord.Rename(r.Context(), tid, title)
	case "review":
		rev, ok := payload["reviewed"].(bool)
		if !ok {
			writeJSONError(w, http.StatusBadRequest, "reviewed must be a boolean")
			return true
		}
		stamp, _ := payload["completionStamp"].(string)
		opErr = coord.MarkReviewed(r.Context(), tid, rev, stamp)
	case "queue":
		var qid int64
		switch v := payload["queueId"].(type) {
		case float64:
			qid = int64(v)
		case int64:
			qid = v
		}
		act, _ := payload["action"].(string)
		conf, _ := payload["confirmUncertain"].(bool)
		opErr = coord.QueueOperation(r.Context(), tid, qid, act, conf)
	}
	if opErr != nil {
		writeJSONError(w, conversations.HTTPStatus(opErr), opErr.Error())
		return true
	}

	roStore.InvalidateProjects()
	respDoc, derr := buildConversationResponse(r.Context(), roStore, coord, tid)
	if derr != nil {
		writeJSONError(w, http.StatusInternalServerError, derr.Error())
		return true
	}
	if onNotify != nil {
		onNotify(tid)
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(respDoc)
	return true
}

func notifyTaskID(path string) string {
	parts := strings.Split(strings.Trim(path, "/"), "/")
	if len(parts) >= 4 && parts[0] == "api" && (parts[1] == "conversations" || parts[1] == "tasks") && parts[2] != "" {
		if id, err := url.PathUnescape(parts[2]); err == nil && id != "" {
			return id
		}
	}
	return ""
}

func main() {
	if err := run(); err != nil {
		log.Print(err)
		os.Exit(1)
	}
}
