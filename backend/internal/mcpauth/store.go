package mcpauth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	mcpauthsdk "github.com/modelcontextprotocol/go-sdk/auth"
	_ "modernc.org/sqlite"
)

const (
	PendingTTL      = int64(10 * 60)
	CodeTTL         = int64(2 * 60)
	AccessTTL       = int64(60 * 60)
	RefreshTTL      = int64(30 * 24 * 60 * 60)
	ClientRetention = int64(30 * 24 * 60 * 60)
	MaxPending      = 500
	MaxClients      = 1000
	ClientMetaUA    = "AgentHub-MCP/1.0 (+https://hub.example.invalid)"
)

var (
	GeminiRedirectHosts = map[string]struct{}{
		"oauth-redirect.googleusercontent.com":         {},
		"oauth-redirect-test.googleusercontent.com":    {},
		"oauth-redirect-sandbox.googleusercontent.com": {},
	}
	secretRe         = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
	verifierRe       = regexp.MustCompile(`^[A-Za-z0-9\-._~]{43,128}$`)
	geminiPathSuffix = regexp.MustCompile(`^/(?:r|a)/[A-Za-z0-9._~-]{12,256}$`)
)

func validState(s string) bool {
	return len(s) >= 1 && len(s) <= 4096 && !strings.ContainsAny(s, "\r\n")
}

type AuthError struct {
	Code    string
	Message string
	Status  int
	Scopes  []string
}

func (e *AuthError) Error() string {
	if e.Message != "" {
		return e.Message
	}
	return e.Code
}

type ClientRecord struct {
	ClientID     string
	ClientName   string
	RedirectURIs []string
	GrantTypes   string
	AuthMethod   string
	SecretHash   string
}

type Identity struct {
	UID       string
	Email     string
	ClientID  string
	Scopes    []string
	GrantID   string
	ExpiresAt time.Time
}

func RandomSecret() (string, error) {
	var buf [32]byte
	if _, err := rand.Read(buf[:]); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buf[:]), nil
}

func TokenHash(value string) string {
	sum := sha256.Sum256([]byte(value))
	return hex.EncodeToString(sum[:])
}

func ConstantEqual(left, right string) bool {
	return subtle.ConstantTimeCompare([]byte(left), []byte(right)) == 1
}

func NormalizeScopes(items []string) ([]string, error) {
	if len(items) == 0 {
		return []string{ScopeRead}, nil
	}
	hasWrite := false
	hasRead := false
	for _, item := range items {
		switch item {
		case ScopeRead:
			hasRead = true
		case ScopeWrite:
			hasWrite = true
		default:
			return nil, &AuthError{Code: "invalid_scope", Message: "Unknown scope", Status: http.StatusBadRequest}
		}
	}
	if !hasRead && !hasWrite {
		return nil, &AuthError{Code: "invalid_scope", Message: "hub:read is required", Status: http.StatusBadRequest}
	}
	if hasWrite {
		return []string{ScopeRead, ScopeWrite}, nil
	}
	return []string{ScopeRead}, nil
}

func SplitScopes(raw string) []string {
	var out []string
	for _, s := range strings.Fields(raw) {
		if s != "" {
			out = append(out, s)
		}
	}
	return out
}

func IsAllowlistedRedirect(redirect string, allowed []string, allowLoopback bool) bool {
	if slices.Contains(allowed, redirect) {
		return true
	}
	if !allowLoopback {
		return false
	}
	u, err := url.Parse(redirect)
	if err != nil {
		return false
	}
	host := u.Hostname()
	if u.Scheme != "http" || (host != "127.0.0.1" && host != "localhost") {
		return false
	}
	if u.Port() == "" || u.Path != "/callback" {
		return false
	}
	return u.RawQuery == "" && u.Fragment == "" && u.User == nil
}

func IsGeminiRedirect(redirect string) bool {
	u, err := url.Parse(redirect)
	if err != nil || u.Scheme != "https" || u.RawQuery != "" || u.Fragment != "" {
		return false
	}
	if _, ok := GeminiRedirectHosts[u.Host]; !ok {
		return false
	}
	return geminiPathSuffix.MatchString(u.Path)
}

func IsPublicIP(ip net.IP) bool {
	if ip == nil {
		return false
	}
	addr, ok := netip.AddrFromSlice(ip)
	if !ok {
		return false
	}
	addr = addr.Unmap()
	return !(addr.IsPrivate() || addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() || addr.IsMulticast() || addr.IsUnspecified())
}

type Store struct {
	config     *Config
	db         *sql.DB
	identity   *IdentityVerifier
	cimdHosts  map[string]struct{}
	cimdMu     sync.Mutex
	cimdCache  map[string]cachedCIMD
	httpClient *http.Client
	lookupIPFn func(ctx context.Context, host string) ([]net.IP, error)
	nowFn      func() time.Time
}

type cachedCIMD struct {
	client    ClientRecord
	fetchedAt time.Time
}

