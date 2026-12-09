package mcpauth

import (
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/modelcontextprotocol/go-sdk/auth"
	"github.com/modelcontextprotocol/go-sdk/oauthex"
)

type RateLimiter struct {
	limit   int
	window  time.Duration
	maxKeys int
	mu      sync.Mutex
	hits    map[string][]time.Time
	nowFn   func() time.Time
}

func NewRateLimiter(limit int, window time.Duration, maxKeys int) *RateLimiter {
	if limit <= 0 {
		limit = 60
	}
	if window <= 0 {
		window = 60 * time.Second
	}
	if maxKeys <= 0 {
		maxKeys = 4096
	}
	return &RateLimiter{
		limit:   limit,
		window:  window,
		maxKeys: maxKeys,
		hits:    make(map[string][]time.Time),
		nowFn:   time.Now,
	}
}

func (rl *RateLimiter) Allow(key string) bool {
	now := rl.nowFn()
	rl.mu.Lock()
	defer rl.mu.Unlock()

	existing := rl.hits[key]
	kept := existing[:0]
	for _, ts := range existing {
		if now.Sub(ts) < rl.window {
			kept = append(kept, ts)
		}
	}
	if len(kept) >= rl.limit {
		rl.hits[key] = kept
		return false
	}
	kept = append(kept, now)
	rl.hits[key] = kept

	if len(rl.hits) > rl.maxKeys {
		removed := 0
		limit := rl.maxKeys / 4
		for k, v := range rl.hits {
			if removed >= limit {
				break
			}
			if len(v) == 0 || now.Sub(v[len(v)-1]) > rl.window {
				delete(rl.hits, k)
				removed++
			}
		}
	}
	return true
}

type HTTPHandler struct {
	Store     *Store
	Config    *Config
	StaticDir string
	Limiter   *RateLimiter
}

func NewHTTPHandler(store *Store, cfg *Config, staticDir string) *HTTPHandler {
	return &HTTPHandler{
		Store:     store,
		Config:    cfg,
		StaticDir: staticDir,
		Limiter:   NewRateLimiter(120, 60*time.Second, 4096),
	}
}

func (h *HTTPHandler) ClientIP(r *http.Request) string {
	peer := r.RemoteAddr
	if host, _, err := splitHostPortSafe(r.RemoteAddr); err == nil {
		peer = host
	}
	if peer == "127.0.0.1" || peer == "::1" {
		vals := r.Header.Values("Cf-Connecting-Ip")
		if len(vals) == 1 {
			return strings.TrimSpace(vals[0])
		}
	}
	return peer
}

func splitHostPortSafe(addr string) (string, string, error) {
	if idx := strings.LastIndex(addr, ":"); idx != -1 {
		if strings.HasPrefix(addr, "[") && !strings.Contains(addr, "]:") {
			return strings.Trim(addr, "[]"), "", nil
		}
		h := addr[:idx]
		h = strings.Trim(h, "[]")
		return h, addr[idx+1:], nil
	}
	return strings.Trim(addr, "[]"), "", nil
}

func (h *HTTPHandler) Allow(r *http.Request, bucket string) bool {
	return h.Limiter.Allow(bucket + ":" + h.ClientIP(r))
}

func (h *HTTPHandler) HostOK(r *http.Request) bool {
	host := strings.ToLower(r.Host)
	if idx := strings.LastIndex(host, ":"); idx != -1 {
		if !strings.HasPrefix(host, "[") || strings.Contains(host, "]:") {
			host = host[:idx]
		}
	}
	host = strings.Trim(host, "[]")
	return host == h.Config.IssuerHost() || host == "localhost" || host == "127.0.0.1" || host == "::1"
}

func (h *HTTPHandler) OriginOK(r *http.Request, allowed []string) bool {
	vals := r.Header.Values("Origin")
	if len(vals) > 1 {
		return false
	}
	if len(vals) == 0 {
		return true
	}
	if len(allowed) == 0 {
		return vals[0] == h.Config.Issuer
	}
	return slices.Contains(allowed, vals[0])
}

func (h *HTTPHandler) Challenge(scopes []string) string {
	if len(scopes) == 0 {
		scopes = SupportedScopes
	}
	return fmt.Sprintf(`Bearer resource_metadata="%s/.well-known/oauth-protected-resource", scope="%s"`,
		h.Config.Issuer, strings.Join(scopes, " "))
}

