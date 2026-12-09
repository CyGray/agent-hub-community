// Package store opens Agent Hub SQLite WAL databases strictly read-only for Go tools.
package store

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"
)

const (
	projectsCacheTTL  = 5 * time.Second
	ExternalProjectID = "external"
)

type Config struct {
	TasksDBPath      string
	MetricsDBPath    string
	WorkspacesDBPath string
}

type Project struct {
	ID            string  `json:"id"`
	Name          string  `json:"name"`
	Path          string  `json:"path"`
	DefaultBranch *string `json:"default_branch"`
	CreatedAt     string  `json:"created_at"`
}

func expandHome(p string) string {
	p = strings.TrimSpace(p)
	if p == "" {
		return ""
	}
	if p == "~" || strings.HasPrefix(p, "~/") {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return p
		}
		if p == "~" {
			return home
		}
		return filepath.Join(home, p[2:])
	}
	return p
}

func DefaultTasksDBPath() string {
	for _, k := range []string{"AGENT_HUB_TASKS_DB", "AGENT_HARNESS_DB"} {
		if v := strings.TrimSpace(os.Getenv(k)); v != "" {
			return expandHome(v)
		}
	}
	home, _ := os.UserHomeDir()
	cand := filepath.Join(home, "services", "agent-harness", "state", "tasks.sqlite3")
	if _, err := os.Stat(cand); err == nil {
		return cand
	}
	return filepath.Join(home, ".local", "share", "agent-harness", "tasks.sqlite3")
}

func DefaultMetricsDBPath() string {
	if v := strings.TrimSpace(os.Getenv("AGENT_HUB_METRICS_DB")); v != "" {
		return expandHome(v)
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "state", "agent-hub", "metrics.sqlite3")
}

func DefaultWorkspacesDBPath() string {
	if v := strings.TrimSpace(os.Getenv("AGENT_HUB_WORKSPACES_DB")); v != "" {
		return expandHome(v)
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "state", "agent-hub", "coding-workspaces.sqlite3")
}

func ReadOnlyDSN(path string) (string, error) {
	abs, err := filepath.Abs(expandHome(path))
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("file:%s?mode=ro&_pragma=busy_timeout(5000)&_pragma=query_only(ON)&_pragma=cache_size(-16000)&_pragma=temp_store(MEMORY)", abs), nil
}

func openReadOnlyDB(path string) (*sql.DB, error) {
	abs, err := filepath.Abs(expandHome(path))
	if err != nil {
		return nil, err
	}
	if _, err := os.Stat(abs); err != nil {
		return nil, err
	}
	dsn, err := ReadOnlyDSN(abs)
	if err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(4)
	if err := db.Ping(); err != nil {
		db.Close()
		return nil, err
	}
	return db, nil
}

type Store struct {
	cfg Config

	mu           sync.Mutex
	tasksDB      *sql.DB
	metricsDB    *sql.DB
	workspacesDB *sql.DB

	projMu    sync.RWMutex
	projAt    time.Time
	projCache []Project
}

func Open(cfg Config) *Store {
	if cfg.TasksDBPath == "" {
		cfg.TasksDBPath = DefaultTasksDBPath()
	}
	if cfg.MetricsDBPath == "" {
		cfg.MetricsDBPath = DefaultMetricsDBPath()
	}
	if cfg.WorkspacesDBPath == "" {
		cfg.WorkspacesDBPath = DefaultWorkspacesDBPath()
	}
	return &Store{cfg: cfg}
}

func (s *Store) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	var firstErr error
	for _, db := range []*sql.DB{s.tasksDB, s.metricsDB, s.workspacesDB} {
		if db != nil {
			if err := db.Close(); err != nil && firstErr == nil {
				firstErr = err
			}
		}
	}
	s.tasksDB, s.metricsDB, s.workspacesDB = nil, nil, nil
	return firstErr
}

func (s *Store) TasksDB() (*sql.DB, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.tasksDB != nil {
		return s.tasksDB, nil
	}
	db, err := openReadOnlyDB(s.cfg.TasksDBPath)
	if err != nil {
		return nil, err
	}
	s.tasksDB = db
	return db, nil
}

func (s *Store) MetricsDB() (*sql.DB, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.metricsDB != nil {
		return s.metricsDB, nil
	}
	db, err := openReadOnlyDB(s.cfg.MetricsDBPath)
	if err != nil {
		return nil, err
	}
	s.metricsDB = db
	return db, nil
}

func (s *Store) WorkspacesDB() (*sql.DB, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.workspacesDB != nil {
		return s.workspacesDB, nil
	}
	db, err := openReadOnlyDB(s.cfg.WorkspacesDBPath)
	if err != nil {
		return nil, err
	}
	s.workspacesDB = db
	return db, nil
}

func (s *Store) InvalidateProjects() {
	s.projMu.Lock()
	s.projAt = time.Time{}
	s.projCache = nil
	s.projMu.Unlock()
}