const oauthSchemaSQL = `
CREATE TABLE IF NOT EXISTS oauth_clients (
	client_id TEXT PRIMARY KEY,
	client_name TEXT NOT NULL DEFAULT '',
	redirect_uris TEXT NOT NULL,
	grant_types TEXT NOT NULL,
	auth_method TEXT NOT NULL DEFAULT 'none',
	client_secret_hash TEXT NOT NULL DEFAULT '',
	created_at INTEGER NOT NULL,
	used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_pending (
	request_hash TEXT PRIMARY KEY,
	client_id TEXT NOT NULL,
	redirect_uri TEXT NOT NULL,
	resource TEXT NOT NULL,
	scopes TEXT NOT NULL,
	state TEXT NOT NULL,
	code_challenge TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	viewed_uid TEXT NOT NULL DEFAULT '',
	used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_codes (
	code_hash TEXT PRIMARY KEY,
	client_id TEXT NOT NULL,
	uid TEXT NOT NULL,
	email TEXT NOT NULL,
	redirect_uri TEXT NOT NULL,
	resource TEXT NOT NULL,
	scopes TEXT NOT NULL,
	code_challenge TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_grants (
	id TEXT PRIMARY KEY,
	uid TEXT NOT NULL,
	email TEXT NOT NULL,
	client_id TEXT NOT NULL,
	resource TEXT NOT NULL,
	scopes TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_access (
	token_hash TEXT PRIMARY KEY,
	grant_id TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_refresh (
	token_hash TEXT PRIMARY KEY,
	grant_id TEXT NOT NULL,
	created_at INTEGER NOT NULL,
	expires_at INTEGER NOT NULL,
	used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_audit (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	at INTEGER NOT NULL,
	event TEXT NOT NULL,
	uid TEXT NOT NULL DEFAULT '',
	client_id TEXT NOT NULL DEFAULT '',
	detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS oauth_pending_expiry ON oauth_pending(expires_at);
CREATE INDEX IF NOT EXISTS oauth_access_grant ON oauth_access(grant_id);
CREATE INDEX IF NOT EXISTS oauth_refresh_grant ON oauth_refresh(grant_id);
`