func SendJSON(w http.ResponseWriter, r *http.Request, value any, status int, extra map[string]string) {
	data, err := json.Marshal(value)
	if err != nil {
		http.Error(w, `{"error":"server_error"}`, http.StatusInternalServerError)
		return
	}
	SendBytes(w, r, data, "application/json; charset=utf-8", status, extra)
}

func SendBytes(w http.ResponseWriter, r *http.Request, body []byte, contentType string, status int, extra map[string]string) {
	hdr := w.Header()
	hdr.Set("Content-Type", contentType)
	hdr.Set("Cache-Control", "no-store")
	hdr.Set("X-Content-Type-Options", "nosniff")
	hdr.Set("Referrer-Policy", "no-referrer")
	for k, v := range extra {
		hdr.Set(k, v)
	}
	w.WriteHeader(status)
	if r == nil || r.Method != http.MethodHead {
		_, _ = w.Write(body)
	}
}

func readLimitedBody(r *http.Request, limit int64) ([]byte, error) {
	if r.Body == nil {
		return nil, nil
	}
	data, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil {
		return nil, errors.New("incomplete body")
	}
	if int64(len(data)) > limit {
		return nil, errors.New("request too large")
	}
	return data, nil
}

func readJSONObject(r *http.Request, limit int64) (map[string]any, error) {
	ct := strings.ToLower(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0]))
	if ct != "application/json" {
		return nil, errors.New("JSON requests required")
	}
	body, err := readLimitedBody(r, limit)
	if err != nil {
		return nil, err
	}
	var obj map[string]any
	if err := json.Unmarshal(body, &obj); err != nil || obj == nil {
		return nil, errors.New("Invalid JSON object required")
	}
	return obj, nil
}

func (h *HTTPHandler) writeAuthError(w http.ResponseWriter, r *http.Request, err error) {
	var ae *AuthError
	if errors.As(err, &ae) {
		extra := map[string]string{}
		if ae.Status == http.StatusUnauthorized || ae.Status == http.StatusForbidden {
			extra["WWW-Authenticate"] = h.Challenge(ae.Scopes)
		}
		SendJSON(w, r, map[string]any{
			"error":             ae.Code,
			"error_description": ae.Message,
		}, ae.Status, extra)
		return
	}
	log.Printf("agent-hub-mcp auth POST error: %v", err)
	SendJSON(w, r, map[string]any{"error": "server_error"}, http.StatusInternalServerError, nil)
}

func (h *HTTPHandler) ProtectedResourceHandler() http.Handler {
	return auth.ProtectedResourceMetadataHandler(&oauthex.ProtectedResourceMetadata{
		Resource:             h.Config.Resource,
		AuthorizationServers: []string{h.Config.Issuer},
		BearerMethodsSupported: []string{
			"header",
		},
		ScopesSupported: SupportedScopes,
	})
}

func (h *HTTPHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !h.HostOK(r) {
		SendJSON(w, r, map[string]string{"error": "Untrusted host"}, http.StatusForbidden, nil)
		return
	}
	path := r.URL.Path
	switch {
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && (path == "/.well-known/oauth-protected-resource" || path == "/.well-known/oauth-protected-resource/mcp"):
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Referrer-Policy", "no-referrer")
		h.ProtectedResourceHandler().ServeHTTP(w, r)
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && path == "/.well-known/oauth-authorization-server":
		meta := oauthex.AuthServerMeta{
			Issuer:                             h.Config.Issuer,
			AuthorizationEndpoint:              h.Config.Issuer + "/authorize",
			TokenEndpoint:                      h.Config.Issuer + "/token",
			RegistrationEndpoint:               h.Config.Issuer + "/register",
			RevocationEndpoint:                 h.Config.Issuer + "/revoke",
			ResponseTypesSupported:             []string{"code"},
			GrantTypesSupported:                []string{"authorization_code", "refresh_token"},
			CodeChallengeMethodsSupported:      []string{"S256"},
			TokenEndpointAuthMethodsSupported:  []string{"none", "client_secret_post"},
			ScopesSupported:                    SupportedScopes,
			AuthorizationResponseIssParameterSupported: true,
			ClientIDMetadataDocumentSupported:          len(h.Config.CIMDAllowedHosts) > 0,
		}
		SendJSON(w, r, meta, http.StatusOK, nil)
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && path == "/authorize":
		h.handleAuthorize(w, r)
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && path == "/oauth/consent":
		h.handleConsentPage(w, r)
	case (r.Method == http.MethodGet || r.Method == http.MethodHead) && strings.HasPrefix(path, "/oauth/static/"):
		h.serveStatic(w, r, strings.TrimPrefix(path, "/oauth/static/"))
	case r.Method == http.MethodPost && path == "/register":
		h.handleRegister(w, r)
	case r.Method == http.MethodPost && path == "/token":
		h.handleToken(w, r)
	case r.Method == http.MethodPost && path == "/revoke":
		h.handleRevoke(w, r)
	case r.Method == http.MethodPost && path == "/oauth/consent/inspect":
		h.handleInspect(w, r)
	case r.Method == http.MethodPost && path == "/oauth/consent":
		h.handleConsent(w, r)
	default:
		SendJSON(w, r, map[string]string{"error": "Not found"}, http.StatusNotFound, nil)
	}
}