func (s *Store) tableExists(ctx context.Context, db *sql.DB, name string) bool {
	var one int
	err := db.QueryRowContext(ctx, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", name).Scan(&one)
	return err == nil
}

// ListProjects returns visible registered projects (filtering harness-test, terminal-*,
// worktree aliases, and missing directories), cached briefly with 5s TTL.
func (s *Store) ListProjects(ctx context.Context, refresh bool) ([]Project, error) {
	if !refresh {
		s.projMu.RLock()
		if s.projCache != nil && time.Since(s.projAt) < projectsCacheTTL {
			out := append([]Project(nil), s.projCache...)
			s.projMu.RUnlock()
			return out, nil
		}
		s.projMu.RUnlock()
	}

	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	rows, err := db.QueryContext(ctx, "SELECT id, name, path, default_branch, created_at FROM projects ORDER BY name ASC, id ASC")
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var all []Project
	for rows.Next() {
		var p Project
		var branch sql.NullString
		if err := rows.Scan(&p.ID, &p.Name, &p.Path, &branch, &p.CreatedAt); err != nil {
			return nil, err
		}
		if branch.Valid {
			val := branch.String
			p.DefaultBranch = &val
		}
		all = append(all, p)
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}

	// Query known worktree paths to help detect worktree project aliases identically to conversations.py.
	worktreePaths := make(map[string]struct{})
	if wtRows, wtErr := db.QueryContext(ctx, "SELECT DISTINCT worktree FROM tasks WHERE worktree IS NOT NULL AND worktree != ''"); wtErr == nil {
		for wtRows.Next() {
			var wt string
			if wtRows.Scan(&wt) == nil && wt != "" {
				worktreePaths[filepath.Clean(wt)] = struct{}{}
			}
		}
		wtRows.Close()
	}

	aliases := computeWorktreeAliases(all, worktreePaths)
	visible := make([]Project, 0, len(all))
	for _, p := range all {
		if p.ID == "harness-test" || strings.HasPrefix(p.ID, "terminal-") {
			continue
		}
		if aliases[p.ID] != "" {
			continue
		}
		if p.Path != "" {
			if _, statErr := os.Stat(p.Path); statErr != nil {
				continue
			}
		}
		visible = append(visible, p)
	}
	sort.Slice(visible, func(i, j int) bool {
		if visible[i].Name != visible[j].Name {
			return visible[i].Name < visible[j].Name
		}
		return visible[i].ID < visible[j].ID
	})

	s.projMu.Lock()
	s.projCache = append([]Project(nil), visible...)
	s.projAt = time.Now()
	s.projMu.Unlock()
	return visible, nil
}

func (s *Store) GetProject(ctx context.Context, projectID string) (*Project, error) {
	projects, err := s.ListProjects(ctx, false)
	if err != nil {
		return nil, err
	}
	for i := range projects {
		if projects[i].ID == projectID {
			cp := projects[i]
			return &cp, nil
		}
	}
	// Fallback direct check in case directory was missing or newly added
	db, err := s.TasksDB()
	if err != nil {
		return nil, err
	}
	var p Project
	var branch sql.NullString
	err = db.QueryRowContext(ctx, "SELECT id, name, path, default_branch, created_at FROM projects WHERE id=?", projectID).
		Scan(&p.ID, &p.Name, &p.Path, &branch, &p.CreatedAt)
	if err != nil {
		return nil, err
	}
	if branch.Valid {
		val := branch.String
		p.DefaultBranch = &val
	}
	return &p, nil
}

func computeWorktreeAliases(all []Project, worktreePaths map[string]struct{}) map[string]string {
	roots := make(map[string]string)
	for _, p := range all {
		if p.ID == "harness-test" || strings.HasPrefix(p.ID, "terminal-") || p.Path == "" {
			continue
		}
		clean := filepath.Clean(p.Path)
		if _, isWT := worktreePaths[clean]; isWT {
			continue
		}
		roots[clean] = p.ID
	}
	aliases := make(map[string]string)
	for _, p := range all {
		if p.Path == "" {
			continue
		}
		clean := filepath.Clean(p.Path)
		if _, isRoot := roots[clean]; isRoot {
			continue
		}
		for rootPath, parentID := range roots {
			rel, err := filepath.Rel(rootPath, clean)
			if err != nil || strings.HasPrefix(rel, "..") || rel == "." {
				continue
			}
			parts := strings.Split(filepath.ToSlash(rel), "/")
			if len(parts) > 0 && (parts[0] == ".worktrees" || parts[0] == "worktrees") {
				aliases[p.ID] = parentID
				break
			}
		}
		if aliases[p.ID] == "" {
			if _, isWT := worktreePaths[clean]; isWT {
				for rootPath, parentID := range roots {
					if strings.HasPrefix(clean, rootPath+string(filepath.Separator)) {
						aliases[p.ID] = parentID
						break
					}
				}
			}
		}
	}
	return aliases
}