func OpenStore(cfg *Config, verifier *IdentityVerifier) (*Store, error) {
	dir := filepath.Dir(cfg.DBPath)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	_ = os.Chmod(dir, 0o700)

	dsn := fmt.Sprintf("file:%s?_pragma=journal_mode(WAL)&_pragma=busy_timeout(10000)&_pragma=foreign_keys(ON)", cfg.DBPath)
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(4)

	if _, err := db.Exec(oauthSchemaSQL); err != nil {
		db.Close()
		return nil, err
	}
	if err := migrateLegacyClients(db); err != nil {
		db.Close()
		return nil, err
	}
	_ = os.Chmod(cfg.DBPath, 0o600)

	if verifier == nil {
		verifier = NewIdentityVerifier(cfg.Firebase, cfg.AllowedEmails, nil)
	}
	cimdHosts := make(map[string]struct{}, len(cfg.CIMDAllowedHosts))
	for _, h := range cfg.CIMDAllowedHosts {
		cimdHosts[strings.ToLower(h)] = struct{}{}
	}
	noRedirectClient := &http.Client{
		Timeout: 5 * time.Second,
		Transport: &http.Transport{
			Proxy: nil,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	return &Store{
		config:     cfg,
		db:         db,
		identity:   verifier,
		cimdHosts:  cimdHosts,
		cimdCache:  make(map[string]cachedCIMD),
		httpClient: noRedirectClient,
		lookupIPFn: func(ctx context.Context, host string) ([]net.IP, error) {
			return net.DefaultResolver.LookupIP(ctx, "ip", host)
		},
		nowFn: time.Now,
	}, nil
}

func migrateLegacyClients(db *sql.DB) error {
	rows, err := db.Query("PRAGMA table_info(oauth_clients)")
	if err != nil {
		return err
	}
	cols := make(map[string]bool)
	for rows.Next() {
		var cid int
		var name, ctype string
		var notnull int
		var dflt sql.NullString
		var pk int
		if err := rows.Scan(&cid, &name, &ctype, &notnull, &dflt, &pk); err != nil {
			rows.Close()
			return err
		}
		cols[name] = true
	}
	rows.Close()
	if !cols["auth_method"] {
		if _, err := db.Exec("ALTER TABLE oauth_clients ADD COLUMN auth_method TEXT NOT NULL DEFAULT 'none'"); err != nil {
			return err
		}
	}
	if !cols["client_secret_hash"] {
		if _, err := db.Exec("ALTER TABLE oauth_clients ADD COLUMN client_secret_hash TEXT NOT NULL DEFAULT ''"); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) Close() error {
	if s.db != nil {
		return s.db.Close()
	}
	return nil
}

func (s *Store) withImmediateTx(ctx context.Context, fn func(*sql.Conn) error) error {
	conn, err := s.db.Conn(ctx)
	if err != nil {
		return err
	}
	defer conn.Close()

	if _, err := conn.ExecContext(ctx, "BEGIN IMMEDIATE"); err != nil {
		return err
	}
	committed := false
	defer func() {
		if !committed {
			_, _ = conn.ExecContext(context.Background(), "ROLLBACK")
		}
	}()
	if err := fn(conn); err != nil {
		return err
	}
	if _, err := conn.ExecContext(ctx, "COMMIT"); err != nil {
		return err
	}
	committed = true
	return nil
}

func (s *Store) validateRedirect(redirect string) error {
	if !IsAllowlistedRedirect(redirect, s.config.AllowedRedirects, s.config.AllowLoopbackRedirects) && !IsGeminiRedirect(redirect) {
		return &AuthError{Code: "invalid_client_metadata", Message: "Redirect URI is not allowed", Status: http.StatusBadRequest}
	}
	return nil
}

func (s *Store) RegisterClient(ctx context.Context, payload map[string]any) (map[string]any, error) {
	rawRedirects, ok := payload["redirect_uris"].([]any)
	if !ok || len(rawRedirects) == 0 || len(rawRedirects) > 6 {
		return nil, &AuthError{Code: "invalid_client_metadata", Message: "redirect_uris must contain 1 to 6 URLs", Status: http.StatusBadRequest}
	}
	redirects := make([]string, 0, len(rawRedirects))
	for _, item := range rawRedirects {
		uri, ok := item.(string)
		if !ok {
			return nil, &AuthError{Code: "invalid_client_metadata", Message: "Redirect URI is not allowed", Status: http.StatusBadRequest}
		}
		if err := s.validateRedirect(uri); err != nil {
			return nil, err
		}
		redirects = append(redirects, uri)
	}

	grantTypes := []string{"authorization_code"}
	if rawGT, exists := payload["grant_types"]; exists && rawGT != nil {
		list, ok := rawGT.([]any)
		if !ok {
			return nil, &AuthError{Code: "invalid_client_metadata", Message: "Unsupported grant types", Status: http.StatusBadRequest}
		}
		if len(list) > 0 {
			seen := make(map[string]bool)
			grantTypes = grantTypes[:0]
			for _, g := range list {
				gs, ok := g.(string)
				if !ok || (gs != "authorization_code" && gs != "refresh_token") {
					return nil, &AuthError{Code: "invalid_client_metadata", Message: "Unsupported grant types", Status: http.StatusBadRequest}
				}
				if !seen[gs] {
					seen[gs] = true
					grantTypes = append(grantTypes, gs)
				}
			}
		}
	}

	if rawRT, exists := payload["response_types"]; exists && rawRT != nil {
		rtList, ok := rawRT.([]any)
		if !ok || len(rtList) != 1 || rtList[0] != "code" {
			return nil, &AuthError{Code: "invalid_client_metadata", Message: "Only code responses are supported", Status: http.StatusBadRequest}
		}
	}

	method, _ := payload["token_endpoint_auth_method"].(string)
	if method == "" {
		method = "none"
	}
	if method != "none" && method != "client_secret_post" {
		return nil, &AuthError{Code: "invalid_client_metadata", Message: "Unsupported client authentication method", Status: http.StatusBadRequest}
	}

	var clientSecret string
	var secretHash string
	if method == "client_secret_post" {
		var err error
		clientSecret, err = RandomSecret()
		if err != nil {
			return nil, err
		}
		secretHash = TokenHash(clientSecret)
	}
	clientID, err := RandomSecret()
	if err != nil {
		return nil, err
	}

	now := s.nowFn().Unix()
	clientName, _ := payload["client_name"].(string)
	if len(clientName) > 255 {
		clientName = clientName[:255]
	}
	redirectsJSON, _ := json.Marshal(redirects)

	err = s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		if _, err := conn.ExecContext(ctx, "DELETE FROM oauth_pending WHERE expires_at <= ?", now); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "DELETE FROM oauth_clients WHERE used=0 AND created_at <= ?", now-ClientRetention); err != nil {
			return err
		}
		var count int
		if err := conn.QueryRowContext(ctx, "SELECT COUNT(*) FROM oauth_clients").Scan(&count); err != nil {
			return err
		}
		if count >= MaxClients {
			return &AuthError{Code: "temporarily_unavailable", Message: "Too many registered clients", Status: http.StatusTooManyRequests}
		}
		_, err := conn.ExecContext(
			ctx,
			"INSERT INTO oauth_clients(client_id,client_name,redirect_uris,grant_types,auth_method,client_secret_hash,created_at) VALUES(?,?,?,?,?,?,?)",
			clientID, clientName, string(redirectsJSON), strings.Join(grantTypes, " "), method, secretHash, now,
		)
		return err
	})
	if err != nil {
		return nil, err
	}

	result := map[string]any{
		"client_id":                  clientID,
		"client_id_issued_at":        now,
		"redirect_uris":              redirects,
		"grant_types":                grantTypes,
		"response_types":             []string{"code"},
		"token_endpoint_auth_method": method,
	}
	if clientSecret != "" {
		result["client_secret"] = clientSecret
		result["client_secret_expires_at"] = 0
	}
	return result, nil
}

