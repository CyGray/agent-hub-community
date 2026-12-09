// Package codemode runs progressive tool discovery and sandboxed Python scripts using monty-go (wazero).
package codemode

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	montygo "github.com/fugue-labs/monty-go"

	"agent-hub/internal/tools"
)

const (
	DefaultMaxDuration       = 10 * time.Second
	DefaultMaxWall           = 35 * time.Second
	DefaultMaxMemoryBytes    = uint64(50_000_000)
	DefaultMaxRecursionDepth = uint32(200)
	DefaultMaxToolCalls      = 50
	DefaultMaxParallel       = 6
	MaxParallelCap           = 6
	DefaultMaxCodeBytes      = 32_768
	DefaultMaxStdoutBytes    = 16_384
)

var (
	internalURLRe = regexp.MustCompile(`(?i)https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:/\S*)?`)
	bearerRe      = regexp.MustCompile(`(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*`)
	metaToolNames = map[string]bool{
		"search":           true,
		"execute_readonly": true,
		"execute":          true,
	}
)

type Config struct {
	MaxDuration        time.Duration
	MaxWall            time.Duration
	MaxMemoryBytes     uint64
	MaxRecursionDepth  uint32
	MaxToolCalls       int
	MaxParallelWorkers int
	MaxCodeBytes       int
	MaxStdoutBytes     int
}

func DefaultConfig(raw map[string]any) Config {
	cfg := Config{
		MaxDuration:        DefaultMaxDuration,
		MaxWall:            DefaultMaxWall,
		MaxMemoryBytes:     DefaultMaxMemoryBytes,
		MaxRecursionDepth:  DefaultMaxRecursionDepth,
		MaxToolCalls:       DefaultMaxToolCalls,
		MaxParallelWorkers: DefaultMaxParallel,
		MaxCodeBytes:       DefaultMaxCodeBytes,
		MaxStdoutBytes:     DefaultMaxStdoutBytes,
	}
	if raw == nil {
		return cfg
	}
	if v, ok := numVal(raw["max_duration_secs"]); ok {
		sec := max(0.2, min(v, 30.0))
		cfg.MaxDuration = time.Duration(sec * float64(time.Second))
	}
	if v, ok := numVal(raw["max_wall_seconds"]); ok {
		sec := max(0.2, min(v, 120.0))
		cfg.MaxWall = time.Duration(sec * float64(time.Second))
	}
	if v, ok := numVal(raw["max_memory"]); ok {
		cfg.MaxMemoryBytes = uint64(max(5_000_000, min(int64(v), 256_000_000)))
	}
	if v, ok := numVal(raw["max_recursion_depth"]); ok {
		cfg.MaxRecursionDepth = uint32(max(20, min(int64(v), 1000)))
	}
	if v, ok := numVal(raw["max_tool_calls"]); ok {
		cfg.MaxToolCalls = max(1, min(int(v), 200))
	}
	if v, ok := numVal(raw["max_parallel_workers"]); ok {
		cfg.MaxParallelWorkers = max(1, min(int(v), MaxParallelCap))
	}
	if v, ok := numVal(raw["max_code_bytes"]); ok {
		cfg.MaxCodeBytes = max(1024, min(int(v), 131_072))
	}
	if v, ok := numVal(raw["max_stdout_bytes"]); ok {
		cfg.MaxStdoutBytes = max(1024, min(int(v), 65_536))
	}
	return cfg
}

func numVal(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	default:
		return 0, false
	}
}

type AuditEntry struct {
	Seq        int    `json:"seq"`
	Name       string `json:"name"`
	Mutating   bool   `json:"mutating"`
	Status     int    `json:"status"`
	OK         bool   `json:"ok"`
	DurationMS int64  `json:"duration_ms"`
}

type CodeModeError struct {
	Message    string
	Status     int
	ToolCalls  []AuditEntry
	DurationMS int64
	Stdout     string
}

func (e *CodeModeError) Error() string { return e.Message }

type InsufficientScopeError struct {
	CodeModeError
	Scopes []string
}

