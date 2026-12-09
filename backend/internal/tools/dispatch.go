package tools

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

var requestIDRe = regexp.MustCompile(`^[A-Za-z0-9_-]{8,100}$`)

type Config struct {
	RootDir           string
	DocsDir           string
	HomeDir           string
	WorkspaceRoot     string
	ProcRoot          string
	FileAccess        bool
	ShellAccess       bool
	WorkspacesEnabled bool
	CodeModeEnabled   bool
	CommandTimeout    int
	MaxCommandTimeout int
	MaxReadBytes      int
	MaxWriteBytes     int
	MaxOutputBytes    int
	MaxCommands       int
}

type Identity struct {
	UID    string   `json:"uid"`
	Email  string   `json:"email"`
	Scopes []string `json:"scopes"`
}

type ToolError struct {
	Message string
	Status  int
	Scopes  []string
}

func (e *ToolError) Error() string { return e.Message }

type Executor struct {
	cfg          Config
	store        *store.Store
	workerClient *http.Client
	httpMetrics  *metrics.Recorder
	liveStreams  func() int64
	cmdSem       chan struct{}

	cgMu       sync.Mutex
	cgCLICache map[string]any
	cgCLIAt    time.Time

	usageMu    sync.Mutex
	usageAt    time.Time
	usageCache map[string]any
}

func NewExecutor(cfg Config, s *store.Store, workerClient *http.Client, httpMetrics *metrics.Recorder, liveStreams func() int64) *Executor {
	if cfg.DocsDir == "" && cfg.RootDir != "" {
		cfg.DocsDir = filepath.Join(cfg.RootDir, "docs", "mcp")
	}
	if cfg.ProcRoot == "" {
		cfg.ProcRoot = "/proc"
	}
	if cfg.CommandTimeout <= 0 {
		cfg.CommandTimeout = 120
	}
	if cfg.MaxCommandTimeout <= 0 {
		cfg.MaxCommandTimeout = 900
	}
	if cfg.MaxReadBytes <= 0 {
		cfg.MaxReadBytes = 100_000
	}
	if cfg.MaxWriteBytes <= 0 {
		cfg.MaxWriteBytes = 2_000_000
	}
	if cfg.MaxOutputBytes <= 0 {
		cfg.MaxOutputBytes = 60_000
	}
	if cfg.MaxCommands <= 0 {
		cfg.MaxCommands = 4
	}
	return &Executor{
		cfg:          cfg,
		store:        s,
		workerClient: workerClient,
		httpMetrics:  httpMetrics,
		liveStreams:  liveStreams,
		cmdSem:       make(chan struct{}, cfg.MaxCommands),
	}
}