func (s *Store) AuthenticateClient(ctx context.Context, clientID, clientSecret string) error {
	var authMethod, secretHash string
	err := s.db.QueryRowContext(ctx, "SELECT auth_method,client_secret_hash FROM oauth_clients WHERE client_id=?", clientID).Scan(&authMethod, &secretHash)
	if errors.Is(err, sql.ErrNoRows) {
		if clientSecret != "" {
			return &AuthError{Code: "invalid_client", Message: "Client authentication failed", Status: http.StatusUnauthorized}
		}
		_, rerr := s.ResolveClient(ctx, clientID)
		return rerr
	}
	if err != nil {
		return err
	}
	if authMethod == "none" && clientSecret == "" {
		return nil
	}
	if authMethod == "client_secret_post" && clientSecret != "" && ConstantEqual(secretHash, TokenHash(clientSecret)) {
		return nil
	}
	return &AuthError{Code: "invalid_client", Message: "Client authentication failed", Status: http.StatusUnauthorized}
}

func (s *Store) ResolveClient(ctx context.Context, clientID string) (*ClientRecord, error) {
	var rec ClientRecord
	var redirectsRaw string
	err := s.db.QueryRowContext(ctx, "SELECT client_id,client_name,redirect_uris,grant_types,auth_method,client_secret_hash FROM oauth_clients WHERE client_id=?", clientID).
		Scan(&rec.ClientID, &rec.ClientName, &redirectsRaw, &rec.GrantTypes, &rec.AuthMethod, &rec.SecretHash)
	if err == nil {
		_ = json.Unmarshal([]byte(redirectsRaw), &rec.RedirectURIs)
		return &rec, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	if strings.HasPrefix(clientID, "https://") {
		return s.resolveCIMD(ctx, clientID)
	}
	return nil, &AuthError{Code: "invalid_client", Message: "Unknown client", Status: http.StatusBadRequest}
}

func (s *Store) fetchCIMDDocument(ctx context.Context, rawURL string) (map[string]any, error) {
	parsed, err := url.Parse(rawURL)
	if err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata URL is not allowed", Status: http.StatusBadRequest}
	}
	host := strings.ToLower(parsed.Hostname())
	if _, ok := s.cimdHosts[host]; !ok {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata URL is not allowed", Status: http.StatusBadRequest}
	}
	ips, err := s.lookupIPFn(ctx, host)
	if err != nil || len(ips) == 0 {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata host could not be resolved", Status: http.StatusBadRequest}
	}
	for _, ip := range ips {
		if !IsPublicIP(ip) {
			return nil, &AuthError{Code: "invalid_client", Message: "Client metadata host is not public", Status: http.StatusBadRequest}
		}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata URL is not allowed", Status: http.StatusBadRequest}
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("User-Agent", ClientMetaUA)
	resp, err := s.httpClient.Do(req)
	if err != nil {
		return nil, &AuthError{Code: "invalid_client", Message: fmt.Sprintf("Client metadata fetch failed: %v", err), Status: http.StatusBadRequest}
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 && resp.StatusCode < 400 {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata fetch failed: redirect refused", Status: http.StatusBadRequest}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, &AuthError{Code: "invalid_client", Message: fmt.Sprintf("Client metadata fetch failed: HTTP %d", resp.StatusCode), Status: http.StatusBadRequest}
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4097))
	if err != nil {
		return nil, &AuthError{Code: "invalid_client", Message: fmt.Sprintf("Client metadata fetch failed: %v", err), Status: http.StatusBadRequest}
	}
	if len(body) > 4096 {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata document is too large", Status: http.StatusBadRequest}
	}
	var doc map[string]any
	if err := json.Unmarshal(body, &doc); err != nil || doc == nil {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata is not JSON", Status: http.StatusBadRequest}
	}
	return doc, nil
}

func (s *Store) resolveCIMD(ctx context.Context, rawURL string) (*ClientRecord, error) {
	parsed, err := url.Parse(rawURL)
	if err != nil || parsed.Scheme != "https" || parsed.Hostname() == "" {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata host is not allowed", Status: http.StatusBadRequest}
	}
	if _, ok := s.cimdHosts[strings.ToLower(parsed.Hostname())]; !ok {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata host is not allowed", Status: http.StatusBadRequest}
	}

	now := s.nowFn()
	s.cimdMu.Lock()
	cached, ok := s.cimdCache[rawURL]
	s.cimdMu.Unlock()
	if ok && now.Sub(cached.fetchedAt) < 300*time.Second {
		cp := cached.client
		return &cp, nil
	}

	doc, err := s.fetchCIMDDocument(ctx, rawURL)
	if err != nil {
		return nil, err
	}
	if doc["client_id"] != rawURL {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata does not identify itself", Status: http.StatusBadRequest}
	}
	rawRedirects, ok := doc["redirect_uris"].([]any)
	if !ok || len(rawRedirects) == 0 {
		return nil, &AuthError{Code: "invalid_client", Message: "Client metadata has no redirect URIs", Status: http.StatusBadRequest}
	}
	redirects := make([]string, 0, len(rawRedirects))
	for _, r := range rawRedirects {
		redirects = append(redirects, fmt.Sprint(r))
	}
	method, _ := doc["token_endpoint_auth_method"].(string)
	var methods []string
	if sup, ok := doc["token_endpoint_auth_methods_supported"].([]any); ok {
		for _, m := range sup {
			if ms, ok := m.(string); ok {
				methods = append(methods, ms)
			}
		}
	} else if method != "" {
		methods = []string{method}
	}
	if !slices.Contains(methods, "none") && method != "" && method != "none" {
		return nil, &AuthError{Code: "invalid_client", Message: "This client does not support public token exchange", Status: http.StatusBadRequest}
	}

	rec := ClientRecord{ClientID: rawURL, RedirectURIs: redirects, GrantTypes: "authorization_code", AuthMethod: "none"}
	s.cimdMu.Lock()
	s.cimdCache[rawURL] = cachedCIMD{client: rec, fetchedAt: s.nowFn()}
	s.cimdMu.Unlock()
	return &rec, nil
}

func (s *Store) CreatePending(ctx context.Context, params map[string]string) (string, error) {
	clientID := params["client_id"]
	redirectURI := params["redirect_uri"]
	challenge := params["code_challenge"]
	method := params["code_challenge_method"]
	state := params["state"]
	resource := params["resource"]
	if resource == "" {
		resource = s.config.Resource
	}
	scopeStr := params["scope"]
	if scopeStr == "" {
		scopeStr = ScopeRead + " " + ScopeWrite
	}

	if params["response_type"] != "code" {
		return "", &AuthError{Code: "invalid_request", Message: "response_type must be code", Status: http.StatusBadRequest}
	}
	if method != "S256" || !secretRe.MatchString(challenge) {
		return "", &AuthError{Code: "invalid_request", Message: "PKCE S256 is required", Status: http.StatusBadRequest}
	}
	if !validState(state) {
		return "", &AuthError{Code: "invalid_request", Message: "state is required", Status: http.StatusBadRequest}
	}
	if resource != s.config.Resource {
		return "", &AuthError{Code: "invalid_target", Message: "Unknown resource", Status: http.StatusBadRequest}
	}
	normalized, err := NormalizeScopes(SplitScopes(scopeStr))
	if err != nil {
		return "", err
	}
	client, err := s.ResolveClient(ctx, clientID)
	if err != nil {
		return "", err
	}
	if !slices.Contains(client.RedirectURIs, redirectURI) {
		return "", &AuthError{Code: "invalid_request", Message: "Redirect URI is not registered for this client", Status: http.StatusBadRequest}
	}
	requestID, err := RandomSecret()
	if err != nil {
		return "", err
	}
	now := s.nowFn().Unix()
	err = s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		if _, err := conn.ExecContext(ctx, "DELETE FROM oauth_pending WHERE expires_at <= ?", now); err != nil {
			return err
		}
		var pending int
		if err := conn.QueryRowContext(ctx, "SELECT COUNT(*) FROM oauth_pending WHERE expires_at > ? AND used=0", now).Scan(&pending); err != nil {
			return err
		}
		if pending >= MaxPending {
			return &AuthError{Code: "slow_down", Message: "Too many pending authorization requests", Status: http.StatusTooManyRequests}
		}
		_, err := conn.ExecContext(
			ctx,
			"INSERT INTO oauth_pending(request_hash,client_id,redirect_uri,resource,scopes,state,code_challenge,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
			TokenHash(requestID), clientID, redirectURI, resource, strings.Join(normalized, " "), state, challenge, now, now+PendingTTL,
		)
		return err
	})
	if err != nil {
		return "", err
	}
	return requestID, nil
}