func (h *HTTPHandler) handleRegister(w http.ResponseWriter, r *http.Request) {
	if !h.Allow(r, "register") {
		h.writeAuthError(w, r, &AuthError{Code: "slow_down", Message: "Too many registration attempts", Status: http.StatusTooManyRequests})
		return
	}
	payload, err := readJSONObject(r, BodyLimit)
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
		return
	}
	client, err := h.Store.RegisterClient(r.Context(), payload)
	if err != nil {
		var ae *AuthError
		if errors.As(err, &ae) {
			rawRedirects, _ := payload["redirect_uris"].([]any)
			log.Printf("agent-hub-mcp: DCR rejected: %s: %s; redirect_count=%d", ae.Code, ae.Message, len(rawRedirects))
		}
		h.writeAuthError(w, r, err)
		return
	}
	SendJSON(w, r, client, http.StatusCreated, nil)
}

func (h *HTTPHandler) handleAuthorize(w http.ResponseWriter, r *http.Request) {
	if !h.Allow(r, "authorize") {
		h.authorizeError(w, r, "slow_down", "Too many authorization attempts", http.StatusTooManyRequests)
		return
	}
	q := r.URL.Query()
	reqID, err := h.Store.CreatePending(r.Context(), map[string]string{
		"client_id":             q.Get("client_id"),
		"redirect_uri":          q.Get("redirect_uri"),
		"response_type":         q.Get("response_type"),
		"state":                 q.Get("state"),
		"code_challenge":        q.Get("code_challenge"),
		"code_challenge_method": q.Get("code_challenge_method"),
		"resource":              q.Get("resource"),
		"scope":                 q.Get("scope"),
	})
	if err != nil {
		var ae *AuthError
		if errors.As(err, &ae) {
			h.authorizeError(w, r, ae.Code, ae.Message, ae.Status)
			return
		}
		h.authorizeError(w, r, "invalid_request", err.Error(), http.StatusBadRequest)
		return
	}
	target := h.Config.Issuer + "/oauth/consent?request_id=" + url.QueryEscape(reqID)
	w.Header().Set("Location", target)
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusFound)
}

func (h *HTTPHandler) authorizeError(w http.ResponseWriter, r *http.Request, code, message string, status int) {
	friendly := "This authorization request could not be completed. Start again from the client."
	switch code {
	case "invalid_client":
		friendly = "This connection is no longer registered. Remove the connector and add it again."
	case "slow_down":
		friendly = "Too many authorization attempts. Wait a minute, then start again."
	case "invalid_request", "invalid_target":
		friendly = "The authorization link is incomplete or no longer valid. Start the connection again."
	}
	log.Printf("agent-hub-mcp: authorize rejected: %s %s", code, message)
	SendBytes(w, r, []byte(ConsentErrorHTML(friendly, message)), "text/html; charset=utf-8", status, nil)
}