func (e *Executor) CallTool(ctx context.Context, name string, args map[string]any, ident Identity) (map[string]any, error) {
	if args == nil {
		args = map[string]any{}
	}
	switch name {
	// Help
	case "help_tools":
		return e.helpTools(args)
	case "get_tool_reference":
		return e.getToolReference(args)
	case "get_guide":
		return e.getGuide(args)
	case "get_examples":
		return e.getExamples(args)
	case "get_capabilities":
		return e.getCapabilities(args)

	// Host & Repository
	case "read_file":
		return e.readFile(ctx, args)
	case "list_files":
		return e.listFiles(ctx, args)
	case "search_files":
		return e.searchFiles(ctx, args)
	case "write_file":
		return e.writeFile(args)
	case "edit_file":
		return e.editFile(ctx, args)
	case "run_command":
		return e.runCommand(ctx, args)
	case "get_codegraph_status":
		return e.getCodegraphStatus(ctx, args)
	case "get_codegraph":
		return e.getCodegraph(ctx, args, ident.Scopes)

	// Insight & Read-Only SQLite WAL
	case "get_profile":
		return e.getProfile(args, ident)
	case "list_projects":
		return e.listProjects(ctx, args)
	case "get_hub_overview":
		return e.getHubOverview(ctx, args)
	case "get_project_overview":
		return e.getProjectOverview(ctx, args)
	case "get_project_git_status":
		return e.getProjectGitStatus(ctx, args)
	case "list_conversations":
		return e.listConversations(ctx, args)
	case "get_conversation":
		return e.getConversation(ctx, args)
	case "get_messages":
		return e.getMessages(ctx, args)
	case "search_conversations":
		return e.searchConversations(ctx, args)
	case "get_agent_tree":
		return e.getAgentTree(ctx, args)
	case "get_agent_output":
		return e.getAgentOutput(ctx, args)
	case "get_agent_usage":
		return e.getAgentUsage(ctx, args)
	case "get_agent_performance":
		if strVal(args["task_id"]) != "" || strVal(args["source"]) != "" || strVal(args["status"]) != "" || strVal(args["sort"]) != "" || args["include_turns"] == true {
			return e.forwardWorkerMCP(ctx, name, args, ident)
		}
		return e.getAgentPerformance(ctx, args)
	case "list_worktrees":
		return e.listWorktrees(ctx, args)
	case "get_worktree_diff":
		return e.getWorktreeDiff(ctx, args)
	case "get_host_health":
		return e.getHostHealth(ctx, args)

	// Coding Workspaces (read-only direct in Go)
	case "list_coding_workspaces":
		return e.listCodingWorkspaces(ctx, args, ident)
	case "get_coding_workspace":
		return e.getCodingWorkspace(ctx, args, ident)
	case "workspace_git_status":
		return e.workspaceGitStatus(ctx, args, ident)
	case "workspace_git_diff":
		return e.workspaceGitDiff(ctx, args, ident)
	case "workspace_git_log":
		return e.workspaceGitLog(ctx, args, ident)
	case "workspace_git_branch":
		return e.workspaceGitBranch(ctx, args, ident)
	case "workspace_list_files":
		return e.workspaceListFiles(ctx, args, ident)
	case "workspace_read_file":
		return e.workspaceReadFile(ctx, args, ident)
	case "workspace_search_files":
		return e.workspaceSearchFiles(ctx, args, ident)
	case "workspace_codegraph_status":
		return e.workspaceCodegraphStatus(ctx, args, ident)

	// Conversation Mutations (via worker HTTP API)
	case "start_conversation":
		return e.startConversation(ctx, args)
	case "send_message":
		return e.sendMessage(ctx, args)
	case "answer_question":
		return e.answerQuestion(ctx, args)
	case "archive_conversation":
		return e.mutateConversation(ctx, args, "archive", nil)
	case "unarchive_conversation":
		return e.mutateConversation(ctx, args, "restore", nil)
	case "rename_conversation":
		title, err := requiredString(args["title"], "title", 120)
		if err != nil {
			return nil, err
		}
		return e.mutateConversation(ctx, args, "rename", map[string]any{"title": title})
	case "mark_reviewed":
		stamp, err := requiredString(args["completion_stamp"], "completion_stamp", 300)
		if err != nil {
			return nil, err
		}
		return e.mutateConversation(ctx, args, "review", map[string]any{"reviewed": true, "completionStamp": stamp})
	case "stop_conversation":
		return e.mutateConversation(ctx, args, "stop", nil)

	// Workflows & Mutating Coding Workspaces -> forward over private Unix socket
	case "start_workflow", "get_workflow_status", "get_workflow_result", "list_workflows",
		"wait_for_workflow", "wait_for_agents", "cancel_workflow", "approve_workflow_step",
		"create_coding_workspace", "run_workspace_command", "workspace_git_commit",
		"workspace_git_fetch", "workspace_edit_file", "workspace_create_file",
		"workspace_codegraph", "workspace_run_check", "workspace_check_result",
		"workspace_browser_smoke", "workspace_release_snapshot":
		return e.forwardWorkerMCP(ctx, name, args, ident)
	default:
		return nil, &ToolError{Message: "Unknown tool: " + name, Status: http.StatusNotFound}
	}
}