type pendingRow struct {
	clientID      string
	redirectURI   string
	resource      string
	scopes        string
	state         string
	codeChallenge string
	expiresAt     int64
	viewedUID     string
}

func loadPendingRow(ctx context.Context, q interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}, requestID string) (*pendingRow, error) {
	var r pendingRow
	err := q.QueryRowContext(ctx, "SELECT client_id,redirect_uri,resource,scopes,state,code_challenge,expires_at,viewed_uid FROM oauth_pending WHERE request_hash=? AND used=0", TokenHash(requestID)).
		Scan(&r.clientID, &r.redirectURI, &r.resource, &r.scopes, &r.state, &r.codeChallenge, &r.expiresAt, &r.viewedUID)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, &AuthError{Code: "not_found", Message: "Authorization request is unavailable", Status: http.StatusNotFound}
	}
	if err != nil {
		return nil, err
	}
	return &r, nil
}

func (s *Store) clientLabel(ctx context.Context, clientID string) string {
	if !strings.HasPrefix(clientID, "https://") {
		var name string
		if err := s.db.QueryRowContext(ctx, "SELECT client_name FROM oauth_clients WHERE client_id=?", clientID).Scan(&name); err == nil && name != "" {
			if len(name) > 80 {
				return name[:80]
			}
			return name
		}
		return "MCP client"
	}
	u, err := url.Parse(clientID)
	if err != nil {
		return "MCP client"
	}
	host := strings.ToLower(u.Hostname())
	if strings.HasSuffix(host, "claude.ai") || strings.HasSuffix(host, "claude.com") {
		return "Claude"
	}
	if strings.HasSuffix(host, "chatgpt.com") || strings.HasSuffix(host, "openai.com") {
		return "ChatGPT"
	}
	return "MCP client"
}