func MetaToolDefinitions() []tools.ToolDef {
	schema := func(props map[string]any, req ...string) map[string]any {
		r := req
		if r == nil {
			r = []string{}
		}
		return map[string]any{
			"type":                 "object",
			"properties":           props,
			"required":             r,
			"additionalProperties": false,
		}
	}
	return []tools.ToolDef{
		{
			Name:     "search",
			Category: "code_mode",
			Description: "Discover available Agent Hub tools and fetch exact JSON input schemas before " +
				"calling execute_readonly or execute. Filter by query, category (agent, " +
				"conversation, help, host, hub, orchestration, project, repository, usage, " +
				"workflow, workspace, worktree), or read_only flag, or pass names=[...] (1-20 " +
				"tool names) to inspect exact schemas directly. Pass include_schemas=true to " +
				"discover tools and receive full parameter schemas in a single call.",
			InputSchema: schema(map[string]any{
				"query":           map[string]any{"type": "string", "description": "Keywords matching tool name, category, description, or parameter names."},
				"category":        map[string]any{"type": "string", "description": "Only tools in this category."},
				"read_only":       map[string]any{"type": "boolean", "description": "true for strictly read-only tools, false for mutating tools."},
				"names":           map[string]any{"type": "array", "description": "Fetch exact full JSON schemas for 1-20 specific tool names (skips search filtering).", "items": map[string]any{"type": "string"}, "minItems": 1, "maxItems": 20},
				"include_schemas": map[string]any{"type": "boolean", "description": "Include full inputSchema inline on search matches (caps limit to 10)."},
				"limit":           map[string]any{"type": "integer", "description": "Maximum tools returned (default 20, max 100; capped at 10 when include_schemas=true).", "minimum": 1, "maximum": 100},
				"offset":          map[string]any{"type": "integer", "description": "Skip this many matching tools.", "minimum": 0, "maximum": 10000},
			}),
			Annotations: map[string]any{
				"title":           "Search Agent Hub Tools",
				"readOnlyHint":    true,
				"destructiveHint": false,
				"idempotentHint":  true,
				"openWorldHint":   false,
			},
			Scopes: []string{"hub:read"},
		},
		{
			Name:     "execute_readonly",
			Category: "code_mode",
			Description: "Run a read-only synchronous Python script inside a server-side Monty sandbox to " +
				"inspect Agent Hub projects, conversations, messages, files, git status, worktrees, " +
				"codegraphs, workflows, and host health. Use call_tool(name, params={}) or " +
				`call_tools_parallel([{"name": name, "params": params}, ...]) (bounded fan-out, max 6 ` +
				"concurrent workers) synchronously — do NOT use async/await or top-level return. " +
				"Leave a compact JSON-serializable dict/list/value as the final expression (print() " +
				"stdout and per-call tool_calls audit entries are also returned). Pure-Python stdlib " +
				"modules json, re, math, datetime, collections, itertools, and functools are available; " +
				"filesystem, network, subprocess, time.sleep, and os.environ are blocked. " +
				"Host-enforced read-only: any write/mutating/shell tool or initialize_if_missing=true " +
				"is rejected before running (use execute for writes).",
			InputSchema: schema(map[string]any{
				"code": map[string]any{
					"type":        "string",
					"description": "Synchronous Python script for the Monty sandbox using only read-only call_tool(name, params) / call_tools_parallel(calls) calls; make the final expression a compact summary.",
				},
			}, "code"),
			Annotations: map[string]any{
				"title":           "Run Read-Only Agent Hub Script",
				"readOnlyHint":    true,
				"destructiveHint": false,
				"idempotentHint":  true,
				"openWorldHint":   false,
			},
			Scopes: []string{"hub:read"},
		},
		{
			Name:     "execute",
			Category: "code_mode",
			Description: "Run a synchronous Python script inside a server-side Monty sandbox with full access " +
				"to enabled read and write Agent Hub tools (starting/messaging/archiving conversations, " +
				"editing/writing files, workflows, workspaces, and host commands when enabled). Use " +
				`call_tool(name, params={}) or call_tools_parallel([{"name": name, "params": params}, ` +
				"...]) (bounded fan-out, max 6 concurrent workers) synchronously — do NOT use " +
				"async/await or top-level return. Leave a compact JSON-serializable dict/list/value as " +
				"the final expression (print() stdout and per-call tool_calls audit entries are also " +
				"returned, including on timeout/error). Standard modules json, re, math, datetime, " +
				"collections, itertools, and functools are available; filesystem, network, subprocess, " +
				"time.sleep, and os.environ are blocked inside the sandbox. Prefer execute_readonly " +
				"whenever no mutation is needed. Requires hub:write scope; call limits and timeouts apply.",
			InputSchema: schema(map[string]any{
				"code": map[string]any{
					"type":        "string",
					"description": "Synchronous Python script for the Monty sandbox using call_tool(name, params) or call_tools_parallel(calls); make the final expression a compact JSON-serializable summary.",
				},
			}, "code"),
			Annotations: map[string]any{
				"title":           "Run Agent Hub Action Script",
				"readOnlyHint":    false,
				"destructiveHint": true,
				"idempotentHint":  false,
				"openWorldHint":   true,
			},
			Scopes: []string{"hub:read", "hub:write"},
		},
	}
}