func (h *HTTPHandler) handleConsentPage(w http.ResponseWriter, r *http.Request) {
	reqID := r.URL.Query().Get("request_id")
	if reqID == "" {
		SendBytes(w, r, []byte(ConsentErrorHTML("This authorization link is incomplete.", "")), "text/html; charset=utf-8", http.StatusBadRequest, nil)
		return
	}
	nonce, err := RandomSecret()
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "server_error"}, http.StatusInternalServerError, nil)
		return
	}
	fbJSON, _ := json.Marshal(map[string]string{
		"apiKey":     h.Config.Firebase.APIKey,
		"authDomain": h.Config.Firebase.AuthDomain,
		"projectId":  h.Config.Firebase.ProjectID,
	})
	safeFB := strings.ReplaceAll(string(fbJSON), "</", `<\/`)
	page := strings.ReplaceAll(strings.ReplaceAll(ConsentPageHTML, "__FIREBASE_CONFIG__", safeFB), "__NONCE__", nonce)
	csp := fmt.Sprintf(consentCSPTemplate, nonce, "https://"+h.Config.Firebase.AuthDomain, "https://"+h.Config.Firebase.AuthDomain)
	SendBytes(w, r, []byte(page), "text/html; charset=utf-8", http.StatusOK, map[string]string{"Content-Security-Policy": csp})
}

func (h *HTTPHandler) handleInspect(w http.ResponseWriter, r *http.Request) {
	if !h.OriginOK(r, nil) {
		h.writeAuthError(w, r, &AuthError{Code: "forbidden", Message: "Forbidden origin", Status: http.StatusForbidden})
		return
	}
	payload, err := readJSONObject(r, BodyLimit)
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
		return
	}
	idToken, _ := payload["id_token"].(string)
	ident, err := h.Store.identity.Verify(r.Context(), idToken)
	if err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	if !h.Limiter.Allow("consent-user:" + ident.UID) {
		h.writeAuthError(w, r, &AuthError{Code: "slow_down", Message: "Too many attempts", Status: http.StatusTooManyRequests})
		return
	}
	reqID, _ := payload["request_id"].(string)
	details, err := h.Store.DescribePending(r.Context(), reqID, ident.UID)
	if err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	SendJSON(w, r, details, http.StatusOK, nil)
}

func (h *HTTPHandler) handleConsent(w http.ResponseWriter, r *http.Request) {
	if !h.OriginOK(r, nil) {
		h.writeAuthError(w, r, &AuthError{Code: "forbidden", Message: "Forbidden origin", Status: http.StatusForbidden})
		return
	}
	payload, err := readJSONObject(r, BodyLimit)
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
		return
	}
	reqID, _ := payload["request_id"].(string)
	idToken, _ := payload["id_token"].(string)
	approved, ok := payload["approved"].(bool)
	if !ok {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": "approved must be a boolean"}, http.StatusBadRequest, nil)
		return
	}
	redirectURL, err := h.Store.Approve(r.Context(), reqID, idToken, approved)
	if err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	SendJSON(w, r, map[string]string{"redirect_url": redirectURL}, http.StatusOK, nil)
}

func (h *HTTPHandler) handleToken(w http.ResponseWriter, r *http.Request) {
	if !h.Allow(r, "token") {
		h.writeAuthError(w, r, &AuthError{Code: "slow_down", Message: "Too many token requests", Status: http.StatusTooManyRequests})
		return
	}
	ct := strings.ToLower(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0]))
	if ct != "application/x-www-form-urlencoded" {
		h.writeAuthError(w, r, &AuthError{Code: "invalid_request", Message: "Form encoding required", Status: http.StatusBadRequest})
		return
	}
	body, err := readLimitedBody(r, BodyLimit)
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
		return
	}
	form, err := url.ParseQuery(string(body))
	if err != nil {
		SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": "Invalid form body"}, http.StatusBadRequest, nil)
		return
	}
	if len(form["client_id"]) != 1 || len(form["grant_type"]) != 1 || len(form["client_secret"]) > 1 {
		h.writeAuthError(w, r, &AuthError{Code: "invalid_request", Message: "Ambiguous token request", Status: http.StatusBadRequest})
		return
	}
	clientID := form.Get("client_id")
	clientSecret := form.Get("client_secret")
	if err := h.Store.AuthenticateClient(r.Context(), clientID, clientSecret); err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	var tokens map[string]any
	switch form.Get("grant_type") {
	case "authorization_code":
		tokens, err = h.Store.ExchangeCode(r.Context(), form.Get("code"), clientID, form.Get("redirect_uri"), form.Get("code_verifier"), form.Get("resource"))
	case "refresh_token":
		tokens, err = h.Store.Refresh(r.Context(), form.Get("refresh_token"), clientID, form.Get("resource"), form.Get("scope"))
	default:
		err = &AuthError{Code: "unsupported_grant_type", Message: "Unsupported grant type", Status: http.StatusBadRequest}
	}
	if err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	SendJSON(w, r, tokens, http.StatusOK, map[string]string{"Pragma": "no-cache"})
}

