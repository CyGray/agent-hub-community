package mcpauth

import (
	"context"
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"strings"
	"sync"
	"time"
)

const (
	FirebaseJWKSURL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
	defaultJWKTTL   = time.Hour
)

type SignatureVerifier interface {
	Verify(ctx context.Context, message, signature []byte, kid string) bool
}

type JWKCache struct {
	url       string
	ttl       time.Duration
	client    *http.Client
	mu        sync.Mutex
	keys      map[string]*rsa.PublicKey
	fetchedAt time.Time
	nowFn     func() time.Time
}

func NewJWKCache(jwkURL string, ttl time.Duration, client *http.Client) *JWKCache {
	if jwkURL == "" {
		jwkURL = FirebaseJWKSURL
	}
	if ttl <= 0 {
		ttl = defaultJWKTTL
	}
	if client == nil {
		client = &http.Client{Timeout: 10 * time.Second}
	}
	return &JWKCache{
		url:    jwkURL,
		ttl:    ttl,
		client: client,
		keys:   make(map[string]*rsa.PublicKey),
		nowFn:  time.Now,
	}
}

func ParseJWKS(data []byte) (map[string]*rsa.PublicKey, error) {
	var doc struct {
		Keys []struct {
			Kty string `json:"kty"`
			Kid string `json:"kid"`
			N   string `json:"n"`
			E   string `json:"e"`
		} `json:"keys"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		return nil, err
	}
	out := make(map[string]*rsa.PublicKey)
	for _, item := range doc.Keys {
		if item.Kty != "RSA" || item.Kid == "" || item.N == "" || item.E == "" {
			continue
		}
		nBytes, err := b64urlDecode(item.N)
		if err != nil {
			continue
		}
		eBytes, err := b64urlDecode(item.E)
		if err != nil {
			continue
		}
		n := new(big.Int).SetBytes(nBytes)
		e := new(big.Int).SetBytes(eBytes)
		if n.Sign() <= 0 || e.Sign() <= 0 || !e.IsInt64() {
			continue
		}
		out[item.Kid] = &rsa.PublicKey{N: n, E: int(e.Int64())}
	}
	return out, nil
}

func (c *JWKCache) refresh(ctx context.Context) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.url, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Accept", "application/json")
	resp, err := c.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("JWKS fetch returned %d", resp.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 512*1024))
	if err != nil {
		return err
	}
	keys, err := ParseJWKS(body)
	if err != nil {
		return err
	}
	if len(keys) == 0 {
		return errors.New("JWK set contained no usable RSA keys")
	}
	c.keys = keys
	c.fetchedAt = c.nowFn()
	return nil
}

func (c *JWKCache) key(ctx context.Context, kid string, force bool) (*rsa.PublicKey, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if force || len(c.keys) == 0 || c.nowFn().Sub(c.fetchedAt) > c.ttl {
		if err := c.refresh(ctx); err != nil && force {
			return nil, err
		}
	}
	return c.keys[kid], nil
}

func (c *JWKCache) Verify(ctx context.Context, message, signature []byte, kid string) bool {
	for _, force := range []bool{false, true} {
		pub, err := c.key(ctx, kid, force)
		if err != nil || pub == nil {
			continue
		}
		if RSAPKCS1SHA256Verify(message, signature, pub) {
			return true
		}
	}
	return false
}

func RSAPKCS1SHA256Verify(message, signature []byte, pub *rsa.PublicKey) bool {
	if pub == nil || pub.N == nil || len(signature) != pub.Size() {
		return false
	}
	sum := sha256.Sum256(message)
	return rsa.VerifyPKCS1v15(pub, crypto.SHA256, sum[:], signature) == nil
}

func b64urlDecode(s string) ([]byte, error) {
	return base64.RawURLEncoding.DecodeString(strings.TrimRight(s, "="))
}

type VerifiedUser struct {
	UID      string
	Email    string
	AuthTime int64
}

type IdentityVerifier struct {
	ProjectID string
	Allowed   map[string]struct{}
	JWKS      SignatureVerifier
	NowFn     func() time.Time
}

func NewIdentityVerifier(fb FirebaseConfig, allowedEmails []string, jwks SignatureVerifier) *IdentityVerifier {
	allowed := make(map[string]struct{}, len(allowedEmails))
	for _, e := range allowedEmails {
		if s := strings.ToLower(strings.TrimSpace(e)); s != "" {
			allowed[s] = struct{}{}
		}
	}
	if jwks == nil {
		jwks = NewJWKCache(FirebaseJWKSURL, defaultJWKTTL, nil)
	}
	return &IdentityVerifier{
		ProjectID: fb.ProjectID,
		Allowed:   allowed,
		JWKS:      jwks,
		NowFn:     time.Now,
	}
}

func (v *IdentityVerifier) Verify(ctx context.Context, idToken string) (*VerifiedUser, error) {
	now := float64(v.NowFn().Unix())
	parts := strings.Split(idToken, ".")
	if len(parts) != 3 {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}
	headerBytes, err := b64urlDecode(parts[0])
	if err != nil {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}
	payloadBytes, err := b64urlDecode(parts[1])
	if err != nil {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}
	signature, err := b64urlDecode(parts[2])
	if err != nil {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}

	var header struct {
		Alg string `json:"alg"`
		Kid string `json:"kid"`
	}
	if err := json.Unmarshal(headerBytes, &header); err != nil {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}
	var payload map[string]any
	if err := json.Unmarshal(payloadBytes, &payload); err != nil || payload == nil {
		return nil, &AuthError{Code: "invalid_token", Message: "Malformed identity token", Status: http.StatusUnauthorized}
	}
	if header.Alg != "RS256" || header.Kid == "" {
		return nil, &AuthError{Code: "invalid_token", Message: "Unsupported token algorithm", Status: http.StatusUnauthorized}
	}
	if !v.JWKS.Verify(ctx, []byte(parts[0]+"."+parts[1]), signature, header.Kid) {
		return nil, &AuthError{Code: "invalid_token", Message: "Token signature is invalid", Status: http.StatusUnauthorized}
	}

	expectedIss := "https://securetoken.google.com/" + v.ProjectID
	iss, _ := payload["iss"].(string)
	aud, _ := payload["aud"].(string)
	if iss != expectedIss || aud != v.ProjectID {
		return nil, &AuthError{Code: "invalid_token", Message: "Token audience or issuer is wrong", Status: http.StatusUnauthorized}
	}

	numClaim := func(name string) (float64, bool) {
		val, ok := payload[name]
		if !ok {
			return 0, false
		}
		f, ok := val.(float64)
		return f, ok
	}
	exp, okExp := numClaim("exp")
	if !okExp {
		return nil, &AuthError{Code: "invalid_token", Message: "Token is missing exp", Status: http.StatusUnauthorized}
	}
	iat, okIat := numClaim("iat")
	if !okIat {
		return nil, &AuthError{Code: "invalid_token", Message: "Token is missing iat", Status: http.StatusUnauthorized}
	}
	authTime, okAuth := numClaim("auth_time")
	if !okAuth {
		return nil, &AuthError{Code: "invalid_token", Message: "Token is missing auth_time", Status: http.StatusUnauthorized}
	}
	if exp <= now || iat > now+300 || authTime > now+300 {
		return nil, &AuthError{Code: "invalid_token", Message: "Token is expired or not yet valid", Status: http.StatusUnauthorized}
	}

	sub, _ := payload["sub"].(string)
	userIDVal, hasUserID := payload["user_id"]
	userID, _ := userIDVal.(string)
	uid := sub
	if uid == "" {
		uid = userID
	}
	if uid == "" || (hasUserID && userIDVal != nil && userID != uid) {
		return nil, &AuthError{Code: "invalid_token", Message: "Token subject is invalid", Status: http.StatusUnauthorized}
	}

	fbObj, _ := payload["firebase"].(map[string]any)
	provider, _ := fbObj["sign_in_provider"].(string)
	emailVerified, _ := payload["email_verified"].(bool)
	if provider != "google.com" || !emailVerified {
		return nil, &AuthError{Code: "invalid_token", Message: "A verified Google account is required", Status: http.StatusUnauthorized}
	}
	rawEmail, _ := payload["email"].(string)
	email := strings.ToLower(strings.TrimSpace(rawEmail))
	if _, ok := v.Allowed[email]; !ok {
		return nil, &AuthError{Code: "access_denied", Message: "This account is not allowed to use Agent Hub", Status: http.StatusForbidden}
	}
	return &VerifiedUser{UID: uid, Email: email, AuthTime: int64(authTime)}, nil
}
