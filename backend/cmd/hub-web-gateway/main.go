package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"agent-hub/internal/mcpauth"
)

var host = "hub.example.invalid"
var origin = "https://" + host

const (
	cookieName = "__Host-agent-hub"
	prefix     = "/__hub_auth/"
	lifetime   = 8 * time.Hour
)

type verifier interface {
	Verify(context.Context, string) (*mcpauth.VerifiedUser, error)
}
type session struct {
	user    *mcpauth.VerifiedUser
	ctx     context.Context
	cancel  context.CancelFunc
	expires time.Time
}
type gateway struct {
	verifier verifier
	firebase mcpauth.FirebaseConfig
	proxy    *httputil.ReverseProxy
	mu       sync.Mutex
	sessions map[string]*session
	slots    chan struct{}
}

func randomID() string {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return base64.RawURLEncoding.EncodeToString(b)
}
func noCache(h http.Header) {
	h.Set("Cache-Control", "private, no-store, max-age=0")
	h.Set("Pragma", "no-cache")
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Frame-Options", "DENY")
	h.Set("X-Robots-Tag", "noindex, nofollow")
}
func reply(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"message": msg})
}
func sessionCookie(w http.ResponseWriter, id string, age int) {
	http.SetCookie(w, &http.Cookie{Name: cookieName, Value: id, Path: "/", Secure: true, HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: age})
}
func (g *gateway) revoke(id string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if s := g.sessions[id]; s != nil {
		s.cancel()
		delete(g.sessions, id)
	}
}
func (g *gateway) get(r *http.Request) (string, *session) {
	c, e := r.Cookie(cookieName)
	if e != nil {
		return "", nil
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	s := g.sessions[c.Value]
	if s != nil && (time.Now().After(s.expires) || s.ctx.Err() != nil) {
		s.cancel()
		delete(g.sessions, c.Value)
		s = nil
	}
	return c.Value, s
}
func (g *gateway) issue(u *mcpauth.VerifiedUser) (string, bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	for id, s := range g.sessions {
		if s.ctx.Err() != nil {
			s.cancel()
			delete(g.sessions, id)
		}
	}
	if len(g.sessions) >= 128 {
		return "", false
	}
	id := randomID()
	expires := time.Now().Add(lifetime)
	ctx, cancel := context.WithDeadline(context.Background(), expires)
	g.sessions[id] = &session{u, ctx, cancel, expires}
	return id, true
}
func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	noCache(w.Header())
	if r.Host != host && r.Host != host+":443" {
		reply(w, 403, "Untrusted host")
		return
	}
	origins := r.Header.Values("Origin")
	if len(origins) > 1 || (len(origins) == 1 && origins[0] != origin) {
		reply(w, 403, "Untrusted origin")
		return
	}
	mutation := r.Method != "GET" && r.Method != "HEAD"
	upgrade := strings.EqualFold(r.Header.Get("Upgrade"), "websocket")
	if (mutation || upgrade) && (len(origins) != 1 || r.Header.Get("Sec-Fetch-Site") == "cross-site") {
		reply(w, 403, "Same-origin request required")
		return
	}
	if r.Header.Get("Sec-Fetch-Site") == "cross-site" && (r.URL.Path != "/" && r.URL.Path != prefix+"login") {
		reply(w, 403, "Cross-site request denied")
		return
	}
	id, s := g.get(r)
	switch r.URL.Path {
	case prefix + "login":
		if r.Method != "GET" {
			reply(w, 405, "Method not allowed")
			return
		}
		if s != nil {
			http.Redirect(w, r, "/", 303)
			return
		}
		g.login(w)
		return
	case prefix + "session":
		if r.Method == "GET" {
			if s == nil {
				reply(w, 401, "Sign in required")
			} else {
				reply(w, 200, "Authenticated")
			}
			return
		}
		if r.Method != "POST" {
			reply(w, 405, "Method not allowed")
			return
		}
		if strings.Split(r.Header.Get("Content-Type"), ";")[0] != "application/json" {
			reply(w, 415, "JSON required")
			return
		}
		select {
		case g.slots <- struct{}{}:
			defer func() { <-g.slots }()
		default:
			reply(w, 429, "Try again shortly")
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, 16384)
		var data struct {
			IDToken string `json:"id_token"`
		}
		d := json.NewDecoder(r.Body)
		d.DisallowUnknownFields()
		if d.Decode(&data) != nil || data.IDToken == "" || d.Decode(new(any)) != io.EOF {
			reply(w, 400, "Invalid request")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
		defer cancel()
		u, err := g.verifier.Verify(ctx, data.IDToken)
		if err != nil {
			status := 401
			if ae, ok := err.(*mcpauth.AuthError); ok && ae.Status == 403 {
				status = 403
			}
			reply(w, status, "Only approved Google accounts may sign in.")
			return
		}
		if time.Now().Unix()-u.AuthTime > 300 {
			reply(w, 401, "Please sign in to Google again.")
			return
		}
		if id != "" {
			g.revoke(id)
		}
		newID, ok := g.issue(u)
		if !ok {
			reply(w, 503, "Session capacity reached")
			return
		}
		sessionCookie(w, newID, int(lifetime.Seconds()))
		reply(w, 200, "Signed in")
		return
	case prefix + "logout":
		if r.Method != "POST" {
			reply(w, 405, "Method not allowed")
			return
		}
		if id != "" {
			g.revoke(id)
		}
		sessionCookie(w, "", -1)
		w.Header().Set("Clear-Site-Data", `"cache", "storage"`)
		reply(w, 200, "Signed out")
		return
	}
	if s == nil {
		if (r.Method == "GET" || r.Method == "HEAD") && r.URL.Path == "/" {
			http.Redirect(w, r, prefix+"login", 303)
		} else {
			reply(w, 401, "Sign in required")
		}
		return
	}
	if strings.HasPrefix(r.URL.Path, prefix) {
		reply(w, 404, "Not found")
		return
	}
	if strings.HasPrefix(r.URL.Path, "/api/push/") {
		reply(w, 403, "Web push is disabled on the public interface")
		return
	}
	if r.URL.Path == "/api/management" || r.URL.Path == "/api/management/ensure" {
		reply(w, 403, "Management Hub requires the private network")
		return
	}
	if r.URL.Path == "/sw.js" && r.Method == "GET" {
		w.Header().Set("Content-Type", "application/javascript")
		io.WriteString(w, workerJS)
		return
	}
	// Terminate HTTP streams and WebSocket tunnels when the session is revoked or expires.
	ctx, cancel := context.WithCancel(r.Context())
	stop := context.AfterFunc(s.ctx, cancel)
	defer stop()
	defer cancel()
	g.proxy.ServeHTTP(w, r.WithContext(ctx))
}

const workerJS = `self.addEventListener('install',e=>e.waitUntil(self.skipWaiting()));self.addEventListener('activate',e=>e.waitUntil(Promise.all([self.clients.claim(),caches.keys().then(ks=>Promise.all(ks.map(k=>caches.delete(k))))])));`
const clientJS = `(()=>{const init=()=>{const bar=document.querySelector('.topbar');if(bar){const b=document.createElement('button');b.className='icon-button';b.type='button';b.title='Sign out';b.setAttribute('aria-label','Sign out');b.innerHTML='<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 17l5-5-5-5m5 5H3m9-8h7a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-7"/></svg>';b.onclick=async()=>{b.disabled=true;try{const r=await fetch('/__hub_auth/logout',{method:'POST'});if(!r.ok)throw Error();location.replace('/__hub_auth/login')}catch{b.disabled=false;alert('Could not sign out. Try again.')}};bar.append(b)};for(const id of ['open-management','notification-toggle']){const el=document.getElementById(id);if(el){el.style.display='none'}};const check=async()=>{try{const r=await fetch('/__hub_auth/session',{cache:'no-store'});if(r.status===401)location.replace('/__hub_auth/login')}catch{}};setInterval(check,60000);addEventListener('pageshow',check);document.addEventListener('visibilitychange',()=>{if(!document.hidden)check()})};if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init()})();`
const loginHTML = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Agent Hub — Sign in</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#101216;color:#e9edf4;font:15px/1.5 system-ui,sans-serif}main{width:min(400px,calc(100% - 32px));padding:32px;border:1px solid #303640;border-radius:16px;background:#191d23}small{color:#9da7b5;letter-spacing:.12em;text-transform:uppercase}h1{font-size:28px;margin:12px 0 8px}p{color:#aeb7c4}button{width:100%;display:flex;align-items:center;justify-content:center;gap:12px;padding:13px;border:0;border-radius:8px;background:#fff;color:#202124;font:600 15px system-ui;cursor:pointer}button:disabled{opacity:.6}#message{color:#f8a6a6;min-height:1.5em;font-size:14px}footer{font-size:12px;color:#9da7b5}</style></head><body><main><small>Private workspace</small><h1>Agent Hub</h1><p>Sign in with an approved Google account to access your agents and projects.</p><button id="google"><svg width="20" height="20" viewBox="0 0 48 48" aria-hidden="true"><path fill="#4285F4" d="M43.6 24.5c0-1.4-.1-2.8-.4-4.1H24v7.8h11a9.4 9.4 0 0 1-4.1 6.2v5.1h6.6c3.9-3.6 6.1-8.8 6.1-15z"/><path fill="#34A853" d="M24 44c5.5 0 10.1-1.8 13.5-4.9l-6.6-5.1c-1.8 1.2-4.1 2-6.9 2-5.3 0-9.8-3.6-11.4-8.5H5.8v5.3A20 20 0 0 0 24 44z"/><path fill="#FBBC05" d="M12.6 27.5a12 12 0 0 1 0-7v-5.3H5.8a20 20 0 0 0 0 17.6z"/><path fill="#EA4335" d="M24 12c3 0 5.7 1 7.8 3l5.8-5.8A19.2 19.2 0 0 0 24 4 20 20 0 0 0 5.8 15.2l6.8 5.3C14.2 15.6 18.7 12 24 12z"/></svg>Continue with Google</button><p id="message" role="alert"></p><footer>Authorized accounts only · Secure connection</footer></main><script src="/oauth/static/firebase-app-compat.js"></script><script src="/oauth/static/firebase-auth-compat.js"></script><script nonce="__NONCE__">
firebase.initializeApp(__CONFIG__);const auth=firebase.auth();const button=document.getElementById('google');const msg=document.getElementById('message');button.onclick=async()=>{button.disabled=true;msg.textContent='';try{await auth.setPersistence(firebase.auth.Auth.Persistence.NONE);const provider=new firebase.auth.GoogleAuthProvider();provider.setCustomParameters({prompt:'select_account'});const result=await auth.signInWithPopup(provider);const token=await result.user.getIdToken(true);const response=await fetch('/__hub_auth/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id_token:token})});await auth.signOut();if(!response.ok){const data=await response.json();throw Error(data.message||'Sign-in failed.')}location.replace('/'+location.hash)}catch(e){await auth.signOut().catch(()=>{});msg.textContent=e.code==='auth/popup-blocked'?'Allow popups for this site and try again.':e.message||'Sign-in failed.';button.disabled=false}};
</script></body></html>`

func (g *gateway) login(w http.ResponseWriter) {
	nonce := randomID()
	cfg, _ := json.Marshal(g.firebase)
	csp := fmt.Sprintf("default-src 'self'; script-src 'self' 'nonce-%s' https://apis.google.com https://www.gstatic.com; style-src 'self' 'unsafe-inline'; connect-src 'self' https://identitytoolkit.googleapis.com https://securetoken.googleapis.com https://www.googleapis.com https://%s; frame-src https://%s https://accounts.google.com; img-src 'self' data: https://*.googleusercontent.com; base-uri 'none'; form-action 'self'; frame-ancestors 'none'", nonce, g.firebase.AuthDomain, g.firebase.AuthDomain)
	w.Header().Set("Content-Security-Policy", csp)
	w.Header().Set("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	io.WriteString(w, strings.ReplaceAll(strings.ReplaceAll(loginHTML, "__NONCE__", nonce), "__CONFIG__", string(cfg)))
}
func newGateway(fb mcpauth.FirebaseConfig, v verifier, target *url.URL) *gateway {
	proxy := &httputil.ReverseProxy{Rewrite: func(p *httputil.ProxyRequest) {
		p.SetURL(target)
		p.Out.Host = target.Host
		for _, h := range []string{"Cookie", "Authorization", "CF-Access-Jwt-Assertion", "Cf-Access-Authenticated-User-Email", "X-Forwarded-Host", "X-Forwarded-For", "X-Forwarded-Proto", "Forwarded", "Accept-Encoding", "If-None-Match", "If-Modified-Since"} {
			p.Out.Header.Del(h)
		}
		if p.In.Header.Get("Origin") != "" {
			p.Out.Header.Set("Origin", target.Scheme+"://"+target.Host)
		}
	}, FlushInterval: -1, ModifyResponse: func(r *http.Response) error {
		noCache(r.Header)
		r.Header.Del("ETag")
		r.Header.Del("Set-Cookie")
		if r.Request.URL.Path == "/" && r.StatusCode == 200 && strings.HasPrefix(r.Header.Get("Content-Type"), "text/html") {
			data, err := io.ReadAll(io.LimitReader(r.Body, 2<<20))
			r.Body.Close()
			if err != nil {
				return err
			}
			html := strings.Replace(string(data), "</body>", "<script>"+clientJS+"</script></body>", 1)
			r.Body = io.NopCloser(strings.NewReader(html))
			r.ContentLength = int64(len(html))
			r.Header.Set("Content-Length", fmt.Sprint(len(html)))
			r.Header.Del("Content-Encoding")
		}
		return nil
	}, ErrorHandler: func(w http.ResponseWriter, r *http.Request, e error) { reply(w, 502, "Agent Hub unavailable") }}
	return &gateway{verifier: v, firebase: fb, proxy: proxy, sessions: map[string]*session{}, slots: make(chan struct{}, 8)}
}
func main() {
	configuredHost := strings.TrimSpace(os.Getenv("AGENT_HUB_WEB_HOST"))
	if configuredHost == "" || configuredHost == "hub.example.invalid" || strings.ContainsAny(configuredHost, "/:@?# \t\r\n") {
		log.Fatal("set AGENT_HUB_WEB_HOST to your HTTPS gateway hostname")
	}
	host, origin = configuredHost, "https://"+configuredHost
	cfg, err := mcpauth.LoadConfig(os.Getenv("HOME") + "/.config/agent-hub/mcp.json")
	if err != nil {
		log.Fatal("invalid identity configuration")
	}
	if cfg.Firebase.ProjectID == "" || cfg.Firebase.AuthDomain == "" || cfg.Firebase.APIKey == "" {
		log.Fatal("missing Firebase configuration")
	}
	// Web permissions are independent of MCP permissions.
	data, err := os.ReadFile(os.Getenv("HOME") + "/.config/agent-hub/web-allowed-emails.json")
	var allowed []string
	if err != nil || json.Unmarshal(data, &allowed) != nil || len(allowed) == 0 {
		log.Fatal("missing or invalid web email allowlist")
	}
	for _, email := range allowed {
		if email != strings.ToLower(strings.TrimSpace(email)) || strings.Count(email, "@") != 1 || strings.ContainsAny(email, " *\t\r\n") || strings.HasPrefix(email, "@") || strings.HasSuffix(email, "@") {
			log.Fatal("invalid exact email in web allowlist")
		}
	}
	target, _ := url.Parse("http://127.0.0.1:8787")
	g := newGateway(cfg.Firebase, mcpauth.NewIdentityVerifier(cfg.Firebase, allowed, nil), target)
	server := &http.Server{Addr: "127.0.0.1:8792", Handler: g, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 90 * time.Second, MaxHeaderBytes: 32 << 10}
	log.Fatal(server.ListenAndServe())
}