func (e *Executor) workerRequest(ctx context.Context, method, path string, body any) (map[string]any, error) {
	if e.workerClient == nil {
		return nil, &ToolError{Message: "Agent Hub worker is unavailable", Status: http.StatusBadGateway}
	}
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, "http://worker"+path, reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := e.workerClient.Do(req)
	if err != nil {
		return nil, &ToolError{Message: "Agent Hub is unavailable: " + err.Error(), Status: http.StatusBadGateway}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if err != nil {
		return nil, &ToolError{Message: "Agent Hub read error: " + err.Error(), Status: http.StatusBadGateway}
	}
	var parsed map[string]any
	_ = json.Unmarshal(raw, &parsed)
	if resp.StatusCode >= 400 {
		msg := strVal(parsed["error"])
		if msg == "" {
			msg = string(raw)
		}
		return nil, &ToolError{Message: msg, Status: resp.StatusCode}
	}
	if parsed == nil {
		return nil, &ToolError{Message: "Agent Hub returned an unreadable response", Status: http.StatusBadGateway}
	}
	return parsed, nil
}

func (e *Executor) forwardWorkerMCP(ctx context.Context, name string, args map[string]any, ident Identity) (map[string]any, error) {
	res, err := e.workerRequest(ctx, http.MethodPost, "/internal/mcp/call", map[string]any{
		"name":      name,
		"arguments": args,
		"identity": map[string]any{
			"uid":    ident.UID,
			"email":  ident.Email,
			"scopes": ident.Scopes,
		},
	})
	if err != nil {
		return nil, err
	}
	return res, nil
}

var compactConvKeys = []string{
	"id", "title", "project_id", "project_name", "agent", "source", "status",
	"activity_status", "archived_at", "created_at", "updated_at", "last_activity_at",
	"queued_count", "pending_prompt", "terminal_live", "completion_stamp",
	"review_required", "reviewed_completion_stamp", "agent_done_at",
	"agent_done_summary", "error", "model", "reasoning_effort", "service_tier",
	"permission_mode", "read_only", "session_name", "summary", "attention_reason",
}

func compactConversation(src map[string]any) map[string]any {
	out := make(map[string]any, len(compactConvKeys))
	for _, k := range compactConvKeys {
		if v, ok := src[k]; ok {
			if k == "pending_prompt" {
				if pm, ok := v.(map[string]any); ok {
					cp := make(map[string]any)
					for _, pk := range []string{"id", "kind", "text", "question", "options", "hosted", "blocked"} {
						if pv, pok := pm[pk]; pok {
							cp[pk] = pv
						}
					}
					v = cp
				}
			}
			out[k] = v
		}
	}
	return out
}

func safeRequestID(raw any) (string, error) {
	if raw == nil || raw == "" {
		var buf [16]byte
		_, _ = rand.Read(buf[:])
		return hex.EncodeToString(buf[:]), nil
	}
	s, ok := raw.(string)
	if !ok || !requestIDRe.MatchString(s) {
		return "", &ToolError{Message: "request_id must be 8-100 letters, digits, underscore or dash", Status: http.StatusBadRequest}
	}
	return s, nil
}

func normalizeAgentArg(raw any) (string, error) {
	if raw == nil || raw == "" {
		return "", nil
	}
	s := strings.ToLower(fmt.Sprint(raw))
	switch s {
	case "antigravity":
		s = "agy"
	case "commandcode", "command-code", "cmdc":
		s = "cmd"
	}
	switch s {
	case "codex", "cmd", "claude", "agy":
		return s, nil
	default:
		return "", &ToolError{Message: "agent must be codex, cmd, claude or agy", Status: http.StatusBadRequest}
	}
}

func (e *Executor) startConversation(ctx context.Context, args map[string]any) (map[string]any, error) {
	prompt, err := requiredString(args["prompt"], "prompt", 50000)
	if err != nil {
		return nil, err
	}
	pid, err := requiredString(args["project_id"], "project_id", 160)
	if err != nil {
		return nil, err
	}
	reqID, err := safeRequestID(args["request_id"])
	if err != nil {
		return nil, err
	}
	body := map[string]any{"projectId": pid, "prompt": prompt, "requestId": reqID}
	ag, err := normalizeAgentArg(args["agent"])
	if err != nil {
		return nil, err
	}
	if ag != "" {
		body["agent"] = ag
	}
	for _, pair := range [][2]string{
		{"name", "name"}, {"model", "model"}, {"permission_mode", "permissionMode"},
		{"reasoning_effort", "reasoningEffort"}, {"service_tier", "serviceTier"},
	} {
		if v, exists := args[pair[0]]; exists && v != nil {
			s, ok := v.(string)
			if !ok {
				return nil, &ToolError{Message: pair[0] + " must be text", Status: http.StatusBadRequest}
			}
			body[pair[1]] = s
		}
	}
	ro, _, err := optBool(args, "read_only")
	if err != nil {
		return nil, err
	}
	perm := optString(args, "permission_mode")
	if perm == "" {
		if ro {
			perm = "read-only"
		} else {
			perm = "yolo"
		}
	}
	body["readOnly"] = ro
	body["permissionMode"] = perm

	res, err := e.workerRequest(ctx, http.MethodPost, "/api/conversations", body)
	if err != nil {
		return nil, err
	}
	e.store.InvalidateProjects()
	return compactConversation(res), nil
}

func (e *Executor) sendMessage(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	prompt, err := requiredString(args["prompt"], "prompt", 50000)
	if err != nil {
		return nil, err
	}
	reqID, err := safeRequestID(args["request_id"])
	if err != nil {
		return nil, err
	}
	res, err := e.workerRequest(ctx, http.MethodPost, "/api/conversations/"+url.PathEscape(tid)+"/follow-up", map[string]any{
		"prompt": prompt, "requestId": reqID,
	})
	if err != nil {
		return nil, err
	}
	return compactConversation(res), nil
}

func (e *Executor) answerQuestion(ctx context.Context, args map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	pid, err := requiredString(args["prompt_id"], "prompt_id", 200)
	if err != nil {
		return nil, err
	}
	choice, err := parseStrictInt(args["choice"], "choice must be a zero-based integer option index")
	if err != nil || choice < 0 {
		return nil, &ToolError{Message: "choice must be a zero-based integer option index", Status: http.StatusBadRequest}
	}
	reqID, err := safeRequestID(args["request_id"])
	if err != nil {
		return nil, err
	}
	res, err := e.workerRequest(ctx, http.MethodPost, "/api/conversations/"+url.PathEscape(tid)+"/answer", map[string]any{
		"promptId": pid, "choice": choice, "requestId": reqID,
	})
	if err != nil {
		return nil, err
	}
	return compactConversation(res), nil
}

func (e *Executor) mutateConversation(ctx context.Context, args map[string]any, op string, extra map[string]any) (map[string]any, error) {
	tid, err := requiredString(args["conversation_id"], "conversation_id", 200)
	if err != nil {
		return nil, err
	}
	body := map[string]any{}
	for k, v := range extra {
		body[k] = v
	}
	res, err := e.workerRequest(ctx, http.MethodPost, "/api/conversations/"+url.PathEscape(tid)+"/"+op, body)
	if err != nil {
		return nil, err
	}
	e.store.InvalidateProjects()
	return compactConversation(res), nil
}

func requiredString(raw any, name string, limit int) (string, error) {
	s, ok := raw.(string)
	if !ok || strings.TrimSpace(s) == "" {
		return "", &ToolError{Message: name + " is required", Status: http.StatusBadRequest}
	}
	if len(s) > limit {
		return "", &ToolError{Message: name + " is too long", Status: http.StatusBadRequest}
	}
	return s, nil
}

func optString(args map[string]any, key string) string {
	v, ok := args[key]
	if !ok || v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

func optBool(args map[string]any, key string) (bool, bool, error) {
	v, exists := args[key]
	if !exists || v == nil {
		return false, false, nil
	}
	b, ok := v.(bool)
	if !ok {
		return false, false, &ToolError{Message: key + " must be a boolean", Status: http.StatusBadRequest}
	}
	return b, true, nil
}

func parseStrictInt(raw any, errMsg string) (int, error) {
	switch v := raw.(type) {
	case int:
		return v, nil
	case int64:
		return int(v), nil
	case float64:
		return int(v), nil
	default:
		return 0, &ToolError{Message: errMsg, Status: http.StatusBadRequest}
	}
}

func clampInt(raw any, def, minV, maxV int) (int, error) {
	if raw == nil || raw == "" {
		return def, nil
	}
	if _, isBool := raw.(bool); isBool {
		return 0, &ToolError{Message: "Expected a number", Status: http.StatusBadRequest}
	}
	n, err := parseStrictInt(raw, "Expected a number")
	if err != nil {
		return 0, err
	}
	return max(minV, min(n, maxV)), nil
}

func strVal(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return fmt.Sprint(v)
}

func strOrNilAny(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func strPtrOrNilAny(p *string) any {
	if p == nil || *p == "" {
		return nil
	}
	return *p
}
