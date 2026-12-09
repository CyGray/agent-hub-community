package main

import (
	"agent-hub/internal/mcpauth"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

type fakeVerifier struct{}

func (fakeVerifier) Verify(_ context.Context, token string) (*mcpauth.VerifiedUser, error) {
	if token == "allowed" {
		return &mcpauth.VerifiedUser{UID: "id", Email: "admin@example.com", AuthTime: time.Now().Unix()}, nil
	}
	return nil, &mcpauth.AuthError{Status: 403}
}
func TestGatewayBoundary(t *testing.T) {
	upstreamCalls := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		upstreamCalls++
		if r.Header.Get("Cookie") != "" {
			t.Error("cookie leaked upstream")
		}
		if r.Method == "POST" && r.Header.Get("Origin") != "http://"+r.Host {
			t.Error("origin not rewritten")
		}
		if r.URL.Path == "/" {
			w.Header().Set("Content-Type", "text/html")
			w.Write([]byte("<html><body>private</body></html>"))
			return
		}
		w.Write([]byte("private"))
	}))
	defer upstream.Close()
	target, _ := url.Parse(upstream.URL)
	g := newGateway(mcpauth.FirebaseConfig{ProjectID: "test", AuthDomain: "test.firebaseapp.com", APIKey: "test"}, fakeVerifier{}, target)
	request := func(method, path, body, site string, cookie *http.Cookie) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, origin+path, strings.NewReader(body))
		if site != "" {
			r.Header.Set("Origin", site)
		}
		if body != "" {
			r.Header.Set("Content-Type", "application/json")
		}
		if cookie != nil {
			r.AddCookie(cookie)
		}
		w := httptest.NewRecorder()
		g.ServeHTTP(w, r)
		return w
	}
	for _, p := range []string{"/api/projects", "/api/conversations", "/api/files", "/api/conversations/x/terminal/ws", "/app.js", "/sw.js", "/api/health", "/api/uploads/x", "//api/projects", "/api/%70rojects"} {
		if w := request("GET", p, "", "", nil); w.Code != 401 {
			t.Errorf("%s: %d", p, w.Code)
		}
	}
	if w := request("GET", "/", "", "", nil); w.Code != 303 {
		t.Fatal(w.Code)
	}
	if w := request("GET", prefix+"login", "", "", nil); w.Code != 200 || !strings.Contains(w.Body.String(), "Continue with Google") {
		t.Fatal(w.Code)
	}
	if w := request("POST", prefix+"session", `{"id_token":"denied"}`, origin, nil); w.Code != 403 {
		t.Fatal(w.Code)
	}
	if w := request("POST", prefix+"session", `{"id_token":"allowed"}`, "https://evil.test", nil); w.Code != 403 {
		t.Fatal(w.Code)
	}
	if upstreamCalls != 0 {
		t.Fatal("unauthenticated upstream access")
	}
	w := request("POST", prefix+"session", `{"id_token":"allowed"}`, origin, nil)
	if w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	c := w.Result().Cookies()[0]
	if !c.Secure || !c.HttpOnly || c.Path != "/" || c.Domain != "" || c.SameSite != http.SameSiteLaxMode {
		t.Fatal("insecure session cookie")
	}
	if w = request("GET", "/", "", "", c); w.Code != 200 || !strings.Contains(w.Body.String(), "Sign out") || !strings.Contains(w.Header().Get("Cache-Control"), "no-store") {
		t.Fatal(w.Code, w.Body.String())
	}
	if w = request("POST", "/api/tasks", "{}", "", c); w.Code != 403 {
		t.Fatal(w.Code)
	}
	if w = request("POST", "/api/tasks", "{}", "https://evil.test", c); w.Code != 403 {
		t.Fatal(w.Code)
	}
	if w = request("POST", "/api/tasks", "{}", origin, c); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if w = request("GET", "/api/projects", "", "", c); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if w = request("GET", "/api/push/vapid-public-key", "", "", c); w.Code != 403 {
		t.Fatal(w.Code)
	}
	if w = request("GET", "/sw.js", "", "", c); w.Code != 200 || strings.Contains(w.Body.String(), "addAll") {
		t.Fatal(w.Code)
	}
	if w = request("POST", prefix+"logout", "", origin, c); w.Code != 200 {
		t.Fatal(w.Code)
	}
	if w = request("GET", "/api/projects", "", "", c); w.Code != 401 {
		t.Fatal(w.Code)
	}
	if w = request("GET", prefix+"session", "", "", c); w.Code != 401 {
		t.Fatal(w.Code)
	}
	var body map[string]string
	_ = json.Unmarshal(w.Body.Bytes(), &body)
	if body["message"] != "Sign in required" {
		t.Fatal(body)
	}
}
