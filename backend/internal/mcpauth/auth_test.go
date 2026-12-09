package mcpauth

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
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testConfig(t *testing.T, dbPath string) *Config {
	t.Helper()
	cfg, err := ParseConfig([]byte(`{
		"issuer": "https://hub.example.com",
		"allowed_emails": ["Owner@Example.com", "Partner@Example.com"],
		"firebase": {"projectId": "proj-1", "apiKey": "key-1"},
		"cimd_allowed_hosts": ["claude.ai", "chatgpt.com"],
		"db_path": "` + filepath.ToSlash(dbPath) + `",
		"listen_host": "127.0.0.1",
		"listen_port": 8791
	}`))
	if err != nil {
		t.Fatalf("ParseConfig failed: %v", err)
	}
	return cfg
}

func signTestIDToken(t *testing.T, priv *rsa.PrivateKey, kid string, claims map[string]any) string {
	t.Helper()
	hdrJSON, _ := json.Marshal(map[string]string{"alg": "RS256", "kid": kid})
	payJSON, _ := json.Marshal(claims)
	h := base64.RawURLEncoding.EncodeToString(hdrJSON)
	p := base64.RawURLEncoding.EncodeToString(payJSON)
	signingInput := h + "." + p
	sum := sha256.Sum256([]byte(signingInput))
	sig, err := rsa.SignPKCS1v15(rand.Reader, priv, crypto.SHA256, sum[:])
	if err != nil {
		t.Fatal(err)
	}
	return signingInput + "." + base64.RawURLEncoding.EncodeToString(sig)
}

func jwksJSON(t *testing.T, kid string, pub *rsa.PublicKey) []byte {
	t.Helper()
	eBytes := []byte{1, 0, 1}
	doc := map[string]any{
		"keys": []map[string]string{
			{
				"kty": "RSA",
				"kid": kid,
				"n":   base64.RawURLEncoding.EncodeToString(pub.N.Bytes()),
				"e":   base64.RawURLEncoding.EncodeToString(eBytes),
			},
		},
	}
	b, _ := json.Marshal(doc)
	return b
}

func TestConfigValidation(t *testing.T) {
	cases := []string{
		`{"issuer":"http://hub.example.com","allowed_emails":["fixture-fb98d44ad7@example.test"],"firebase":{"projectId":"p","apiKey":"k"}}`,
		`{"issuer":"https://hub.example.com/sub","allowed_emails":["fixture-fb98d44ad7@example.test"],"firebase":{"projectId":"p","apiKey":"k"}}`,
		`{"issuer":"https://hub.example.com","resource":"https://hub.example.com/other","allowed_emails":["fixture-fb98d44ad7@example.test"],"firebase":{"projectId":"p","apiKey":"k"}}`,
		`{"issuer":"https://hub.example.com","allowed_emails":[],"firebase":{"projectId":"p","apiKey":"k"}}`,
		`{"issuer":"https://hub.example.com","allowed_emails":["fixture-fb98d44ad7@example.test"],"firebase":{"projectId":"","apiKey":"k"}}`,
	}
	for i, raw := range cases {
		if _, err := ParseConfig([]byte(raw)); err == nil {
			t.Fatalf("case %d unexpectedly succeeded: %s", i, raw)
		}
	}
}