func (s *Store) DescribePending(ctx context.Context, requestID, uid string) (map[string]any, error) {
	var row *pendingRow
	now := s.nowFn().Unix()
	err := s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		var err error
		row, err = loadPendingRow(ctx, conn, requestID)
		if err != nil {
			return err
		}
		if row.expiresAt <= now {
			return &AuthError{Code: "not_found", Message: "Authorization request expired", Status: http.StatusNotFound}
		}
		if uid != "" {
			if _, err := conn.ExecContext(ctx, `UPDATE oauth_pending SET viewed_uid=? WHERE request_hash=? AND viewed_uid=""`, uid, TokenHash(requestID)); err != nil {
				return err
			}
			row, err = loadPendingRow(ctx, conn, requestID)
			if err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	redirectHost := ""
	if u, perr := url.Parse(row.redirectURI); perr == nil {
		redirectHost = u.Hostname()
	}
	return map[string]any{
		"request_id":    requestID,
		"client_name":   s.clientLabel(ctx, row.clientID),
		"redirect_host": redirectHost,
		"scopes":        SplitScopes(row.scopes),
		"expires_at":    row.expiresAt,
	}, nil
}

func (s *Store) Approve(ctx context.Context, requestID, idToken string, approved bool) (string, error) {
	user, err := s.identity.Verify(ctx, idToken)
	if err != nil {
		return "", err
	}
	now := s.nowFn().Unix()
	var redirectOut string
	err = s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		row, err := loadPendingRow(ctx, conn, requestID)
		if err != nil {
			return err
		}
		if row.expiresAt <= now {
			return &AuthError{Code: "not_found", Message: "Authorization request expired", Status: http.StatusNotFound}
		}
		if row.viewedUID != "" && row.viewedUID != user.UID {
			return &AuthError{Code: "access_denied", Message: "Approve from the account that opened the page", Status: http.StatusForbidden}
		}
		if _, err := conn.ExecContext(ctx, "UPDATE oauth_pending SET used=1 WHERE request_hash=? AND used=0", TokenHash(requestID)); err != nil {
			return err
		}
		u, perr := url.Parse(row.redirectURI)
		if perr != nil {
			return perr
		}
		q := u.Query()
		if !approved {
			q.Set("error", "access_denied")
			q.Set("state", row.state)
			q.Set("iss", s.config.Issuer)
		} else {
			code, err := RandomSecret()
			if err != nil {
				return err
			}
			if _, err := conn.ExecContext(
				ctx,
				"INSERT INTO oauth_codes(code_hash,client_id,uid,email,redirect_uri,resource,scopes,code_challenge,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
				TokenHash(code), row.clientID, user.UID, user.Email, row.redirectURI, row.resource, row.scopes, row.codeChallenge, now, now+CodeTTL,
			); err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, "UPDATE oauth_clients SET used=1 WHERE client_id=?", row.clientID); err != nil {
				return err
			}
			q.Set("code", code)
			q.Set("state", row.state)
			q.Set("iss", s.config.Issuer)
		}
		u.RawQuery = q.Encode()
		u.Fragment = ""
		redirectOut = u.String()
		return nil
	})
	if err != nil {
		return "", err
	}
	return redirectOut, nil
}

func issueTokens(ctx context.Context, conn *sql.Conn, grantID string, now int64) (string, string, error) {
	access, err := RandomSecret()
	if err != nil {
		return "", "", err
	}
	refresh, err := RandomSecret()
	if err != nil {
		return "", "", err
	}
	if _, err := conn.ExecContext(ctx, "INSERT INTO oauth_access(token_hash,grant_id,created_at,expires_at) VALUES(?,?,?,?)", TokenHash(access), grantID, now, now+AccessTTL); err != nil {
		return "", "", err
	}
	if _, err := conn.ExecContext(ctx, "INSERT INTO oauth_refresh(token_hash,grant_id,created_at,expires_at) VALUES(?,?,?,?)", TokenHash(refresh), grantID, now, now+RefreshTTL); err != nil {
		return "", "", err
	}
	return access, refresh, nil
}

func tokenResponse(access, refresh, scopes string, now, grantExpires int64) map[string]any {
	expiresIn := max(0, min(AccessTTL, grantExpires-now))
	return map[string]any{
		"access_token":  access,
		"refresh_token": refresh,
		"token_type":    "Bearer",
		"expires_in":    expiresIn,
		"scope":         scopes,
	}
}

