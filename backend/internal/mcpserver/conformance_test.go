package mcpserver

import (
	"bytes"
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"agent-hub/internal/codemode"
	"agent-hub/internal/mcpauth"
	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
	"agent-hub/internal/tools"
)

type workerRewriteRT struct{ target string }

func (rt workerRewriteRT) RoundTrip(r *http.Request) (*http.Response, error) {
	clone := r.Clone(r.Context())
	clone.URL.Scheme = "http"
	clone.URL.Host = strings.TrimPrefix(rt.target, "http://")
	clone.RequestURI = ""
	return http.DefaultTransport.RoundTrip(clone)
}

type bearerRT struct {
	token string
	base  http.RoundTripper
}

func (b bearerRT) RoundTrip(r *http.Request) (*http.Response, error) {
	clone := r.Clone(r.Context())
	if b.token != "" {
		clone.Header.Set("Authorization", "Bearer "+b.token)
	}
	base := b.base
	if base == nil {
		base = http.DefaultTransport
	}
	return base.RoundTrip(clone)
}

func signFirebaseJWT(t *testing.T, priv *rsa.PrivateKey, kid, projectID, uid, email string) string {
	t.Helper()
	now := time.Now().Unix()
	hdr, _ := json.Marshal(map[string]string{"alg": "RS256", "kid": kid})
	pay, _ := json.Marshal(map[string]any{
		"iss":            "https://securetoken.google.com/" + projectID,
		"aud":            projectID,
		"exp":            now + 600,
		"iat":            now - 10,
		"auth_time":      now - 10,
		"sub":            uid,
		"email":          email,
		"email_verified": true,
		"firebase":       map[string]any{"sign_in_provider": "google.com"},
	})
	signingInput := base64.RawURLEncoding.EncodeToString(hdr) + "." + base64.RawURLEncoding.EncodeToString(pay)
	sum := sha256.Sum256([]byte(signingInput))
	sig, err := rsa.SignPKCS1v15(rand.Reader, priv, crypto.SHA256, sum[:])
	if err != nil {
		t.Fatal(err)
	}
	return signingInput + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func encodeJWKS(kid string, pub *rsa.PublicKey) []byte {
	b, _ := json.Marshal(map[string]any{
		"keys": []map[string]string{{
			"kty": "RSA",
			"kid": kid,
			"n":   base64.RawURLEncoding.EncodeToString(pub.N.Bytes()),
			"e":   base64.RawURLEncoding.EncodeToString([]byte{1, 0, 1}),
		}},
	})
	return b
}

func issueOAuthTokensViaHTTP(t *testing.T, baseURL string, priv *rsa.PrivateKey, projectID, scopes string) (clientID, accessToken, refreshToken string) {
	t.Helper()
	regBody, _ := json.Marshal(map[string]any{
		"client_name":   "Conformance Client",
		"redirect_uris": []string{mcpauth.ClaudeRedirect},
		"grant_types":   []string{"authorization_code", "refresh_token"},
	})
	regResp, err := http.Post(baseURL+"/register", "application/json", bytes.NewReader(regBody))
	if err != nil || regResp.StatusCode != http.StatusCreated {
		t.Fatalf("/register failed: %v %+v", err, regResp)
	}
	var regDoc map[string]any
	_ = json.NewDecoder(regResp.Body).Decode(&regDoc)
	regResp.Body.Close()
	clientID = regDoc["client_id"].(string)

	verifier := "conformance-pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz"
	sum := sha256.Sum256([]byte(verifier))
	challenge := base64.RawURLEncoding.EncodeToString(sum[:])

	noFollow := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	authURL := baseURL + "/authorize?" + url.Values{
		"client_id":             {clientID},
		"redirect_uri":          {mcpauth.ClaudeRedirect},
		"response_type":         {"code"},
		"state":                 {"state-conformance-1"},
		"code_challenge":        {challenge},
		"code_challenge_method": {"S256"},
		"resource":              {"https://hub.example/mcp"},
		"scope":                 {scopes},
	}.Encode()
	authResp, err := noFollow.Get(authURL)
	if err != nil || authResp.StatusCode != http.StatusFound {
		t.Fatalf("/authorize failed: %v %+v", err, authResp)
	}
	loc, _ := url.Parse(authResp.Header.Get("Location"))
	authResp.Body.Close()
	requestID := loc.Query().Get("request_id")
	if requestID == "" {
		t.Fatalf("missing request_id in consent redirect %q", loc.String())
	}

	idTok := signFirebaseJWT(t, priv, "kid-conf", projectID, "uid-owner", "owner@example.com")
	approveBody, _ := json.Marshal(map[string]any{
		"request_id": requestID,
		"id_token":   idTok,
		"approved":   true,
	})
	appResp, err := http.Post(baseURL+"/oauth/consent", "application/json", bytes.NewReader(approveBody))
	if err != nil || appResp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(appResp.Body)
		appResp.Body.Close()
		t.Fatalf("/oauth/consent failed: %d %s (%v)", appResp.StatusCode, raw, err)
	}
	var appDoc map[string]string
	_ = json.NewDecoder(appResp.Body).Decode(&appDoc)
	appResp.Body.Close()

	redirURL, _ := url.Parse(appDoc["redirect_url"])
	code := redirURL.Query().Get("code")
	if code == "" {
		t.Fatalf("missing authorization code in %q", appDoc["redirect_url"])
	}

	form := url.Values{
		"grant_type":    {"authorization_code"},
		"code":          {code},
		"client_id":     {clientID},
		"redirect_uri":  {mcpauth.ClaudeRedirect},
		"code_verifier": {verifier},
		"resource":      {"https://hub.example/mcp"},
	}.Encode()
	tokResp, err := http.Post(baseURL+"/token", "application/x-www-form-urlencoded", strings.NewReader(form))
	if err != nil || tokResp.StatusCode != http.StatusOK {
		raw, _ := io.ReadAll(tokResp.Body)
		tokResp.Body.Close()
		t.Fatalf("/token failed: %d %s (%v)", tokResp.StatusCode, raw, err)
	}
	var tokDoc map[string]any
	_ = json.NewDecoder(tokResp.Body).Decode(&tokDoc)
	tokResp.Body.Close()
	return clientID, tokDoc["access_token"].(string), tokDoc["refresh_token"].(string)
}

