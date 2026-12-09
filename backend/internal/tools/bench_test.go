package tools

import (
	"context"
	"database/sql"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

func setupToolsBenchmark(b *testing.B) (*Executor, Identity) {
	b.Helper()
	tmp := b.TempDir()
	projDir := filepath.Join(tmp, "repo")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		b.Fatal(err)
	}
	runGit := func(args ...string) {
		cmd := exec.Command("git", append([]string{"-C", projDir}, args...)...)
		cmd.Env = append(os.Environ(), "GIT_AUTHOR_NAME=Bench", "GIT_AUTHOR_EMAIL=fixture-c3c9f7a2af@example.test", "GIT_COMMITTER_NAME=Bench", "GIT_COMMITTER_EMAIL=fixture-c3c9f7a2af@example.test")
		if out, err := cmd.CombinedOutput(); err != nil {
			b.Fatalf("git %v: %v\n%s", args, err, out)
		}
	}
	runGit("init")
	_ = os.WriteFile(filepath.Join(projDir, "main.go"), []byte("package main\nfunc main() {}\n"), 0o644)
	runGit("add", "main.go")
	runGit("commit", "-m", "init")

	tasksDB := filepath.Join(tmp, "tasks.sqlite3")
	metricsDB := filepath.Join(tmp, "metrics.sqlite3")
	tdb, err := sql.Open("sqlite", tasksDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		b.Fatal(err)
	}
	_, err = tdb.Exec(`
		CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE, default_branch TEXT, created_at TEXT NOT NULL);
		CREATE TABLE tasks (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, agent TEXT NOT NULL, native_session_id TEXT, prompt TEXT NOT NULL, created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT NOT NULL, pid INTEGER, exit_code INTEGER, branch TEXT, worktree TEXT, log_path TEXT NOT NULL, commit_sha TEXT, pr_url TEXT, read_only INTEGER NOT NULL DEFAULT 1, model TEXT, permission_mode TEXT NOT NULL, error TEXT, archived_at TEXT, reasoning_effort TEXT, service_tier TEXT);
		CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, created_at TEXT NOT NULL, stream TEXT NOT NULL, text TEXT NOT NULL);
		CREATE TABLE conversation_meta (task_id TEXT PRIMARY KEY, title TEXT, archived_at TEXT, scx_name TEXT, native_path TEXT, native_offset INTEGER NOT NULL DEFAULT 0, import_error TEXT, native_activity TEXT, project_id TEXT, session_project_path TEXT, last_activity_at TEXT, checkpoint_text TEXT, checkpoint_at TEXT, checkpoint_source_id INTEGER, checkpoint_source TEXT, attention_reason TEXT, last_summary TEXT, pending_prompt TEXT, session_name TEXT, agent_done_at TEXT, agent_done_summary TEXT, reviewed_completion_stamp TEXT, resolved_error TEXT, parent_task_id TEXT, spawn_role TEXT, spawn_kind TEXT, spawn_depth INTEGER NOT NULL DEFAULT 0, dismissed_prompt TEXT);
	`)
	if err != nil {
		b.Fatal(err)
	}
	tx, err := tdb.Begin()
	if err != nil {
		b.Fatal(err)
	}
	for i := 0; i < 20; i++ {
		pPath := projDir
		if i > 0 {
			pPath = filepath.Join(tmp, fmt.Sprintf("repo-%d", i))
			_ = os.MkdirAll(pPath, 0o755)
		}
		if _, err := tx.Exec(`INSERT INTO projects VALUES (?,?,?,?,?)`,
			fmt.Sprintf("p%d", i), fmt.Sprintf("Project %d", i), filepath.ToSlash(pPath), "main", "2026-11-23T00:00:00Z"); err != nil {
			b.Fatal(err)
		}
	}
	for i := 0; i < 50; i++ {
		tid := fmt.Sprintf("t%d", i)
		_, _ = tx.Exec(`INSERT INTO tasks(id,project_id,project_path,agent,prompt,created_at,status,branch,worktree,log_path,read_only,model,permission_mode)
			VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			tid, "p0", filepath.ToSlash(projDir), "codex", "Bench task "+tid, "2026-11-23T01:00:00Z", "finished", "main", filepath.ToSlash(projDir), "/tmp/bench.log", 1, "gpt-6.1-sol", "read-only")
		for j := 0; j < 20; j++ {
			_, _ = tx.Exec(`INSERT INTO events(task_id,created_at,stream,text) VALUES (?,?,?,?)`,
				tid, "2026-11-23T01:00:01Z", "output", fmt.Sprintf("Event %d for %s", j, tid))
		}
	}
	if err := tx.Commit(); err != nil {
		b.Fatal(err)
	}
	tdb.Close()

	mdb, err := sql.Open("sqlite", metricsDB+"?_pragma=journal_mode(WAL)")
	if err != nil {
		b.Fatal(err)
	}
	_, _ = mdb.Exec(`
		CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
		CREATE TABLE task_metrics (task_id TEXT PRIMARY KEY, project_id TEXT, agent TEXT NOT NULL, model TEXT, title TEXT, status TEXT NOT NULL, exit_code INTEGER, read_only INTEGER NOT NULL DEFAULT 1, created_at TEXT, started_at TEXT, finished_at TEXT, last_activity_at TEXT, duration_ms INTEGER, turn_count INTEGER NOT NULL DEFAULT 0, assistant_turns INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, tool_categories_json TEXT NOT NULL DEFAULT '{}', thrash_turns INTEGER NOT NULL DEFAULT 0, question_count INTEGER NOT NULL DEFAULT 0, avg_turn_ms INTEGER, p50_turn_ms INTEGER, p95_turn_ms INTEGER, max_turn_ms INTEGER, avg_ttfa_ms INTEGER, p50_ttfa_ms INTEGER, p95_ttfa_ms INTEGER, avg_queue_wait_ms INTEGER, max_queue_wait_ms INTEGER, delivery_total INTEGER NOT NULL DEFAULT 0, delivery_failed INTEGER NOT NULL DEFAULT 0, delivery_uncertain INTEGER NOT NULL DEFAULT 0, has_error INTEGER NOT NULL DEFAULT 0, has_import_error INTEGER NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0, shipped INTEGER NOT NULL DEFAULT 0, error_text TEXT, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0, source_max_event_id INTEGER NOT NULL DEFAULT 0, source_signature TEXT NOT NULL DEFAULT '', synced_at TEXT NOT NULL);
		CREATE TABLE turn_metrics (task_id TEXT NOT NULL, turn_index INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT, project_id TEXT, started_at TEXT NOT NULL, first_activity_at TEXT, ended_at TEXT, ttfa_ms INTEGER, duration_ms INTEGER, tool_calls INTEGER NOT NULL DEFAULT 0, tool_errors INTEGER NOT NULL DEFAULT 0, thrash INTEGER NOT NULL DEFAULT 0, had_question INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0, categories_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (task_id, turn_index));
	`)
	for i := 0; i < 50; i++ {
		_, _ = mdb.Exec(`INSERT INTO task_metrics(task_id,project_id,agent,model,status,created_at,duration_ms,turn_count,shipped,synced_at) VALUES (?,?,?,?,?,?,?,?,?,?)`,
			fmt.Sprintf("t%d", i), "p0", "codex", "gpt-6.1-sol", "finished", "2026-11-23T01:00:00Z", 1500, 2, 1, "2026-11-23T01:01:00Z")
	}
	mdb.Close()

	s := store.Open(store.Config{TasksDBPath: tasksDB, MetricsDBPath: metricsDB})
	b.Cleanup(func() { _ = s.Close() })
	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	ex := NewExecutor(Config{
		RootDir:    rootDir,
		HomeDir:    tmp,
		FileAccess: true,
	}, s, &http.Client{}, metrics.New(), func() int64 { return 0 })
	return ex, Identity{UID: "bench", Email: "fixture-c3c9f7a2af@example.test", Scopes: []string{"hub:read"}}
}

func runToolBench(b *testing.B, name string, args map[string]any) {
	ex, ident := setupToolsBenchmark(b)
	ctx := context.Background()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		if _, err := ex.CallTool(ctx, name, args, ident); err != nil {
			b.Fatalf("%s failed: %v", name, err)
		}
	}
}

func BenchmarkListProjects(b *testing.B) {
	runToolBench(b, "list_projects", nil)
}

func BenchmarkListConversations(b *testing.B) {
	runToolBench(b, "list_conversations", map[string]any{"limit": 30})
}

func BenchmarkGetMessages(b *testing.B) {
	runToolBench(b, "get_messages", map[string]any{"conversation_id": "t0", "limit": 50})
}

func BenchmarkGetHubOverview(b *testing.B) {
	runToolBench(b, "get_hub_overview", nil)
}

func BenchmarkGetAgentPerformance(b *testing.B) {
	runToolBench(b, "get_agent_performance", map[string]any{"days": 7})
}

func BenchmarkReadFile(b *testing.B) {
	runToolBench(b, "read_file", map[string]any{"project_id": "p0", "path": "main.go"})
}