func MetaToolsByName() map[string]tools.ToolDef {
	defs := MetaToolDefinitions()
	m := make(map[string]tools.ToolDef, len(defs))
	for _, d := range defs {
		m[d.Name] = d
	}
	return m
}

func SanitizeError(message string, limit int) string {
	if limit <= 0 {
		limit = 320
	}
	raw := strings.TrimSpace(message)
	if raw == "" {
		raw = "Tool execution failed"
	}
	var lines []string
	for _, line := range strings.Split(raw, "\n") {
		if t := strings.TrimSpace(line); t != "" {
			lines = append(lines, t)
		}
	}
	text := raw
	if len(lines) > 0 && (strings.Contains(lines[0], "Traceback (most recent call last):") || strings.HasPrefix(lines[0], "monty: Traceback")) {
		text = lines[len(lines)-1]
	} else if len(lines) > 4 {
		text = strings.Join(lines[len(lines)-3:], " | ")
	}
	text = strings.TrimPrefix(text, "monty: ")
	text = strings.TrimPrefix(text, `montygo: external function "call_tool" failed: `)
	text = strings.TrimPrefix(text, `montygo: external function "call_tools_parallel" failed: `)
	text = internalURLRe.ReplaceAllString(text, "[internal]")
	text = bearerRe.ReplaceAllString(text, "Bearer [redacted]")
	if len(text) > limit {
		text = text[:limit] + "..."
	}
	if text == "" {
		return "Tool execution failed"
	}
	return text
}

var (
	sharedRunnerOnce  sync.Once
	sharedRunnerReady = make(chan struct{})
	sharedRunner      *montygo.Runner
	sharedRunnerErr   error
)

func ensureSharedRunner() {
	sharedRunnerOnce.Do(func() {
		// Compile the Monty WASM module once per process asynchronously so startup is immediate (<20ms)
		// and each Execute() call reuses the compiled module with a fresh isolated WASM instance.
		go func() {
			sharedRunner, sharedRunnerErr = montygo.New()
			close(sharedRunnerReady)
		}()
	})
}

type Engine struct {
	exec   *tools.Executor
	cfg    Config
	mu     sync.Mutex
	closed bool
}

func NewEngine(exec *tools.Executor, cfg Config) *Engine {
	if cfg.MaxDuration <= 0 {
		cfg = DefaultConfig(nil)
	}
	ensureSharedRunner()
	return &Engine{
		exec: exec,
		cfg:  cfg,
	}
}

func (e *Engine) Close() error {
	e.mu.Lock()
	e.closed = true
	e.mu.Unlock()
	return nil
}