func setupConformanceServer(t *testing.T, codeModeEnabled bool) (*Server, *httptest.Server, *rsa.PrivateKey, *mcpauth.Store) {
	t.Helper()
	tmp := t.TempDir()
	projDir := filepath.Join(tmp, "repo")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	_ = os.WriteFile(filepath.Join(projDir, "README.md"), []byte("# Conformance\n"), 0o644)

	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		t.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		INSERT INTO projects VALUES ('p1', 'Conformance Repo', '` + filepath.ToSlash(projDir) + `', 'main', '2026-11-23T00:00:00Z');
	`)
	if err != nil {
		t.Fatal(err)
	}
	tdb.Close()

	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	jwksSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(encodeJWKS("kid-conf", &priv.PublicKey))
	}))
	t.Cleanup(jwksSrv.Close)

	cmFlag := "false"
	if codeModeEnabled {
		cmFlag = "true"
	}
	cfg, err := mcpauth.ParseConfig([]byte(`{
		"issuer": "https://hub.example",
		"allowed_emails": ["owner@example.com"],
		"firebase": {"projectId": "proj-conf", "apiKey": "key-conf"},
		"db_path": "` + filepath.ToSlash(filepath.Join(tmp, "mcp.sqlite3")) + `",
		"listen_host": "127.0.0.1",
		"listen_port": 8791,
		"code_mode": ` + cmFlag + `
	}`))
	if err != nil {
		t.Fatal(err)
	}

	verifier := mcpauth.NewIdentityVerifier(cfg.Firebase, cfg.AllowedEmails, mcpauth.NewJWKCache(jwksSrv.URL, time.Hour, jwksSrv.Client()))
	authStore, err := mcpauth.OpenStore(cfg, verifier)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = authStore.Close() })

	roStore := store.Open(store.Config{TasksDBPath: tasksDB})
	t.Cleanup(func() { _ = roStore.Close() })

	workerSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/internal/mcp/events":
			var req struct {
				Method   string         `json:"method"`
				Params   map[string]any `json:"params"`
				Identity map[string]any `json:"identity"`
			}
			_ = json.NewDecoder(r.Body).Decode(&req)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"catalog":       []map[string]any{{"name": "agent.finished"}},
				"subscriptions": []any{},
				"method":        req.Method,
			})
		case "/api/conversations":
			t.Fatal("mutating worker route unexpectedly reached by read-only call")
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(workerSrv.Close)
	workerClient := &http.Client{Transport: workerRewriteRT{target: workerSrv.URL}}

	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	execObj := tools.NewExecutor(tools.Config{
		RootDir:           rootDir,
		HomeDir:           tmp,
		FileAccess:        true,
		ShellAccess:       true,
		WorkspacesEnabled: true,
		CodeModeEnabled:   codeModeEnabled,
	}, roStore, workerClient, metrics.New(), func() int64 { return 0 })

	var cm *codemode.Engine
	if codeModeEnabled {
		cm = codemode.NewEngine(execObj, codemode.DefaultConfig(nil))
		t.Cleanup(func() { _ = cm.Close() })
	}

	authHTTP := mcpauth.NewHTTPHandler(authStore, cfg, filepath.Join(rootDir, "vendor", "firebase"))
	srv := New(cfg, authStore, authHTTP, execObj, cm, workerClient)
	ts := httptest.NewServer(srv.Handler)
	t.Cleanup(ts.Close)
	return srv, ts, priv, authStore
}

func TestMCPConformanceStreamableVersionsOAuthAndStepUp(t *testing.T) {
	_, ts, priv, authStore := setupConformanceServer(t, true)
	ctx := context.Background()

	// 1. Unauthenticated /mcp returns 401 with resource_metadata WWW-Authenticate
	unauthResp, err := http.Post(ts.URL+"/mcp", "application/json", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"initialize"}`))
	if err != nil {
		t.Fatal(err)
	}
	unauthResp.Body.Close()
	if unauthResp.StatusCode != http.StatusUnauthorized || !strings.Contains(unauthResp.Header.Get("WWW-Authenticate"), "oauth-protected-resource") {
		t.Fatalf("expected 401 + resource_metadata, got %d %q", unauthResp.StatusCode, unauthResp.Header.Get("WWW-Authenticate"))
	}

	// 2. Evil Origin rejected with 403
	evilReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":1,"method":"ping"}`))
	evilReq.Header.Set("Origin", "https://evil.example")
	evilReq.Header.Set("Content-Type", "application/json")
	evilResp, err := http.DefaultClient.Do(evilReq)
	if err != nil {
		t.Fatal(err)
	}
	evilResp.Body.Close()
	if evilResp.StatusCode != http.StatusForbidden {
		t.Fatalf("expected 403 for untrusted Origin, got %d", evilResp.StatusCode)
	}

	// 3. Issue hub:read-only token + hub:read+hub:write token via full HTTP DCR/PKCE/Consent flow
	clientID, roAccess, roRefresh := issueOAuthTokensViaHTTP(t, ts.URL, priv, "proj-conf", "hub:read")
	_, rwAccess, _ := issueOAuthTokensViaHTTP(t, ts.URL, priv, "proj-conf", "hub:read hub:write")

	// Verify refresh rotation + replay detection via HTTP /token
	refForm := url.Values{
		"grant_type":    {"refresh_token"},
		"refresh_token": {roRefresh},
		"client_id":     {clientID},
		"resource":      {"https://hub.example/mcp"},
	}.Encode()
	refResp, err := http.Post(ts.URL+"/token", "application/x-www-form-urlencoded", strings.NewReader(refForm))
	if err != nil || refResp.StatusCode != http.StatusOK {
		t.Fatalf("refresh via HTTP failed: %v %+v", err, refResp)
	}
	var refDoc map[string]any
	_ = json.NewDecoder(refResp.Body).Decode(&refDoc)
	refResp.Body.Close()
	roAccess2 := refDoc["access_token"].(string)

	// Replaying old refresh token revokes grant
	repResp, err := http.Post(ts.URL+"/token", "application/x-www-form-urlencoded", strings.NewReader(refForm))
	if err != nil {
		t.Fatal(err)
	}
	repResp.Body.Close()
	if repResp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 invalid_grant on refresh replay, got %d", repResp.StatusCode)
	}
	if _, err := authStore.VerifyAccess(ctx, roAccess2, mcpauth.ScopeRead); err == nil {
		t.Fatal("expected rotated access token to be revoked after refresh replay")
	}
	if _, err := authStore.VerifyAccess(ctx, roAccess, mcpauth.ScopeRead); err == nil {
		t.Fatal("expected original access token to be revoked after refresh replay")
	}

	// Fresh read-only token for step-up checks
	_, roAccessFresh, _ := issueOAuthTokensViaHTTP(t, ts.URL, priv, "proj-conf", "hub:read")

	// 4. Verify Streamable HTTP client conformance on BOTH 2026-07-28 (default) and 2025-11-25
	versions := []struct {
		label   string
		opts    *mcp.ClientSessionOptions
		wantVer string
	}{
		{"2026-07-28", nil, "2026-07-28"},
		{"2025-11-25", &mcp.ClientSessionOptions{ProtocolVersion: "2025-11-25"}, "2025-11-25"},
	}

	for _, tc := range versions {
		t.Run(tc.label, func(t *testing.T) {
			httpClient := &http.Client{Transport: bearerRT{token: rwAccess}}
			client := mcp.NewClient(&mcp.Implementation{Name: "conformance-client", Version: "1.0"}, nil)
			session, err := client.Connect(ctx, &mcp.StreamableClientTransport{
				Endpoint:             ts.URL + "/mcp",
				HTTPClient:           httpClient,
				DisableStandaloneSSE: true,
			}, tc.opts)
			if err != nil {
				t.Fatalf("Connect(%s) failed: %v", tc.label, err)
			}
			defer session.Close()

			initRes := session.InitializeResult()
			if initRes.ProtocolVersion != tc.wantVer {
				t.Fatalf("protocolVersion = %q, want %q", initRes.ProtocolVersion, tc.wantVer)
			}
			if _, ok := initRes.Capabilities.Experimental["events"]; !ok {
				t.Fatalf("missing capabilities.experimental.events: %+v", initRes.Capabilities)
			}

			if tc.wantVer != "2026-07-28" {
				if err := session.Ping(ctx, nil); err != nil {
					t.Fatalf("Ping(%s) failed: %v", tc.label, err)
				}
			}

			toolsRes, err := session.ListTools(ctx, nil)
			if err != nil {
				t.Fatalf("ListTools(%s) failed: %v", tc.label, err)
			}
			if len(toolsRes.Tools) != 3 {
				t.Fatalf("expected 3 Code Mode meta-tools, got %d", len(toolsRes.Tools))
			}

			searchRes, err := session.CallTool(ctx, &mcp.CallToolParams{
				Name:      "search",
				Arguments: map[string]any{"query": "list_projects", "include_schemas": true},
			})
			if err != nil || searchRes.IsError {
				t.Fatalf("search failed: err=%v res=%+v", err, searchRes)
			}

			roRes, err := session.CallTool(ctx, &mcp.CallToolParams{
				Name: "execute_readonly",
				Arguments: map[string]any{
					"code": `rows = call_tools_parallel([{"name": "list_projects"}, {"name": "get_profile"}])
{"count": len(rows[0]["projects"]), "email": rows[1]["email"]}`,
				},
			})
			if err != nil || roRes.IsError {
				t.Fatalf("execute_readonly failed: err=%v res=%+v", err, roRes)
			}

			// Read-only isolation must block mutating call_tool even with hub:write token
			blockedRes, err := session.CallTool(ctx, &mcp.CallToolParams{
				Name: "execute_readonly",
				Arguments: map[string]any{
					"code": `call_tool("start_conversation", {"project_id": "p1", "prompt": "blocked"})`,
				},
			})
			if err != nil || !blockedRes.IsError {
				t.Fatalf("expected execute_readonly to return IsError for mutation, err=%v res=%+v", err, blockedRes)
			}

			// Verify raw JSON-RPC handshake exposes top-level capabilities.events == {}
			rawBody := `{
				"jsonrpc":"2.0","id":99,"method":"initialize",
				"params":{"protocolVersion":"` + tc.wantVer + `","capabilities":{},"clientInfo":{"name":"raw","version":"1.0"}}
			}`
			if tc.wantVer == "2026-07-28" {
				rawBody = `{
					"jsonrpc":"2.0","id":99,"method":"server/discover",
					"params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientInfo":{"name":"raw","version":"1.0"},"io.modelcontextprotocol/clientCapabilities":{}}}
				}`
			}
			rawInitReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(rawBody))
			rawInitReq.Header.Set("Authorization", "Bearer "+rwAccess)
			rawInitReq.Header.Set("Content-Type", "application/json")
			rawInitReq.Header.Set("Accept", "application/json, text/event-stream")
			if tc.wantVer == "2026-07-28" {
				rawInitReq.Header.Set("MCP-Protocol-Version", "2026-07-28")
				rawInitReq.Header.Set("Mcp-Method", "server/discover")
			}
			rawInitResp, err := http.DefaultClient.Do(rawInitReq)
			if err != nil {
				t.Fatal(err)
			}
			var rpcDoc map[string]any
			_ = json.NewDecoder(rawInitResp.Body).Decode(&rpcDoc)
			rawInitResp.Body.Close()
			resMap, ok := rpcDoc["result"].(map[string]any)
			if !ok {
				t.Fatalf("raw handshake (%s) status=%d missing result: %+v", tc.wantVer, rawInitResp.StatusCode, rpcDoc)
			}
			caps, _ := resMap["capabilities"].(map[string]any)
			if _, ok := caps["events"]; !ok {
				t.Fatalf("raw handshake (%s) missing result.capabilities.events: %+v", tc.wantVer, rpcDoc)
			}
		})
	}

	// 5. OAuth step-up: hub:read-only calling execute receives HTTP 403 + WWW-Authenticate scope="hub:read hub:write"
	stepReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{
		"jsonrpc":"2.0","id":7,"method":"tools/call",
		"params":{"name":"execute","arguments":{"code":"1+1"}}
	}`))
	stepReq.Header.Set("Authorization", "Bearer "+roAccessFresh)
	stepReq.Header.Set("Content-Type", "application/json")
	stepResp, err := http.DefaultClient.Do(stepReq)
	if err != nil {
		t.Fatal(err)
	}
	stepResp.Body.Close()
	if stepResp.StatusCode != http.StatusForbidden || !strings.Contains(stepResp.Header.Get("WWW-Authenticate"), mcpauth.ScopeWrite) {
		t.Fatalf("expected 403 step-up with hub:write, got %d %q", stepResp.StatusCode, stepResp.Header.Get("WWW-Authenticate"))
	}

	// 6. MCP Events forwarding & step-up
	evListReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":8,"method":"events/list","params":{}}`))
	evListReq.Header.Set("Authorization", "Bearer "+roAccessFresh)
	evListReq.Header.Set("Content-Type", "application/json")
	evListResp, err := http.DefaultClient.Do(evListReq)
	if err != nil || evListResp.StatusCode != http.StatusOK {
		t.Fatalf("events/list failed: %v %+v", err, evListResp)
	}
	var evDoc map[string]any
	_ = json.NewDecoder(evListResp.Body).Decode(&evDoc)
	evListResp.Body.Close()
	if evDoc["result"] == nil {
		t.Fatalf("expected events/list result from worker bridge, got %+v", evDoc)
	}

	evSubReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/mcp", strings.NewReader(`{"jsonrpc":"2.0","id":9,"method":"events/subscribe","params":{}}`))
	evSubReq.Header.Set("Authorization", "Bearer "+roAccessFresh)
	evSubReq.Header.Set("Content-Type", "application/json")
	evSubResp, err := http.DefaultClient.Do(evSubReq)
	if err != nil {
		t.Fatal(err)
	}
	evSubResp.Body.Close()
	if evSubResp.StatusCode != http.StatusForbidden || !strings.Contains(evSubResp.Header.Get("WWW-Authenticate"), mcpauth.ScopeWrite) {
		t.Fatalf("expected 403 step-up for events/subscribe, got %d %q", evSubResp.StatusCode, evSubResp.Header.Get("WWW-Authenticate"))
	}

	// 7. Non-Code-Mode direct server registers full Go tool catalog
	_, directTS, directPriv, _ := setupConformanceServer(t, false)
	directClient := mcp.NewClient(&mcp.Implementation{Name: "direct-client", Version: "1.0"}, nil)
	directSess, err := directClient.Connect(ctx, &mcp.StreamableClientTransport{
		Endpoint:             directTS.URL + "/mcp",
		HTTPClient:           &http.Client{Transport: bearerRT{token: rwAccess}},
		DisableStandaloneSSE: true,
	}, nil)
	if err == nil {
		t.Fatalf("unexpectedly verified token signed by other store")
	}
	_ = directSess

	_, directAccess, _ := issueOAuthTokensViaHTTP(t, directTS.URL, directPriv, "proj-conf", "hub:read")
	directSess, err = directClient.Connect(ctx, &mcp.StreamableClientTransport{
		Endpoint:             directTS.URL + "/mcp",
		HTTPClient:           &http.Client{Transport: bearerRT{token: directAccess}},
		DisableStandaloneSSE: true,
	}, nil)
	if err != nil {
		t.Fatalf("direct Connect failed: %v", err)
	}
	defer directSess.Close()
	directTools, err := directSess.ListTools(ctx, nil)
	if err != nil || len(directTools.Tools) < 50 {
		t.Fatalf("expected >=50 direct tools, got err=%v count=%d", err, len(directTools.Tools))
	}
	projCall, err := directSess.CallTool(ctx, &mcp.CallToolParams{Name: "list_projects"})
	if err != nil || projCall.IsError {
		t.Fatalf("direct list_projects failed: err=%v res=%+v", err, projCall)
	}
}
