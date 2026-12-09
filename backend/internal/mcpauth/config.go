package mcpauth

import (
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

const (
	ScopeRead  = "hub:read"
	ScopeWrite = "hub:write"

	ChatGPTPrefix   = "https://chatgpt.com/connector_platform_oauth_redirect"
	ClaudeRedirect  = "https://claude.ai/api/mcp/auth_callback"
	DefaultHubURL   = "http://127.0.0.1:8787"
	DefaultDBPath   = "~/.local/share/agent-hub/mcp.sqlite3"
	DefaultHost     = "127.0.0.1"
	DefaultPort     = 8790
	BodyLimit       = 16 * 1024
	DefaultCmdTO    = 120
	DefaultMaxCmdTO = 900
	DefaultMaxRead  = 100_000
	DefaultMaxWrite = 2_000_000
	DefaultMaxOut   = 60_000
	DefaultMaxCmds  = 4
)

var SupportedScopes = []string{ScopeRead, ScopeWrite}

type FirebaseConfig struct {
	ProjectID  string `json:"projectId"`
	APIKey     string `json:"apiKey"`
	AuthDomain string `json:"authDomain"`
}

type Config struct {
	Issuer                 string         `json:"issuer"`
	Resource               string         `json:"resource"`
	HubURL                 string         `json:"hub_url"`
	AllowedEmails          []string       `json:"allowed_emails"`
	Firebase               FirebaseConfig `json:"firebase"`
	AllowedRedirects       []string       `json:"allowed_redirects"`
	AllowLoopbackRedirects bool           `json:"allow_loopback_redirects"`
	CIMDAllowedHosts       []string       `json:"cimd_allowed_hosts"`
	DBPath                 string         `json:"db_path"`
	ListenHost             string         `json:"listen_host"`
	ListenPort             int            `json:"listen_port"`
	FileAccess             bool           `json:"file_access"`
	ShellAccess            bool           `json:"shell_access"`
	CommandTimeout         int            `json:"command_timeout"`
	MaxCommandTimeout      int            `json:"max_command_timeout"`
	MaxReadBytes           int            `json:"max_read_bytes"`
	MaxWriteBytes          int            `json:"max_write_bytes"`
	MaxOutputBytes         int            `json:"max_output_bytes"`
	MaxCommands            int            `json:"max_commands"`
	EventsPath             string         `json:"events_path"`
	EventsEnabled          bool           `json:"events_enabled"`
	CodeMode               bool           `json:"code_mode"`
	CodeModeConfig         map[string]any `json:"code_mode_config"`
	Workflow               map[string]any `json:"workflow"`
	Workspaces             map[string]any `json:"workspaces"`
	RepoConfig             map[string]any `json:"repo_config"`
}

func ExpandUserPath(p string) string {
	trimmed := strings.TrimSpace(p)
	if trimmed == "" {
		return ""
	}
	if trimmed == "~" || strings.HasPrefix(trimmed, "~/") || strings.HasPrefix(trimmed, "~\\") {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return trimmed
		}
		if trimmed == "~" {
			return home
		}
		return filepath.Join(home, trimmed[2:])
	}
	return trimmed
}

type rawConfig struct {
	Issuer                 string          `json:"issuer"`
	Resource               string          `json:"resource"`
	HubURL                 string          `json:"hub_url"`
	AllowedEmails          []string        `json:"allowed_emails"`
	Firebase               *FirebaseConfig `json:"firebase"`
	AllowedRedirects       []string        `json:"allowed_redirects"`
	AllowLoopbackRedirects *bool           `json:"allow_loopback_redirects"`
	CIMDAllowedHosts       []string        `json:"cimd_allowed_hosts"`
	DBPath                 string          `json:"db_path"`
	ListenHost             string          `json:"listen_host"`
	ListenPort             int             `json:"listen_port"`
	FileAccess             *bool           `json:"file_access"`
	ShellAccess            *bool           `json:"shell_access"`
	CommandTimeout         int             `json:"command_timeout"`
	MaxCommandTimeout      int             `json:"max_command_timeout"`
	MaxReadBytes           int             `json:"max_read_bytes"`
	MaxWriteBytes          int             `json:"max_write_bytes"`
	MaxOutputBytes         int             `json:"max_output_bytes"`
	MaxCommands            int             `json:"max_commands"`
	EventsPath             string          `json:"events_path"`
	EventsEnabled          *bool           `json:"events_enabled"`
	CodeMode               *bool           `json:"code_mode"`
	CodeModeConfig         map[string]any  `json:"code_mode_config"`
	Workflow               map[string]any  `json:"workflow"`
	Workspaces             map[string]any  `json:"workspaces"`
}

func LoadConfig(path string) (*Config, error) {
	data, err := os.ReadFile(ExpandUserPath(path))
	if err != nil {
		return nil, err
	}
	return ParseConfig(data)
}