func (e *Engine) getRunner(ctx context.Context) (*montygo.Runner, error) {
	select {
	case <-sharedRunnerReady:
	case <-ctx.Done():
		return nil, &CodeModeError{Message: "Sandbox startup interrupted", Status: http.StatusRequestTimeout}
	}
	e.mu.Lock()
	closed := e.closed
	e.mu.Unlock()
	if closed {
		return nil, &CodeModeError{Message: "Code Mode engine is closed", Status: http.StatusServiceUnavailable}
	}
	if sharedRunnerErr != nil || sharedRunner == nil {
		msg := "Monty sandbox unavailable"
		if sharedRunnerErr != nil {
			msg += ": " + sharedRunnerErr.Error()
		}
		return nil, &CodeModeError{Message: msg, Status: http.StatusServiceUnavailable}
	}
	return sharedRunner, nil
}

func (e *Engine) CallMetaTool(ctx context.Context, name string, args map[string]any, ident tools.Identity) (map[string]any, error) {
	if args == nil {
		args = map[string]any{}
	}
	switch name {
	case "search":
		return e.Search(args, ident)
	case "execute_readonly":
		return e.ExecuteReadOnly(ctx, args, ident)
	case "execute":
		return e.Execute(ctx, args, ident)
	default:
		return nil, &CodeModeError{Message: "Unknown Code Mode tool: " + name, Status: http.StatusBadRequest}
	}
}

func (e *Engine) ExecuteReadOnly(ctx context.Context, args map[string]any, ident tools.Identity) (map[string]any, error) {
	return e.runSandbox(ctx, args, ident, true)
}

func (e *Engine) Execute(ctx context.Context, args map[string]any, ident tools.Identity) (map[string]any, error) {
	return e.runSandbox(ctx, args, ident, false)
}

type preparedCall struct {
	name     string
	def      tools.ToolDef
	args     map[string]any
	required []string
	mutating bool
}

type reservedCall struct {
	seq int
	preparedCall
}