func (h *HTTPHandler) handleRevoke(w http.ResponseWriter, r *http.Request) {
	ct := strings.ToLower(strings.TrimSpace(strings.SplitN(r.Header.Get("Content-Type"), ";", 2)[0]))
	var token, clientID string
	if ct == "application/x-www-form-urlencoded" {
		body, err := readLimitedBody(r, BodyLimit)
		if err != nil {
			SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
			return
		}
		form, err := url.ParseQuery(string(body))
		if err != nil {
			SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": "Invalid form body"}, http.StatusBadRequest, nil)
			return
		}
		token = form.Get("token")
		clientID = form.Get("client_id")
	} else {
		payload, err := readJSONObject(r, BodyLimit)
		if err != nil {
			SendJSON(w, r, map[string]string{"error": "invalid_request", "error_description": err.Error()}, http.StatusBadRequest, nil)
			return
		}
		token, _ = payload["token"].(string)
		clientID, _ = payload["client_id"].(string)
	}
	if err := h.Store.Revoke(r.Context(), token, clientID); err != nil {
		h.writeAuthError(w, r, err)
		return
	}
	SendJSON(w, r, map[string]any{}, http.StatusOK, nil)
}

func (h *HTTPHandler) serveStatic(w http.ResponseWriter, r *http.Request, name string) {
	var ctype string
	switch name {
	case "firebase-app-compat.js", "firebase-auth-compat.js":
		ctype = "text/javascript; charset=utf-8"
	case "consent.css":
		ctype = "text/css; charset=utf-8"
	default:
		SendJSON(w, r, map[string]string{"error": "Not found"}, http.StatusNotFound, nil)
		return
	}
	data, err := os.ReadFile(filepath.Join(h.StaticDir, name))
	if err != nil {
		SendBytes(w, r, []byte("Consent assets are not installed."), "text/plain; charset=utf-8", http.StatusServiceUnavailable, nil)
		return
	}
	SendBytes(w, r, data, ctype, http.StatusOK, map[string]string{"Cache-Control": "public, max-age=86400"})
}

const consentCSPTemplate = "default-src 'self'; script-src 'self' 'nonce-%s' https://apis.google.com https://www.gstatic.com; style-src 'self' 'unsafe-inline'; connect-src 'self' https://identitytoolkit.googleapis.com https://securetoken.googleapis.com https://www.googleapis.com %s; frame-src %s https://accounts.google.com; img-src 'self' data: https://*.googleusercontent.com; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"