func ParseConfig(data []byte) (*Config, error) {
	var rawMap map[string]any
	if err := json.Unmarshal(data, &rawMap); err != nil {
		return nil, fmt.Errorf("parse MCP config: %w", err)
	}
	if rawMap == nil {
		return nil, fmt.Errorf("MCP config must be a JSON object")
	}
	var raw rawConfig
	if err := json.Unmarshal(data, &raw); err != nil {
		return nil, fmt.Errorf("parse MCP config: %w", err)
	}

	issuer := strings.TrimRight(strings.TrimSpace(raw.Issuer), "/")
	if !strings.HasPrefix(issuer, "https://") {
		return nil, fmt.Errorf("issuer must be an https origin")
	}
	parsedIssuer, err := url.Parse(issuer)
	if err != nil || parsedIssuer.Host == "" || (parsedIssuer.Path != "" && parsedIssuer.Path != "/") {
		return nil, fmt.Errorf("issuer must be an https origin")
	}

	resource := strings.TrimSpace(raw.Resource)
	if resource == "" {
		resource = issuer + "/mcp"
	}
	if resource != issuer+"/mcp" {
		return nil, fmt.Errorf("resource must be issuer + /mcp")
	}

	emailSet := make(map[string]struct{})
	for _, item := range raw.AllowedEmails {
		e := strings.ToLower(strings.TrimSpace(item))
		if e != "" {
			emailSet[e] = struct{}{}
		}
	}
	if len(emailSet) == 0 {
		return nil, fmt.Errorf("allowed_emails must be a non-empty list")
	}
	allowedEmails := make([]string, 0, len(emailSet))
	for e := range emailSet {
		allowedEmails = append(allowedEmails, e)
	}
	sort.Strings(allowedEmails)

	if raw.Firebase == nil || strings.TrimSpace(raw.Firebase.ProjectID) == "" || strings.TrimSpace(raw.Firebase.APIKey) == "" {
		return nil, fmt.Errorf("firebase.projectId and firebase.apiKey are required")
	}
	fb := FirebaseConfig{
		ProjectID:  strings.TrimSpace(raw.Firebase.ProjectID),
		APIKey:     strings.TrimSpace(raw.Firebase.APIKey),
		AuthDomain: strings.TrimSpace(raw.Firebase.AuthDomain),
	}
	if fb.AuthDomain == "" {
		fb.AuthDomain = fb.ProjectID + ".firebaseapp.com"
	}

	redirects := raw.AllowedRedirects
	if len(redirects) == 0 {
		redirects = []string{ChatGPTPrefix, ClaudeRedirect}
	}
	for _, r := range redirects {
		if !strings.HasPrefix(r, "https://") {
			return nil, fmt.Errorf("allowed redirects must be https")
		}
	}

	cimdHosts := make([]string, 0, len(raw.CIMDAllowedHosts))
	for _, h := range raw.CIMDAllowedHosts {
		if trimmed := strings.ToLower(strings.TrimSpace(h)); trimmed != "" {
			cimdHosts = append(cimdHosts, trimmed)
		}
	}

	hubURL := strings.TrimRight(strings.TrimSpace(raw.HubURL), "/")
	if hubURL == "" {
		hubURL = DefaultHubURL
	}
	dbPath := ExpandUserPath(raw.DBPath)
	if dbPath == "" {
		dbPath = ExpandUserPath(DefaultDBPath)
	}
	listenHost := strings.TrimSpace(raw.ListenHost)
	if listenHost == "" {
		listenHost = DefaultHost
	}
	listenPort := raw.ListenPort
	if listenPort == 0 {
		listenPort = DefaultPort
	}

	boolOr := func(ptr *bool, fallback bool) bool {
		if ptr == nil {
			return fallback
		}
		return *ptr
	}
	intOr := func(val, fallback int) int {
		if val <= 0 {
			return fallback
		}
		return val
	}

	return &Config{
		Issuer:                 issuer,
		Resource:               resource,
		HubURL:                 hubURL,
		AllowedEmails:          allowedEmails,
		Firebase:               fb,
		AllowedRedirects:       append([]string(nil), redirects...),
		AllowLoopbackRedirects: boolOr(raw.AllowLoopbackRedirects, true),
		CIMDAllowedHosts:       cimdHosts,
		DBPath:                 dbPath,
		ListenHost:             listenHost,
		ListenPort:             listenPort,
		FileAccess:             boolOr(raw.FileAccess, true),
		ShellAccess:            boolOr(raw.ShellAccess, true),
		CommandTimeout:         intOr(raw.CommandTimeout, DefaultCmdTO),
		MaxCommandTimeout:      intOr(raw.MaxCommandTimeout, DefaultMaxCmdTO),
		MaxReadBytes:           intOr(raw.MaxReadBytes, DefaultMaxRead),
		MaxWriteBytes:          intOr(raw.MaxWriteBytes, DefaultMaxWrite),
		MaxOutputBytes:         intOr(raw.MaxOutputBytes, DefaultMaxOut),
		MaxCommands:            intOr(raw.MaxCommands, DefaultMaxCmds),
		EventsPath:             ExpandUserPath(raw.EventsPath),
		EventsEnabled:          boolOr(raw.EventsEnabled, true),
		CodeMode:               boolOr(raw.CodeMode, true),
		CodeModeConfig:         raw.CodeModeConfig,
		Workflow:               raw.Workflow,
		Workspaces:             raw.Workspaces,
		RepoConfig:             rawMap,
	}, nil
}

func (c *Config) IssuerHost() string {
	u, err := url.Parse(c.Issuer)
	if err != nil {
		return "hub.example.invalid"
	}
	if host := u.Hostname(); host != "" {
		return strings.ToLower(host)
	}
	return "hub.example.invalid"
}