func TestDCRAndGeminiConfidentialClientAndCIMD(t *testing.T) {
	ctx := context.Background()
	dbPath := filepath.Join(t.TempDir(), "mcp.sqlite3")
	cfg := testConfig(t, dbPath)
	store, err := OpenStore(cfg, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	// Gemini confidential client with 6 official callback URIs
	geminiRedirects := []any{
		"https://oauth-redirect.googleusercontent.com/r/abc123456789xyz",
		"https://oauth-redirect-test.googleusercontent.com/a/abc123456789xyz",
		"https://oauth-redirect-sandbox.googleusercontent.com/r/abc123456789xyz",
	}
	reg, err := store.RegisterClient(ctx, map[string]any{
		"client_name":                "Gemini",
		"redirect_uris":              geminiRedirects,
		"grant_types":                []any{"authorization_code", "refresh_token"},
		"response_types":             []any{"code"},
		"token_endpoint_auth_method": "client_secret_post",
	})
	if err != nil {
		t.Fatalf("Gemini DCR failed: %v", err)
	}
	cid := reg["client_id"].(string)
	csecret, ok := reg["client_secret"].(string)
	if !ok || csecret == "" {
		t.Fatalf("expected confidential client_secret, got %v", reg)
	}
	if err := store.AuthenticateClient(ctx, cid, csecret); err != nil {
		t.Fatalf("valid confidential auth failed: %v", err)
	}
	if err := store.AuthenticateClient(ctx, cid, "wrong-secret-0123456789012345678901234567890123"); err == nil {
		t.Fatal("expected wrong secret to fail")
	}

	// Reject bad redirect hosts
	if _, err := store.RegisterClient(ctx, map[string]any{
		"redirect_uris": []any{"https://evil.example/callback"},
	}); err == nil {
		t.Fatal("expected untrusted redirect host to fail")
	}

	// CIMD SSRF check blocks private/loopback DNS
	store.lookupIPFn = func(context.Context, string) ([]net.IP, error) {
		return []net.IP{net.ParseIP("127.0.0.1")}, nil
	}
	if _, err := store.ResolveClient(ctx, "https://claude.ai/oauth/client.json"); err == nil {
		t.Fatal("expected CIMD loopback IP to be rejected")
	}
}

func TestLegacyClientTableMigration(t *testing.T) {
	dbPath := filepath.Join(t.TempDir(), "legacy.sqlite3")
	db, err := sql.Open("sqlite", dbPath)
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(`CREATE TABLE oauth_clients (
		client_id TEXT PRIMARY KEY,
		client_name TEXT NOT NULL DEFAULT '',
		redirect_uris TEXT NOT NULL,
		grant_types TEXT NOT NULL,
		created_at INTEGER NOT NULL,
		used INTEGER NOT NULL DEFAULT 0
	);
	INSERT INTO oauth_clients VALUES ('pub-client-1', 'Old', '["https://claude.ai/api/mcp/auth_callback"]', 'authorization_code', 1, 1);`)
	if err != nil {
		t.Fatal(err)
	}
	db.Close()

	cfg := testConfig(t, dbPath)
	store, err := OpenStore(cfg, nil)
	if err != nil {
		t.Fatalf("OpenStore migration failed: %v", err)
	}
	defer store.Close()

	if err := store.AuthenticateClient(context.Background(), "pub-client-1", ""); err != nil {
		t.Fatalf("migrated public client auth failed: %v", err)
	}
}

func TestFullOAuthPKCERefreshReplayAndIdentityAllowlist(t *testing.T) {
	priv, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	jwksSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(jwksJSON(t, "kid-1", &priv.PublicKey))
	}))
	defer jwksSrv.Close()

	dbPath := filepath.Join(t.TempDir(), "oauth.sqlite3")
	cfg := testConfig(t, dbPath)
	jwkCache := NewJWKCache(jwksSrv.URL, time.Hour, jwksSrv.Client())
	verifier := NewIdentityVerifier(cfg.Firebase, cfg.AllowedEmails, jwkCache)
	store, err := OpenStore(cfg, verifier)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	h := NewHTTPHandler(store, cfg, filepath.Join("..", "..", "vendor", "firebase"))
	ts := httptest.NewServer(h)
	defer ts.Close()

	// 1. Metadata endpoints
	resp, err := http.Get(ts.URL + "/.well-known/oauth-authorization-server")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("metadata failed: %v %+v", err, resp)
	}
	resp.Body.Close()

	// 2. DCR
	dcrBody, _ := json.Marshal(map[string]any{
		"client_name":   "Claude",
		"redirect_uris": []string{ClaudeRedirect},
		"grant_types":   []string{"authorization_code", "refresh_token"},
	})
	req, _ := http.NewRequest(http.MethodPost, ts.URL+"/register", bytes.NewReader(dcrBody))
	req.Header.Set("Content-Type", "application/json")
	req.Host = "hub.example.com"
	regResp, err := http.DefaultClient.Do(req)
	if err != nil || regResp.StatusCode != http.StatusCreated {
		t.Fatalf("register failed: %v %+v", err, regResp)
	}
	var regData map[string]any
	_ = json.NewDecoder(regResp.Body).Decode(&regData)
	regResp.Body.Close()
	clientID := regData["client_id"].(string)

	// 3. /authorize -> redirect to consent
	codeVerifier := "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
	chSum := sha256.Sum256([]byte(codeVerifier))
	challenge := base64.RawURLEncoding.EncodeToString(chSum[:])

	noFollow := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	authURL := ts.URL + "/authorize?" + url.Values{
		"client_id":             {clientID},
		"redirect_uri":          {ClaudeRedirect},
		"response_type":         {"code"},
		"state":                 {"state-abc-123"},
		"code_challenge":        {challenge},
		"code_challenge_method": {"S256"},
		"resource":              {cfg.Resource},
		"scope":                 {"hub:read hub:write"},
	}.Encode()
	authReq, _ := http.NewRequest(http.MethodGet, authURL, nil)
	authReq.Host = "hub.example.com"
	authResp, err := noFollow.Do(authReq)
	if err != nil || authResp.StatusCode != http.StatusFound {
		t.Fatalf("/authorize failed: %v %+v", err, authResp)
	}
	loc, _ := url.Parse(authResp.Header.Get("Location"))
	authResp.Body.Close()
	requestID := loc.Query().Get("request_id")

	// 4. Reject non-allowlisted email
	now := time.Now().Unix()
	badToken := signTestIDToken(t, priv, "kid-1", map[string]any{
		"iss":            "https://securetoken.google.com/proj-1",
		"aud":            "proj-1",
		"exp":            now + 600,
		"iat":            now - 10,
		"auth_time":      now - 10,
		"sub":            "uid-evil",
		"email":          "intruder@example.com",
		"email_verified": true,
		"firebase":       map[string]any{"sign_in_provider": "google.com"},
	})
	if _, err := store.Approve(context.Background(), requestID, badToken, true); err == nil {
		t.Fatal("expected non-allowlisted email to fail")
	}

	// 5. Approve with allowlisted email
	goodToken := signTestIDToken(t, priv, "kid-1", map[string]any{
		"iss":            "https://securetoken.google.com/proj-1",
		"aud":            "proj-1",
		"exp":            now + 600,
		"iat":            now - 10,
		"auth_time":      now - 10,
		"sub":            "uid-owner",
		"email":          "owner@example.com",
		"email_verified": true,
		"firebase":       map[string]any{"sign_in_provider": "google.com"},
	})
	redir, err := store.Approve(context.Background(), requestID, goodToken, true)
	if err != nil {
		t.Fatalf("Approve failed: %v", err)
	}
	ru, _ := url.Parse(redir)
	authCode := ru.Query().Get("code")

	// 6. Exchange code via /token
	form := url.Values{
		"grant_type":    {"authorization_code"},
		"code":          {authCode},
		"client_id":     {clientID},
		"redirect_uri":  {ClaudeRedirect},
		"code_verifier": {codeVerifier},
		"resource":      {cfg.Resource},
	}.Encode()
	tokReq, _ := http.NewRequest(http.MethodPost, ts.URL+"/token", strings.NewReader(form))
	tokReq.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	tokReq.Host = "hub.example.com"
	tokResp, err := http.DefaultClient.Do(tokReq)
	if err != nil || tokResp.StatusCode != 200 {
		t.Fatalf("/token exchange failed: %v %+v", err, tokResp)
	}
	var tokData map[string]any
	_ = json.NewDecoder(tokResp.Body).Decode(&tokData)
	tokResp.Body.Close()

	access1 := tokData["access_token"].(string)
	refresh1 := tokData["refresh_token"].(string)

	ident, err := store.VerifyAccess(context.Background(), access1, ScopeWrite)
	if err != nil || ident.Email != "owner@example.com" {
		t.Fatalf("VerifyAccess failed: %v %+v", err, ident)
	}

	// 7. Refresh rotates tokens; replaying refresh1 revokes entire grant
	refreshed, err := store.Refresh(context.Background(), refresh1, clientID, cfg.Resource, "")
	if err != nil {
		t.Fatalf("Refresh failed: %v", err)
	}
	access2 := refreshed["access_token"].(string)
	if _, err := store.Refresh(context.Background(), refresh1, clientID, cfg.Resource, ""); err == nil {
		t.Fatal("expected refresh replay to fail")
	}
	if _, err := store.VerifyAccess(context.Background(), access2, ScopeRead); err == nil {
		t.Fatal("expected access2 to be revoked after refresh replay")
	}
}