const ConsentPageHTML = `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect Agent Hub</title>
<style>
:root{color-scheme:light dark;--bg:#f6f6f3;--fg:#1d211d;--muted:#5c645c;--card:#fff;--line:#dfe3df;--accent:#2f6f4f}
@media (prefers-color-scheme:dark){:root{--bg:#141714;--fg:#e7ece7;--muted:#9aa49a;--card:#1c211c;--line:#2c332c;--accent:#79c39a}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,sans-serif}
main{width:min(30rem,calc(100% - 2rem));background:var(--card);border:1px solid var(--line);border-radius:14px;padding:1.75rem;box-shadow:0 1px 2px rgba(0,0,0,.05)}
h1{font-size:1.2rem;margin:0 0 .35rem}p{margin:.4rem 0;color:var(--muted)}
dl{display:grid;grid-template-columns:auto 1fr;gap:.35rem .9rem;margin:1rem 0;font-size:.92rem}
dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
ul{margin:.4rem 0;padding-left:1.1rem}
button{font:inherit;border-radius:9px;padding:.65rem 1rem;cursor:pointer;border:1px solid var(--line);background:transparent;color:var(--fg)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button:disabled{opacity:.55;cursor:default}
.row{display:flex;gap:.6rem;margin-top:1.1rem;flex-wrap:wrap}
.hidden{display:none}
#msg{min-height:1.4em;font-size:.88rem;color:#a33}
</style></head>
<body><main>
<h1>Connect Agent Hub</h1>
<p id="sub">Sign in to approve this MCP connection.</p>
<div id="signin">
  <button id="google" class="primary">Sign in with Google</button>
</div>
<div id="details" class="hidden">
  <dl>
    <dt>Client</dt><dd id="client"></dd>
    <dt>Redirects to</dt><dd id="redirect"></dd>
    <dt>Access</dt><dd><ul id="scopes"></ul></dd>
    <dt>Account</dt><dd id="account"></dd>
  </dl>
  <div class="row">
    <button id="allow" class="primary">Allow</button>
    <button id="deny">Deny</button>
  </div>
</div>
<p id="msg"></p>
</main>
<script src="/oauth/static/firebase-app-compat.js"></script>
<script src="/oauth/static/firebase-auth-compat.js"></script>
<script nonce="__NONCE__">
const cfg = __FIREBASE_CONFIG__;
const requestId = new URLSearchParams(location.search).get('request_id') || '';
const msg = document.getElementById('msg');
const label = { 'hub:read': 'Read conversations, projects and files', 'hub:write': 'Start, message, answer and archive conversations, write files and run shell commands on the host' };
let idToken = '';
function say(text) { msg.textContent = text || ''; }
firebase.initializeApp(cfg);
const auth = firebase.auth();
document.getElementById('google').addEventListener('click', async () => {
  say('');
  try {
    const provider = new firebase.auth.GoogleAuthProvider();
    provider.setCustomParameters({ prompt: 'select_account' });
    const result = await auth.signInWithPopup(provider);
    idToken = await result.user.getIdToken();
    const response = await fetch('/oauth/consent/inspect', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: requestId, id_token: idToken })
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error_description || 'This request is no longer available.');
    document.getElementById('client').textContent = data.client_name;
    document.getElementById('redirect').textContent = data.redirect_host;
    document.getElementById('account').textContent = result.user.email;
    document.getElementById('scopes').replaceChildren(...data.scopes.map(scope => {
      const li = document.createElement('li'); li.textContent = label[scope] || scope; return li;
    }));
    document.getElementById('signin').classList.add('hidden');
    document.getElementById('details').classList.remove('hidden');
    document.getElementById('sub').textContent = 'An MCP client wants to use your Agent Hub account.';
  } catch (error) { say(error.message || 'Sign-in failed.'); }
});
async function decide(approved) {
  document.querySelectorAll('button').forEach(b => b.disabled = true);
  say('');
  try {
    const response = await fetch('/oauth/consent', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: requestId, id_token: idToken, approved })
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error_description || 'Could not complete the request.');
    location.assign(data.redirect_url);
  } catch (error) {
    say(error.message || 'Could not complete the request.');
    document.querySelectorAll('button').forEach(b => b.disabled = false);
  }
}
document.getElementById('allow').addEventListener('click', () => decide(true));
document.getElementById('deny').addEventListener('click', () => decide(false));
if (!requestId) say('This authorization link is incomplete.');
</script></body></html>`

func ConsentErrorHTML(message, detail string) string {
	detailHTML := ""
	if detail != "" {
		detailHTML = fmt.Sprintf(`<p class="detail">%s</p>`, html.EscapeString(detail))
	}
	return `<!doctype html><html lang="en"><head><meta charset="utf-8">` +
		`<meta name="viewport" content="width=device-width,initial-scale=1">` +
		`<title>Connection failed</title><style>body{margin:0;min-height:100vh;display:grid;` +
		`place-items:center;background:#f6f6f3;color:#1d211d;font:15px/1.5 system-ui,sans-serif}` +
		`main{max-width:30rem;margin:1.5rem;padding:2rem;background:#fff;border-radius:12px}` +
		`h1{font-size:1.2rem;margin:0 0 .5rem}p{margin:0;color:#5c645c}` +
		`.detail{margin-top:.75rem;font-size:.82rem;color:#8a6d3b;overflow-wrap:anywhere}</style></head>` +
		fmt.Sprintf(`<body><main><h1>Connection failed</h1><p>%s</p>%s</main></body></html>`, html.EscapeString(message), detailHTML)
}