func (s *Store) ExchangeCode(ctx context.Context, code, clientID, redirectURI, verifier, resource string) (map[string]any, error) {
	now := s.nowFn().Unix()
	if !secretRe.MatchString(code) || !verifierRe.MatchString(verifier) {
		return nil, &AuthError{Code: "invalid_grant", Message: "Invalid code or verifier", Status: http.StatusBadRequest}
	}
	if resource != "" && resource != s.config.Resource {
		return nil, &AuthError{Code: "invalid_target", Message: "Unknown resource", Status: http.StatusBadRequest}
	}

	var resp map[string]any
	err := s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		var row struct {
			clientID, uid, email, redirectURI, resource, scopes, codeChallenge string
			expiresAt                                                          int64
			used                                                               int
		}
		err := conn.QueryRowContext(
			ctx,
			"SELECT client_id,uid,email,redirect_uri,resource,scopes,code_challenge,expires_at,used FROM oauth_codes WHERE code_hash=?",
			TokenHash(code),
		).Scan(&row.clientID, &row.uid, &row.email, &row.redirectURI, &row.resource, &row.scopes, &row.codeChallenge, &row.expiresAt, &row.used)
		sum := sha256.Sum256([]byte(verifier))
		expectedChallenge := base64.RawURLEncoding.EncodeToString(sum[:])
		if errors.Is(err, sql.ErrNoRows) || row.used != 0 || row.expiresAt <= now || row.clientID != clientID || row.redirectURI != redirectURI || row.resource != s.config.Resource || !ConstantEqual(row.codeChallenge, expectedChallenge) {
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return err
			}
			return &AuthError{Code: "invalid_grant", Message: "Invalid or expired code", Status: http.StatusBadRequest}
		}
		if _, err := conn.ExecContext(ctx, "UPDATE oauth_codes SET used=1 WHERE code_hash=? AND used=0", TokenHash(code)); err != nil {
			return err
		}
		grantID, err := RandomSecret()
		if err != nil {
			return err
		}
		expires := now + RefreshTTL
		if _, err := conn.ExecContext(
			ctx,
			"INSERT INTO oauth_grants(id,uid,email,client_id,resource,scopes,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
			grantID, row.uid, row.email, clientID, s.config.Resource, row.scopes, now, expires,
		); err != nil {
			return err
		}
		access, refresh, err := issueTokens(ctx, conn, grantID, now)
		if err != nil {
			return err
		}
		if _, err := conn.ExecContext(
			ctx,
			"INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)",
			now, "token.issue", row.uid, clientID, "authorization_code",
		); err != nil {
			return err
		}
		resp = tokenResponse(access, refresh, row.scopes, now, expires)
		return nil
	})
	if err != nil {
		return nil, err
	}
	return resp, nil
}

func (s *Store) Refresh(ctx context.Context, refreshToken, clientID, resource, scope string) (map[string]any, error) {
	now := s.nowFn().Unix()
	if !secretRe.MatchString(refreshToken) {
		return nil, &AuthError{Code: "invalid_grant", Message: "Invalid refresh token", Status: http.StatusBadRequest}
	}
	if resource != "" && resource != s.config.Resource {
		return nil, &AuthError{Code: "invalid_target", Message: "Unknown resource", Status: http.StatusBadRequest}
	}

	var resp map[string]any
	var replayDetected bool
	err := s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		var row struct {
			grantID, uid, grantClient, grantResource, grantScopes string
			expiresAt, grantExpires                               int64
			used, revoked                                         int
		}
		err := conn.QueryRowContext(
			ctx,
			`SELECT r.grant_id, g.uid, g.client_id, g.resource, g.scopes, r.expires_at, g.expires_at, r.used, g.revoked
			 FROM oauth_refresh r JOIN oauth_grants g ON g.id=r.grant_id WHERE r.token_hash=?`,
			TokenHash(refreshToken),
		).Scan(&row.grantID, &row.uid, &row.grantClient, &row.grantResource, &row.grantScopes, &row.expiresAt, &row.grantExpires, &row.used, &row.revoked)
		if errors.Is(err, sql.ErrNoRows) || row.grantClient != clientID || row.grantResource != s.config.Resource {
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return err
			}
			return &AuthError{Code: "invalid_grant", Message: "Invalid refresh token", Status: http.StatusBadRequest}
		}
		if row.used != 0 {
			if _, err := conn.ExecContext(ctx, "UPDATE oauth_grants SET revoked=1 WHERE id=?", row.grantID); err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, "UPDATE oauth_access SET revoked=1 WHERE grant_id=?", row.grantID); err != nil {
				return err
			}
			if _, err := conn.ExecContext(ctx, "INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)", now, "token.replay", row.uid, clientID, row.grantID); err != nil {
				return err
			}
			// Return nil so withImmediateTx commits the revocation + audit before returning the error.
			replayDetected = true
			return nil
		}
		if row.revoked != 0 || row.expiresAt <= now || row.grantExpires <= now {
			return &AuthError{Code: "invalid_grant", Message: "Grant expired or revoked", Status: http.StatusBadRequest}
		}
		grantScopes := SplitScopes(row.grantScopes)
		requested := grantScopes
		if strings.TrimSpace(scope) != "" {
			var serr error
			requested, serr = NormalizeScopes(SplitScopes(scope))
			if serr != nil {
				return serr
			}
			for _, item := range requested {
				if !slices.Contains(grantScopes, item) {
					return &AuthError{Code: "invalid_scope", Message: "Refresh cannot expand scopes", Status: http.StatusBadRequest}
				}
			}
		}
		if _, err := conn.ExecContext(ctx, "UPDATE oauth_refresh SET used=1 WHERE token_hash=? AND used=0", TokenHash(refreshToken)); err != nil {
			return err
		}
		access, nextRefresh, err := issueTokens(ctx, conn, row.grantID, now)
		if err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, "INSERT INTO oauth_audit(at,event,uid,client_id,detail) VALUES(?,?,?,?,?)", now, "token.refresh", row.uid, clientID, row.grantID); err != nil {
			return err
		}
		resp = tokenResponse(access, nextRefresh, strings.Join(requested, " "), now, row.grantExpires)
		return nil
	})
	if err != nil {
		return nil, err
	}
	if replayDetected {
		return nil, &AuthError{Code: "invalid_grant", Message: "Refresh token reuse detected", Status: http.StatusBadRequest}
	}
	return resp, nil
}