func (e *Engine) runSandbox(ctx context.Context, args map[string]any, ident tools.Identity, readonly bool) (map[string]any, error) {
	rawCode, ok := args["code"].(string)
	if !ok || strings.TrimSpace(rawCode) == "" {
		return nil, &CodeModeError{Message: "code is required", Status: http.StatusBadRequest}
	}
	if len(rawCode) > e.cfg.MaxCodeBytes {
		return nil, &CodeModeError{Message: fmt.Sprintf("code exceeds %d byte limit", e.cfg.MaxCodeBytes), Status: http.StatusBadRequest}
	}

	runner, err := e.getRunner(ctx)
	if err != nil {
		return nil, err
	}

	effIdent := tools.Identity{
		UID:   ident.UID,
		Email: ident.Email,
	}
	for _, s := range ident.Scopes {
		if readonly && s == "hub:write" {
			continue
		}
		effIdent.Scopes = append(effIdent.Scopes, s)
	}
	enabled := e.exec.DefinitionMap()

	started := time.Now()
	wallCtx, cancel := context.WithTimeout(ctx, e.cfg.MaxWall)
	defer cancel()

	var (
		mu             sync.Mutex
		callsUsed      int
		nextSeq        int
		scopeScopes    []string
		auditEntries   []AuditEntry
		recordedSeqs   = make(map[int]bool)
		stdoutBuilder  strings.Builder
		stdoutOverflow bool
	)

	auditSnapshot := func() []AuditEntry {
		mu.Lock()
		defer mu.Unlock()
		out := append([]AuditEntry(nil), auditEntries...)
		sort.Slice(out, func(i, j int) bool { return out[i].Seq < out[j].Seq })
		return out
	}

	recordAudit := func(seq int, name string, mutating bool, status int, ok bool, durMS int64) {
		mu.Lock()
		defer mu.Unlock()
		if recordedSeqs[seq] {
			return
		}
		recordedSeqs[seq] = true
		auditEntries = append(auditEntries, AuditEntry{
			Seq: seq, Name: name, Mutating: mutating, Status: status, OK: ok, DurationMS: durMS,
		})
	}

	boundedStdout := func() string {
		mu.Lock()
		defer mu.Unlock()
		s := stdoutBuilder.String()
		if len(s) > e.cfg.MaxStdoutBytes {
			return s[:e.cfg.MaxStdoutBytes] + "\n[truncated]"
		}
		if stdoutOverflow {
			return s + "\n[truncated]"
		}
		return s
	}

	prepareCall := func(rawName any, rawParams any) (preparedCall, error) {
		if wallCtx.Err() != nil {
			return preparedCall{}, fmt.Errorf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
		}
		nameStr, ok := rawName.(string)
		if !ok || strings.TrimSpace(nameStr) == "" {
			return preparedCall{}, errors.New("call_tool name must be a non-empty string")
		}
		toolName := strings.TrimSpace(nameStr)
		if metaToolNames[toolName] {
			return preparedCall{}, errors.New("Code Mode meta-tool cannot be called inside execute: " + toolName)
		}
		def, exists := enabled[toolName]
		if !exists {
			return preparedCall{}, errors.New("Unknown or disabled tool: " + toolName)
		}
		var callArgs map[string]any
		switch p := rawParams.(type) {
		case nil:
			callArgs = map[string]any{}
		case map[string]any:
			callArgs = normalizeJSONMap(p)
		default:
			return preparedCall{}, errors.New("call_tool params must be a dict or None")
		}
		if readonly {
			if rej := tools.CheckReadOnlyCall(toolName, def, callArgs); rej != "" {
				return preparedCall{}, errors.New(rej)
			}
		}
		var missing []string
		for _, reqScope := range def.Scopes {
			if !slices.Contains(effIdent.Scopes, reqScope) {
				missing = append(missing, reqScope)
			}
		}
		if len(missing) > 0 {
			mu.Lock()
			scopeScopes = append([]string(nil), def.Scopes...)
			mu.Unlock()
			return preparedCall{}, fmt.Errorf("insufficient_scope: missing %s", strings.Join(missing, ", "))
		}
		return preparedCall{
			name:     toolName,
			def:      def,
			args:     callArgs,
			required: def.Scopes,
			mutating: tools.IsMutatingCall(toolName, def, callArgs),
		}, nil
	}

	reserveSpecs := func(specs []preparedCall) ([]reservedCall, error) {
		mu.Lock()
		defer mu.Unlock()
		if callsUsed+len(specs) > e.cfg.MaxToolCalls {
			return nil, fmt.Errorf("Tool call limit exceeded (max %d calls per execution)", e.cfg.MaxToolCalls)
		}
		out := make([]reservedCall, len(specs))
		for i, sp := range specs {
			callsUsed++
			nextSeq++
			out[i] = reservedCall{seq: nextSeq, preparedCall: sp}
		}
		return out, nil
	}

	execReserved := func(rc reservedCall) (any, error) {
		if wallCtx.Err() != nil {
			recordAudit(rc.seq, rc.name, rc.mutating, http.StatusRequestTimeout, false, 0)
			return nil, fmt.Errorf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
		}
		t0 := time.Now()
		res, err := e.exec.CallTool(wallCtx, rc.name, rc.args, effIdent)
		dur := time.Since(t0).Milliseconds()
		if err != nil {
			status := http.StatusBadRequest
			msg := err.Error()
			var te *tools.ToolError
			if errors.As(err, &te) {
				status = te.Status
				msg = te.Message
			}
			if errors.Is(err, context.DeadlineExceeded) || wallCtx.Err() != nil {
				status = http.StatusRequestTimeout
				msg = fmt.Sprintf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
			}
			recordAudit(rc.seq, rc.name, rc.mutating, status, false, dur)
			san := SanitizeError(msg, 320)
			if status == http.StatusForbidden {
				if readonly {
					return nil, errors.New(san + "; call execute instead.")
				}
				mu.Lock()
				scopeScopes = uniqueStrings(append(append([]string(nil), rc.required...), "hub:write"))
				mu.Unlock()
				return nil, errors.New("insufficient_scope: " + san)
			}
			return nil, errors.New(san)
		}
		recordAudit(rc.seq, rc.name, rc.mutating, http.StatusOK, true, dur)
		return normalizeJSONAny(res), nil
	}

	externalHandler := func(_ context.Context, call *montygo.FunctionCall) (any, error) {
		switch call.Name {
		case "call_tool":
			spec, err := prepareCall(call.Args["name"], call.Args["params"])
			if err != nil {
				return nil, err
			}
			resList, err := reserveSpecs([]preparedCall{spec})
			if err != nil {
				return nil, err
			}
			return execReserved(resList[0])
		case "call_tools_parallel":
			if wallCtx.Err() != nil {
				return nil, fmt.Errorf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
			}
			rawCalls, ok := call.Args["calls"].([]any)
			if !ok {
				return nil, errors.New("call_tools_parallel requires a list of call objects")
			}
			if len(rawCalls) == 0 {
				return []any{}, nil
			}
			specs := make([]preparedCall, 0, len(rawCalls))
			for _, item := range rawCalls {
				var itemName, itemParams any
				switch m := item.(type) {
				case map[string]any:
					for k := range m {
						if k != "name" && k != "params" {
							return nil, fmt.Errorf("call_tools_parallel item has unsupported key: %s", k)
						}
					}
					if _, hasName := m["name"]; !hasName {
						return nil, errors.New("call_tools_parallel item requires name")
					}
					itemName = m["name"]
					itemParams = m["params"]
				case []any:
					if len(m) < 1 || len(m) > 2 {
						return nil, errors.New(`Each call_tools_parallel item must be {"name": ..., "params": {...}}`)
					}
					itemName = m[0]
					if len(m) == 2 {
						itemParams = m[1]
					}
				default:
					return nil, errors.New(`Each call_tools_parallel item must be {"name": ..., "params": {...}}`)
				}
				sp, perr := prepareCall(itemName, itemParams)
				if perr != nil {
					return nil, perr
				}
				specs = append(specs, sp)
			}

			reserved, err := reserveSpecs(specs)
			if err != nil {
				return nil, err
			}

			workers := min(e.cfg.MaxParallelWorkers, len(reserved))
			sem := make(chan struct{}, workers)
			results := make([]any, len(reserved))
			errs := make([]error, len(reserved))
			startTimes := make([]time.Time, len(reserved))
			var stMu sync.Mutex

			doneAll := make(chan struct{})
			var wg sync.WaitGroup
			for idx, rc := range reserved {
				wg.Add(1)
				go func(i int, item reservedCall) {
					defer wg.Done()
					select {
					case sem <- struct{}{}:
						defer func() { <-sem }()
					case <-wallCtx.Done():
						recordAudit(item.seq, item.name, item.mutating, http.StatusRequestTimeout, false, 0)
						errs[i] = fmt.Errorf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
						return
					}
					stMu.Lock()
					startTimes[i] = time.Now()
					stMu.Unlock()
					val, cerr := execReserved(item)
					results[i] = val
					errs[i] = cerr
				}(idx, rc)
			}
			go func() {
				wg.Wait()
				close(doneAll)
			}()

			select {
			case <-doneAll:
				for _, cerr := range errs {
					if cerr != nil {
						return nil, cerr
					}
				}
				return results, nil
			case <-wallCtx.Done():
				// Give in-flight workers briefly to flush completed audit records
				select {
				case <-doneAll:
				case <-time.After(50 * time.Millisecond):
				}
				stMu.Lock()
				now := time.Now()
				for i, item := range reserved {
					if !startTimes[i].IsZero() {
						recordAudit(item.seq, item.name, item.mutating, http.StatusRequestTimeout, false, now.Sub(startTimes[i]).Milliseconds())
					} else {
						recordAudit(item.seq, item.name, item.mutating, http.StatusRequestTimeout, false, 0)
					}
				}
				stMu.Unlock()
				return nil, fmt.Errorf("TimeoutError: Execution wall-clock limit exceeded (%gs)", e.cfg.MaxWall.Seconds())
			}
		default:
			return nil, fmt.Errorf("unknown external function: %s", call.Name)
		}
	}

	out, runErr := runner.Execute(
		wallCtx,
		rawCode,
		nil,
		montygo.WithExternalFunc(
			externalHandler,
			montygo.Func("call_tool", "name", "params"),
			montygo.Func("call_tools_parallel", "calls"),
		),
		montygo.WithPrintFunc(func(s string) {
			mu.Lock()
			defer mu.Unlock()
			if stdoutBuilder.Len() >= e.cfg.MaxStdoutBytes {
				stdoutOverflow = true
				return
			}
			rem := e.cfg.MaxStdoutBytes - stdoutBuilder.Len()
			if len(s) > rem {
				stdoutBuilder.WriteString(s[:rem])
				stdoutOverflow = true
			} else {
				stdoutBuilder.WriteString(s)
			}
		}),
		montygo.WithLimits(montygo.Limits{
			MaxMemoryBytes:    e.cfg.MaxMemoryBytes,
			MaxDuration:       min(e.cfg.MaxDuration, e.cfg.MaxWall),
			MaxRecursionDepth: e.cfg.MaxRecursionDepth,
			MaxSuspensions:    uint32(e.cfg.MaxToolCalls*2 + 50),
		}),
	)

	durationMS := time.Since(started).Milliseconds()
	stdoutStr := boundedStdout()
	auditSnap := auditSnapshot()
	if auditSnap == nil {
		auditSnap = []AuditEntry{}
	}

	if runErr != nil {
		mu.Lock()
		savedScopes := scopeScopes
		mu.Unlock()
		rawErr := runErr.Error()
		if len(savedScopes) > 0 && strings.Contains(rawErr, "insufficient_scope") {
			return nil, &InsufficientScopeError{
				CodeModeError: CodeModeError{
					Message:    "The connection lacks a required scope",
					Status:     http.StatusForbidden,
					ToolCalls:  auditSnap,
					DurationMS: durationMS,
					Stdout:     stdoutStr,
				},
				Scopes: savedScopes,
			}
		}

		cleanMsg := SanitizeError(rawErr, 320)
		low := strings.ToLower(rawErr)
		if strings.Contains(rawErr, "SyntaxError:") {
			if strings.Contains(low, "return") || strings.Contains(low, "await") {
				cleanMsg += " (note: call_tool is synchronous; leave the final expression without async/await)"
			}
			cleanMsg = "Syntax error: " + cleanMsg
		} else if strings.Contains(low, "can't be awaited") {
			cleanMsg += " (note: call_tool is synchronous; do not use await)"
		}

		isTimeout := wallCtx.Err() != nil ||
			strings.Contains(rawErr, "TimeoutError") ||
			strings.Contains(low, "wall-clock limit") ||
			strings.Contains(low, "time limit") ||
			strings.Contains(low, "timed out") ||
			time.Since(started) >= e.cfg.MaxWall

		status := http.StatusBadRequest
		if isTimeout {
			status = http.StatusRequestTimeout
		}
		return nil, &CodeModeError{
			Message:    cleanMsg,
			Status:     status,
			ToolCalls:  auditSnap,
			DurationMS: durationMS,
			Stdout:     stdoutStr,
		}
	}

	normResult := normalizeJSONAny(out)
	resp := map[string]any{
		"result":          normResult,
		"tool_calls":      auditSnap,
		"tool_call_count": len(auditSnap),
		"duration_ms":     durationMS,
	}
	if stdoutStr != "" {
		resp["stdout"] = stdoutStr
	}
	if normResult == nil && stdoutStr == "" {
		resp["hint"] = "Script returned None; place your compact result dict/list as the final expression (no top-level return)."
	}
	return resp, nil
}

func normalizeJSONMap(m map[string]any) map[string]any {
	b, err := json.Marshal(m)
	if err != nil {
		return m
	}
	var out map[string]any
	if json.Unmarshal(b, &out) == nil && out != nil {
		return out
	}
	return m
}

func normalizeJSONAny(v any) any {
	if v == nil {
		return nil
	}
	b, err := json.Marshal(v)
	if err != nil {
		return fmt.Sprint(v)
	}
	var out any
	if json.Unmarshal(b, &out) == nil {
		return out
	}
	return fmt.Sprint(v)
}

func uniqueStrings(items []string) []string {
	seen := make(map[string]bool, len(items))
	var out []string
	for _, s := range items {
		if s != "" && !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}