func (s *Store) VerifyAccess(ctx context.Context, token, requiredScope string) (*Identity, error) {
	now := s.nowFn().Unix()
	if !secretRe.MatchString(token) {
		return nil, &AuthError{Code: "invalid_token", Message: "Invalid access token", Status: http.StatusUnauthorized}
	}
	var grantID, uid, email, clientID, scopesRaw string
	var expiresAt, grantExpires int64
	var accessRevoked, grantRevoked int
	err := s.db.QueryRowContext(
		ctx,
		`SELECT a.grant_id, a.expires_at, a.revoked, g.uid, g.email, g.client_id, g.scopes, g.expires_at, g.revoked
		 FROM oauth_access a JOIN oauth_grants g ON g.id=a.grant_id WHERE a.token_hash=?`,
		TokenHash(token),
	).Scan(&grantID, &expiresAt, &accessRevoked, &uid, &email, &clientID, &scopesRaw, &grantExpires, &grantRevoked)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, &AuthError{Code: "invalid_token", Message: "Access token expired or revoked", Status: http.StatusUnauthorized}
	}
	if err != nil {
		return nil, err
	}
	if accessRevoked != 0 || grantRevoked != 0 || grantExpires <= now || expiresAt <= now {
		return nil, &AuthError{Code: "invalid_token", Message: "Access token expired or revoked", Status: http.StatusUnauthorized}
	}
	scopes := SplitScopes(scopesRaw)
	if requiredScope != "" && !slices.Contains(scopes, requiredScope) {
		return nil, &AuthError{Code: "insufficient_scope", Message: "The token lacks the required scope", Status: http.StatusForbidden, Scopes: scopes}
	}
	exp := min(expiresAt, grantExpires)
	return &Identity{
		UID:       uid,
		Email:     email,
		ClientID:  clientID,
		Scopes:    scopes,
		GrantID:   grantID,
		ExpiresAt: time.Unix(exp, 0).UTC(),
	}, nil
}

func (s *Store) Revoke(ctx context.Context, token, clientID string) error {
	if token == "" {
		return nil
	}
	now := s.nowFn().Unix()
	hash := TokenHash(token)
	return s.withImmediateTx(ctx, func(conn *sql.Conn) error {
		for _, table := range []string{"oauth_access", "oauth_refresh"} {
			var grantID string
			err := conn.QueryRowContext(ctx, "SELECT grant_id FROM "+table+" WHERE token_hash=?", hash).Scan(&grantID)
			if errors.Is(err, sql.ErrNoRows) {
				continue
			}
			if err != nil {
				return err
			}
			var grantClient string
			err = conn.QueryRowContext(ctx, "SELECT client_id FROM oauth_grants WHERE id=?", grantID).Scan(&grantClient)
			if err != nil && !errors.Is(err, sql.ErrNoRows) {
				return err
			}
			if grantClient == clientID {
				if _, err := conn.ExecContext(ctx, "UPDATE oauth_grants SET revoked=1 WHERE id=?", grantID); err != nil {
					return err
				}
				if _, err := conn.ExecContext(ctx, "UPDATE oauth_access SET revoked=1 WHERE grant_id=?", grantID); err != nil {
					return err
				}
				if _, err := conn.ExecContext(ctx, "INSERT INTO oauth_audit(at,event,client_id,detail) VALUES(?,?,?,?)", now, "token.revoke", clientID, grantID); err != nil {
					return err
				}
			}
		}
		return nil
	})
}

func (s *Store) TokenVerifier() mcpauthsdk.TokenVerifier {
	return func(ctx context.Context, token string, _ *http.Request) (*mcpauthsdk.TokenInfo, error) {
		ident, err := s.VerifyAccess(ctx, token, "")
		if err != nil {
			return nil, fmt.Errorf("%w: %v", mcpauthsdk.ErrInvalidToken, err)
		}
		return &mcpauthsdk.TokenInfo{
			Scopes:     ident.Scopes,
			Expiration: ident.ExpiresAt,
			UserID:     ident.UID,
			Extra: map[string]any{
				"email":     ident.Email,
				"client_id": ident.ClientID,
				"grant_id":  ident.GrantID,
			},
		}, nil
	}
}

func IdentityFromContext(ctx context.Context) *Identity {
	info := mcpauthsdk.TokenInfoFromContext(ctx)
	if info == nil {
		return nil
	}
	email, _ := info.Extra["email"].(string)
	clientID, _ := info.Extra["client_id"].(string)
	grantID, _ := info.Extra["grant_id"].(string)
	return &Identity{
		UID:       info.UserID,
		Email:     email,
		ClientID:  clientID,
		Scopes:    append([]string(nil), info.Scopes...),
		GrantID:   grantID,
		ExpiresAt: info.Expiration,
	}
}
