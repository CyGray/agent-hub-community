package metrics

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"log"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	_ "modernc.org/sqlite"

	"agent-hub/internal/redact"
)

const (
	defaultSyncInterval = 45 * time.Second
	defaultBatchSize    = 40
	maxTurnDurationMS   = int64(6 * 60 * 60 * 1000)
	maxTTFAMS           = int64(30 * 60 * 1000)
	maxQueueWaitMS      = int64(60 * 60 * 1000)
	userEchoDedupMS     = 30_000.0
)

var errorTextRe = regexp.MustCompile(`(?i)\b(?:AGY_ERROR|traceback|fatal:|panic:|unhandled exception|rate[_ -]?limit|429|timed out)\b|Process exited with code (?:[1-9]\d*)|^\s*error:\s+`)

type RollupConfig struct {
	TasksDBPath   string
	MetricsDBPath string
	Interval      time.Duration
	BatchSize     int
}

type RollupResult struct {
	Synced           int   `json:"synced"`
	Removed          int   `json:"removed"`
	Skipped          bool  `json:"skipped"`
	ElapsedMS        int64 `json:"elapsed_ms"`
	SourceMaxEventID int64 `json:"source_max_event_id"`
}

type RollupStatus struct {
	Running          bool          `json:"running"`
	IntervalSecs     float64       `json:"interval_secs"`
	LastResult       *RollupResult `json:"last_result"`
	LastError        string        `json:"last_error"`
	LastSyncAt       string        `json:"last_sync_at"`
	SourceMaxEventID int64         `json:"source_max_event_id"`
}

type RollupWorker struct {
	cfg RollupConfig

	syncMu sync.Mutex
	mdb    *sql.DB

	bgMu       sync.Mutex
	running    bool
	cancelFn   context.CancelFunc
	doneCh     chan struct{}
	lastResult *RollupResult
	lastError  string
	lastSyncAt string
	maxEventID int64
}

func expandUserPath(p string) string {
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

func defaultMetricsPath() string {
	if v := strings.TrimSpace(os.Getenv("AGENT_HUB_METRICS_DB")); v != "" {
		return expandUserPath(v)
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local", "state", "agent-hub", "metrics.sqlite3")
}

func defaultTasksPath() string {
	for _, k := range []string{"AGENT_HUB_TASKS_DB", "AGENT_HARNESS_DB"} {
		if v := strings.TrimSpace(os.Getenv(k)); v != "" {
			return expandUserPath(v)
		}
	}
	home, _ := os.UserHomeDir()
	cand := filepath.Join(home, "services", "agent-harness", "state", "tasks.sqlite3")
	if _, err := os.Stat(cand); err == nil {
		return cand
	}
	return filepath.Join(home, ".local", "share", "agent-harness", "tasks.sqlite3")
}

func OpenRollup(cfg RollupConfig) (*RollupWorker, error) {
	if strings.TrimSpace(cfg.TasksDBPath) == "" {
		cfg.TasksDBPath = defaultTasksPath()
	}
	if strings.TrimSpace(cfg.MetricsDBPath) == "" {
		cfg.MetricsDBPath = defaultMetricsPath()
	}
	if cfg.Interval <= 0 {
		cfg.Interval = defaultSyncInterval
	}
	if cfg.BatchSize <= 0 {
		cfg.BatchSize = defaultBatchSize
	}

	absMetrics, err := filepath.Abs(expandUserPath(cfg.MetricsDBPath))
	if err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Dir(absMetrics), 0o700); err != nil {
		return nil, err
	}

	dsn := fmt.Sprintf(
		"file:%s?_pragma=journal_mode(WAL)&_pragma=busy_timeout(30000)&_pragma=synchronous(NORMAL)&_pragma=cache_size(-32000)&_pragma=temp_store(MEMORY)",
		absMetrics,
	)
	mdb, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, err
	}
	mdb.SetMaxOpenConns(1)
	if err := mdb.Ping(); err != nil {
		_ = mdb.Close()
		return nil, err
	}
	_ = os.Chmod(absMetrics, 0o600)

	if err := ensureMetricsSchema(context.Background(), mdb); err != nil {
		_ = mdb.Close()
		return nil, err
	}

	return &RollupWorker{
		cfg: cfg,
		mdb: mdb,
	}, nil
}

func ensureMetricsSchema(ctx context.Context, mdb *sql.DB) error {
	const ddl = `
		CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
		CREATE TABLE IF NOT EXISTS task_metrics (
			task_id TEXT PRIMARY KEY,
			project_id TEXT,
			agent TEXT NOT NULL,
			model TEXT,
			title TEXT,
			status TEXT NOT NULL,
			exit_code INTEGER,
			read_only INTEGER NOT NULL DEFAULT 1,
			created_at TEXT,
			started_at TEXT,
			finished_at TEXT,
			last_activity_at TEXT,
			duration_ms INTEGER,
			turn_count INTEGER NOT NULL DEFAULT 0,
			assistant_turns INTEGER NOT NULL DEFAULT 0,
			tool_calls INTEGER NOT NULL DEFAULT 0,
			tool_errors INTEGER NOT NULL DEFAULT 0,
			tool_categories_json TEXT NOT NULL DEFAULT '{}',
			thrash_turns INTEGER NOT NULL DEFAULT 0,
			question_count INTEGER NOT NULL DEFAULT 0,
			avg_turn_ms INTEGER,
			p50_turn_ms INTEGER,
			p95_turn_ms INTEGER,
			max_turn_ms INTEGER,
			avg_ttfa_ms INTEGER,
			p50_ttfa_ms INTEGER,
			p95_ttfa_ms INTEGER,
			avg_queue_wait_ms INTEGER,
			max_queue_wait_ms INTEGER,
			delivery_total INTEGER NOT NULL DEFAULT 0,
			delivery_failed INTEGER NOT NULL DEFAULT 0,
			delivery_uncertain INTEGER NOT NULL DEFAULT 0,
			has_error INTEGER NOT NULL DEFAULT 0,
			has_import_error INTEGER NOT NULL DEFAULT 0,
			blocked INTEGER NOT NULL DEFAULT 0,
			shipped INTEGER NOT NULL DEFAULT 0,
			error_text TEXT,
			input_tokens INTEGER NOT NULL DEFAULT 0,
			output_tokens INTEGER NOT NULL DEFAULT 0,
			cache_read_tokens INTEGER NOT NULL DEFAULT 0,
			source_max_event_id INTEGER NOT NULL DEFAULT 0,
			source_signature TEXT NOT NULL DEFAULT '',
			synced_at TEXT NOT NULL
		);
		CREATE INDEX IF NOT EXISTS idx_task_metrics_agent_created ON task_metrics(agent, created_at);
		CREATE INDEX IF NOT EXISTS idx_task_metrics_created ON task_metrics(created_at);
		CREATE INDEX IF NOT EXISTS idx_task_metrics_project ON task_metrics(project_id, created_at);
		CREATE TABLE IF NOT EXISTS turn_metrics (
			task_id TEXT NOT NULL,
			turn_index INTEGER NOT NULL,
			agent TEXT NOT NULL,
			model TEXT,
			project_id TEXT,
			started_at TEXT NOT NULL,
			first_activity_at TEXT,
			ended_at TEXT,
			ttfa_ms INTEGER,
			duration_ms INTEGER,
			tool_calls INTEGER NOT NULL DEFAULT 0,
			tool_errors INTEGER NOT NULL DEFAULT 0,
			thrash INTEGER NOT NULL DEFAULT 0,
			had_question INTEGER NOT NULL DEFAULT 0,
			completed INTEGER NOT NULL DEFAULT 0,
			categories_json TEXT NOT NULL DEFAULT '{}',
			PRIMARY KEY (task_id, turn_index)
		);
		CREATE INDEX IF NOT EXISTS idx_turn_metrics_agent_started ON turn_metrics(agent, started_at);
		CREATE INDEX IF NOT EXISTS idx_turn_metrics_started ON turn_metrics(started_at);
		CREATE TABLE IF NOT EXISTS token_usage (
			task_id TEXT PRIMARY KEY,
			agent TEXT NOT NULL,
			reported_model TEXT,
			input_tokens INTEGER NOT NULL DEFAULT 0,
			output_tokens INTEGER NOT NULL DEFAULT 0,
			cache_read_tokens INTEGER NOT NULL DEFAULT 0,
			updated_at TEXT NOT NULL
		);
		INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '1');`
	_, err := mdb.ExecContext(ctx, ddl)
	return err
}

func (r *RollupWorker) Close() error {
	r.Stop()
	r.syncMu.Lock()
	defer r.syncMu.Unlock()
	if r.mdb != nil {
		err := r.mdb.Close()
		r.mdb = nil
		return err
	}
	return nil
}

func (r *RollupWorker) Start(ctx context.Context) {
	r.bgMu.Lock()
	defer r.bgMu.Unlock()
	if r.running {
		return
	}
	sctx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	r.cancelFn = cancel
	r.doneCh = done
	r.running = true

	go func() {
		defer close(done)
		ticker := time.NewTicker(r.cfg.Interval)
		defer ticker.Stop()
		for {
			res, err := r.SyncOnce(sctx)
			r.bgMu.Lock()
			if err != nil {
				r.lastError = redact.Text(err.Error())
				log.Printf("metrics rollup error: %s", r.lastError)
			} else {
				cp := res
				r.lastResult = &cp
				r.lastError = ""
				r.maxEventID = res.SourceMaxEventID
				r.lastSyncAt = time.Now().UTC().Format("2006-01-02T15:04:05Z")
			}
			r.bgMu.Unlock()

			select {
			case <-sctx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
}

func (r *RollupWorker) Stop() {
	r.bgMu.Lock()
	cancel := r.cancelFn
	done := r.doneCh
	r.running = false
	r.bgMu.Unlock()
	if cancel != nil {
		cancel()
	}
	if done != nil {
		<-done
	}
}

func (r *RollupWorker) Status() RollupStatus {
	r.bgMu.Lock()
	defer r.bgMu.Unlock()
	var cp *RollupResult
	if r.lastResult != nil {
		c := *r.lastResult
		cp = &c
	}
	return RollupStatus{
		Running:          r.running,
		IntervalSecs:     r.cfg.Interval.Seconds(),
		LastResult:       cp,
		LastError:        r.lastError,
		LastSyncAt:       r.lastSyncAt,
		SourceMaxEventID: r.maxEventID,
	}
}

type rollupTask struct {
	id, projectID, agent, model, prompt string
	createdAt, startedAt, finishedAt    string
	status, baseCommitSHA, commitSHA    string
	prURL, errText, title               string
	lastActivityAt, importErr, natAct   string
	pendingPrompt                       string
	exitCode                            *int64
	readOnly                            bool
}

type tokenRow struct {
	reportedModel                string
	input, output, cacheRead     int64
	updatedAt                    string
}

type projEvent struct {
	id                        int64
	taskID, createdAt, stream string
	nRole, nCat, nCls, nTool  string
	nFTool, nStatus           string
	nErr                      bool
	shortText                 string
}

type deliveryRow struct {
	taskID, status, createdAt, deliveredAt string
}

func (r *RollupWorker) SyncOnce(ctx context.Context) (RollupResult, error) {
	r.syncMu.Lock()
	defer r.syncMu.Unlock()

	t0 := time.Now()
	if r.mdb == nil {
		return RollupResult{Skipped: true}, nil
	}

	absTasks, err := filepath.Abs(expandUserPath(r.cfg.TasksDBPath))
	if err != nil {
		return RollupResult{}, err
	}
	if _, serr := os.Stat(absTasks); os.IsNotExist(serr) {
		return RollupResult{Skipped: true}, nil
	}
	roDSN := fmt.Sprintf("file:%s?mode=ro&_pragma=busy_timeout(5000)&_pragma=query_only(ON)&_pragma=cache_size(-16000)&_pragma=temp_store(MEMORY)", absTasks)
	hdb, err := sql.Open("sqlite", roDSN)
	if err != nil {
		return RollupResult{}, err
	}
	defer hdb.Close()
	hdb.SetMaxOpenConns(1)

	existingSigs := make(map[string]string)
	sRows, err := r.mdb.QueryContext(ctx, "SELECT task_id, source_signature FROM task_metrics")
	if err != nil {
		return RollupResult{}, err
	}
	for sRows.Next() {
		var tid, sig string
		if sRows.Scan(&tid, &sig) == nil {
			existingSigs[tid] = sig
		}
	}
	sRows.Close()

	tokenMap := make(map[string]tokenRow)
	tRows, err := r.mdb.QueryContext(ctx, "SELECT task_id, COALESCE(reported_model,''), input_tokens, output_tokens, cache_read_tokens, updated_at FROM token_usage")
	if err == nil {
		for tRows.Next() {
			var tid string
			var tr tokenRow
			if tRows.Scan(&tid, &tr.reportedModel, &tr.input, &tr.output, &tr.cacheRead, &tr.updatedAt) == nil {
				tokenMap[tid] = tr
			}
		}
		tRows.Close()
	}

	hasTable := func(name string) bool {
		var x int
		return hdb.QueryRowContext(ctx, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", name).Scan(&x) == nil
	}
	hasTasks := hasTable("tasks")
	if !hasTasks {
		return RollupResult{Skipped: true}, nil
	}
	hasMeta := hasTable("conversation_meta")
	hasReqs := hasTable("conversation_requests")
	hasQueue := hasTable("conversation_queue")
	hasEvents := hasTable("events")

	taskQuery := `
		SELECT id, COALESCE(project_id,''), agent, COALESCE(model,''), prompt,
		       created_at, COALESCE(started_at,''), COALESCE(finished_at,''), status,
		       exit_code, read_only, COALESCE(base_commit_sha,''), COALESCE(commit_sha,''),
		       COALESCE(pr_url,''), COALESCE(error,''),
		       '', '', '', '', ''
		FROM tasks`
	if hasMeta {
		taskQuery = `
			SELECT t.id, COALESCE(t.project_id,''), t.agent, COALESCE(t.model,''), t.prompt,
			       t.created_at, COALESCE(t.started_at,''), COALESCE(t.finished_at,''), t.status,
			       t.exit_code, t.read_only, COALESCE(t.base_commit_sha,''), COALESCE(t.commit_sha,''),
			       COALESCE(t.pr_url,''), COALESCE(t.error,''),
			       COALESCE(m.title,''), COALESCE(m.last_activity_at,''), COALESCE(m.import_error,''),
			       COALESCE(m.native_activity,''), COALESCE(m.pending_prompt,'')
			FROM tasks t
			LEFT JOIN conversation_meta m ON m.task_id=t.id`
	}
	// Tolerate test task tables without base_commit_sha
	hasBaseCol := false
	if ciRows, cerr := hdb.QueryContext(ctx, "PRAGMA table_info(tasks)"); cerr == nil {
		for ciRows.Next() {
			var cid, nn, pk int
			var cname, ctype string
			var dflt sql.NullString
			if ciRows.Scan(&cid, &cname, &ctype, &nn, &dflt, &pk) == nil && cname == "base_commit_sha" {
				hasBaseCol = true
			}
		}
		ciRows.Close()
	}
	if !hasBaseCol {
		taskQuery = strings.ReplaceAll(taskQuery, "COALESCE(t.base_commit_sha,''),", "'',")
		taskQuery = strings.ReplaceAll(taskQuery, "COALESCE(base_commit_sha,''),", "'',")
	}

	var tasks []rollupTask
	qRows, err := hdb.QueryContext(ctx, taskQuery)
	if err != nil {
		return RollupResult{}, err
	}
	for qRows.Next() {
		var rt rollupTask
		var ec sql.NullInt64
		var ro int
		if serr := qRows.Scan(
			&rt.id, &rt.projectID, &rt.agent, &rt.model, &rt.prompt,
			&rt.createdAt, &rt.startedAt, &rt.finishedAt, &rt.status,
			&ec, &ro, &rt.baseCommitSHA, &rt.commitSHA,
			&rt.prURL, &rt.errText,
			&rt.title, &rt.lastActivityAt, &rt.importErr, &rt.natAct, &rt.pendingPrompt,
		); serr != nil {
			qRows.Close()
			return RollupResult{}, serr
		}
		rt.readOnly = ro != 0
		if ec.Valid {
			v := ec.Int64
			rt.exitCode = &v
		}
		tasks = append(tasks, rt)
	}
	qRows.Close()

	maxEvents := make(map[string]int64)
	var globalMaxEv int64
	if hasEvents {
		eRows, eerr := hdb.QueryContext(ctx, "SELECT task_id, MAX(id) FROM events GROUP BY task_id")
		if eerr == nil {
			for eRows.Next() {
				var tid string
				var mid sql.NullInt64
				if eRows.Scan(&tid, &mid) == nil && mid.Valid {
					maxEvents[tid] = mid.Int64
					if mid.Int64 > globalMaxEv {
						globalMaxEv = mid.Int64
					}
				}
			}
			eRows.Close()
		}
	}

	deliveryCounts := make(map[string]int)
	if hasReqs {
		drRows, derr := hdb.QueryContext(ctx, "SELECT task_id, COUNT(*) FROM conversation_requests WHERE task_id IS NOT NULL GROUP BY task_id")
		if derr == nil {
			for drRows.Next() {
				var tid string
				var cnt int
				if drRows.Scan(&tid, &cnt) == nil {
					deliveryCounts[tid] += cnt
				}
			}
			drRows.Close()
		}
	}
	if hasQueue {
		dqRows, derr := hdb.QueryContext(ctx, "SELECT task_id, COUNT(*) FROM conversation_queue GROUP BY task_id")
		if derr == nil {
			for dqRows.Next() {
				var tid string
				var cnt int
				if dqRows.Scan(&tid, &cnt) == nil {
					deliveryCounts[tid] += cnt
				}
			}
			dqRows.Close()
		}
	}

	type changedItem struct {
		task  rollupTask
		maxEv int64
		sig   string
	}
	var changed []changedItem
	currentIDs := make(map[string]bool, len(tasks))
	for _, tk := range tasks {
		currentIDs[tk.id] = true
		maxEv := maxEvents[tk.id]
		tokTS := tokenMap[tk.id].updatedAt
		sig := taskSignature(tk, maxEv, deliveryCounts[tk.id], tokTS)
		if existingSigs[tk.id] != sig {
			changed = append(changed, changedItem{task: tk, maxEv: maxEv, sig: sig})
		}
	}
	var removedIDs []string
	for tid := range existingSigs {
		if !currentIDs[tid] {
			removedIDs = append(removedIDs, tid)
		}
	}

	nowISO := time.Now().UTC().Format("2006-01-02T15:04:05Z")

	if len(removedIDs) > 0 {
		if err := r.withMetricsTx(ctx, func(conn *sql.Conn) error {
			for _, tid := range removedIDs {
				if _, e := conn.ExecContext(ctx, "DELETE FROM turn_metrics WHERE task_id=?", tid); e != nil {
					return e
				}
				if _, e := conn.ExecContext(ctx, "DELETE FROM task_metrics WHERE task_id=?", tid); e != nil {
					return e
				}
			}
			return nil
		}); err != nil {
			return RollupResult{}, err
		}
	}

	for i := 0; i < len(changed); i += r.cfg.BatchSize {
		end := min(i+r.cfg.BatchSize, len(changed))
		batch := changed[i:end]
		ids := make([]any, len(batch))
		ph := make([]string, len(batch))
		for idx, item := range batch {
			ids[idx] = item.task.id
			ph[idx] = "?"
		}
		phList := strings.Join(ph, ",")

		eventsByTask := make(map[string][]projEvent)
		if hasEvents {
			evQuery := fmt.Sprintf(`
				SELECT id, task_id, created_at, stream,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.role'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.activity.category'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.activity.classification'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.activity.tool'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.activity.full_tool'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN COALESCE(json_extract(text,'$.activity.status'),'') ELSE '' END,
				       CASE WHEN stream='native' AND json_valid(text) THEN (json_extract(text,'$.activity.error') IS NOT NULL OR json_extract(text,'$.error') IS NOT NULL) ELSE 0 END,
				       CASE WHEN stream IN ('system','agent') THEN substr(text,1,256) ELSE '' END
				FROM events
				WHERE task_id IN (%s)
				ORDER BY task_id, id`, phList)
			evRows, eerr := hdb.QueryContext(ctx, evQuery, ids...)
			if eerr == nil {
				for evRows.Next() {
					var ev projEvent
					var nErrInt int
					if evRows.Scan(&ev.id, &ev.taskID, &ev.createdAt, &ev.stream, &ev.nRole, &ev.nCat, &ev.nCls, &ev.nTool, &ev.nFTool, &ev.nStatus, &nErrInt, &ev.shortText) == nil {
						ev.nErr = nErrInt != 0
						eventsByTask[ev.taskID] = append(eventsByTask[ev.taskID], ev)
					}
				}
				evRows.Close()
			}
		}

		delivByTask := make(map[string][]deliveryRow)
		if hasReqs {
			drRows, derr := hdb.QueryContext(ctx,
				fmt.Sprintf("SELECT task_id, status, COALESCE(created_at,''), COALESCE(delivered_at,'') FROM conversation_requests WHERE task_id IN (%s)", phList),
				ids...)
			if derr == nil {
				for drRows.Next() {
					var d deliveryRow
					if drRows.Scan(&d.taskID, &d.status, &d.createdAt, &d.deliveredAt) == nil {
						delivByTask[d.taskID] = append(delivByTask[d.taskID], d)
					}
				}
				drRows.Close()
			}
		}
		if hasQueue {
			dqRows, derr := hdb.QueryContext(ctx,
				fmt.Sprintf("SELECT task_id, status, COALESCE(created_at,''), COALESCE(delivered_at,'') FROM conversation_queue WHERE task_id IN (%s)", phList),
				ids...)
			if derr == nil {
				for dqRows.Next() {
					var d deliveryRow
					if dqRows.Scan(&d.taskID, &d.status, &d.createdAt, &d.deliveredAt) == nil {
						delivByTask[d.taskID] = append(delivByTask[d.taskID], d)
					}
				}
				dqRows.Close()
			}
		}

		if err := r.withMetricsTx(ctx, func(conn *sql.Conn) error {
			for _, item := range batch {
				tk := item.task
				tok, hasTok := tokenMap[tk.id]
				tMetric, turns := computeTaskMetrics(tk, eventsByTask[tk.id], delivByTask[tk.id], tok, hasTok, item.maxEv, item.sig, nowISO)
				if err := upsertTaskAndTurns(ctx, conn, tMetric, turns); err != nil {
					return err
				}
			}
			if _, err := conn.ExecContext(ctx, "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", nowISO); err != nil {
				return err
			}
			_, err := conn.ExecContext(ctx, "INSERT OR REPLACE INTO meta(key, value) VALUES ('source_max_event_id', ?)", strconv.FormatInt(globalMaxEv, 10))
			return err
		}); err != nil {
			return RollupResult{}, err
		}
	}

	if len(changed) == 0 {
		_ = r.withMetricsTx(ctx, func(conn *sql.Conn) error {
			_, _ = conn.ExecContext(ctx, "INSERT OR REPLACE INTO meta(key, value) VALUES ('source_max_event_id', ?)", strconv.FormatInt(globalMaxEv, 10))
			return nil
		})
	}

	return RollupResult{
		Synced:           len(changed),
		Removed:          len(removedIDs),
		Skipped:          false,
		ElapsedMS:        time.Since(t0).Milliseconds(),
		SourceMaxEventID: globalMaxEv,
	}, nil
}

func (r *RollupWorker) withMetricsTx(ctx context.Context, fn func(conn *sql.Conn) error) error {
	conn, err := r.mdb.Conn(ctx)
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

func taskSignature(t rollupTask, maxEv int64, delivCount int, tokTS string) string {
	ec := ""
	if t.exitCode != nil {
		ec = strconv.FormatInt(*t.exitCode, 10)
	}
	return strings.Join([]string{
		t.status, ec, t.model, t.finishedAt, t.lastActivityAt,
		t.commitSHA, t.prURL, t.errText, t.importErr, t.natAct,
		strconv.FormatInt(maxEv, 10), strconv.Itoa(delivCount), tokTS,
	}, "|")
}

func parseTS(raw string) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	if t, err := time.Parse(time.RFC3339Nano, s); err == nil {
		return t.UTC(), true
	}
	if t, err := time.Parse(time.RFC3339, s); err == nil {
		return t.UTC(), true
	}
	if t, err := time.Parse("2006-01-02T15:04:05", s); err == nil {
		return t.UTC(), true
	}
	return time.Time{}, false
}

func diffMS(start, end time.Time, startOK, endOK bool, capMS int64) *int64 {
	if !startOK || !endOK {
		return nil
	}
	ms := int64(math.Round(end.Sub(start).Seconds() * 1000.0))
	if ms < 0 || (capMS > 0 && ms > capMS) {
		return nil
	}
	return &ms
}

func avgIntPtr(vals []int64) *int64 {
	if len(vals) == 0 {
		return nil
	}
	var sum int64
	for _, v := range vals {
		sum += v
	}
	res := int64(math.Round(float64(sum) / float64(len(vals))))
	return &res
}

func pctIntPtr(vals []int64, pct float64) *int64 {
	if len(vals) == 0 {
		return nil
	}
	cp := append([]int64(nil), vals...)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	if len(cp) == 1 {
		res := cp[0]
		return &res
	}
	rank := (pct / 100.0) * float64(len(cp)-1)
	lo := int(math.Floor(rank))
	hi := int(math.Ceil(rank))
	w := rank - float64(lo)
	res := int64(math.Round(float64(cp[lo]) + float64(cp[hi]-cp[lo])*w))
	return &res
}

type rawTurn struct {
	index                                    int
	startedAt                                string
	startDT                                  time.Time
	startOK                                  bool
	firstActAt                               string
	firstActDT                               time.Time
	firstActOK                               bool
	endDT                                    time.Time
	endOK                                    bool
	lastEvDT                                 time.Time
	lastEvOK                                 bool
	toolCalls, toolErrs                      int
	hadQuestion, hasAssistant, hadAnyAct     bool
	categories                               map[string]int
	lastSig                                  string
	consecSame, maxConsecSame                int
}

type computedTurn struct {
	index        int
	startedAt    string
	firstActAt   *string
	endedAt      *string
	ttfaMS       *int64
	durMS        *int64
	toolCalls    int
	toolErrors   int
	thrash       int
	hadQuestion  int
	completed    int
	catsJSON     string
}

type computedTaskMetric struct {
	taskID, projectID, agent string
	model                    *string
	title, status            string
	exitCode                 *int64
	readOnly                 int
	createdAt                *string
	startedAt                *string
	finishedAt               *string
	lastActivityAt           *string
	durMS                    *int64
	turnCount, asstTurns     int
	toolCalls, toolErrors    int
	catsJSON                 string
	thrashTurns, qCount      int
	avgTurn, p50Turn         *int64
	p95Turn, maxTurn         *int64
	avgTTFA, p50TTFA         *int64
	p95TTFA                  *int64
	avgQWait, maxQWait       *int64
	delivTotal, delivFail    int
	delivUnc                 int
	hasErr, hasImpErr        int
	blocked, shipped         int
	errText                  *string
	inTok, outTok, cacheTok  int64
	maxEvID                  int64
	sig, syncedAt            string
}

func classifyProjEvent(ev projEvent) (kind, cat, tool string, isErr, isQ bool) {
	switch ev.stream {
	case "input":
		return "user", "", "", false, false
	case "system":
		if errorTextRe.MatchString(ev.shortText) {
			return "error", "", "", true, false
		}
		if strings.Contains(ev.shortText, "Process exited with code 0") {
			return "system_ok", "", "", false, false
		}
		return "system", "", "", false, false
	case "native":
		switch ev.nRole {
		case "user":
			return "user", "", "", false, false
		case "assistant":
			return "assistant", "", "", false, false
		case "activity":
			cat = ev.nCat
			if cat == "" {
				cat = ev.nCls
			}
			if cat == "" {
				cat = "Command"
			}
			tool = ev.nTool
			if tool == "" {
				tool = ev.nFTool
			}
			if tool == "" {
				tool = "tool"
			}
			lowSt := strings.ToLower(ev.nStatus)
			isErr = lowSt == "error" || lowSt == "failed" || ev.nErr
			isQ = cat == "Question" || tool == "ask_question" || tool == "prompt_user" || tool == "question"
			return "tool", cat, tool, isErr, isQ
		default:
			return "other", "", "", false, false
		}
	case "agent":
		if errorTextRe.MatchString(ev.shortText) {
			return "error", "", "", true, false
		}
		trimmed := strings.TrimSpace(ev.shortText)
		if strings.HasPrefix(trimmed, "{") && (strings.Contains(trimmed, `"status":"ERROR"`) || strings.Contains(trimmed, `"status": "ERROR"`) || strings.Contains(trimmed, `"is_error":true`) || strings.Contains(trimmed, `"is_error": true`)) {
			return "error", "", "", true, false
		}
		return "agent_output", "", "", false, false
	default:
		return "other", "", "", false, false
	}
}

func optStrPtr(s string) *string {
	if s == "" {
		return nil
	}
	v := s
	return &v
}

func computeTaskMetrics(
	tk rollupTask, events []projEvent, deliveries []deliveryRow,
	tok tokenRow, hasTok bool, maxEv int64, sig, nowISO string,
) (computedTaskMetric, []computedTurn) {
	var turnsRaw []*rawTurn
	var cur *rawTurn

	startTurn := func(tsStr string, dt time.Time, ok bool) *rawTurn {
		rt := &rawTurn{
			index:      len(turnsRaw),
			startedAt:  tsStr,
			startDT:    dt,
			startOK:    ok,
			categories: make(map[string]int),
		}
		turnsRaw = append(turnsRaw, rt)
		cur = rt
		return rt
	}

	for _, ev := range events {
		kind, cat, tool, isErr, isQ := classifyProjEvent(ev)
		tsStr := ev.createdAt
		if tsStr == "" {
			tsStr = tk.startedAt
		}
		if tsStr == "" {
			tsStr = tk.createdAt
		}
		if tsStr == "" {
			tsStr = nowISO
		}
		tsDT, tsOK := parseTS(tsStr)

		if kind == "user" {
			if cur != nil && !cur.hadAnyAct && cur.startOK && tsOK && math.Abs(tsDT.Sub(cur.startDT).Seconds()*1000.0) <= userEchoDedupMS {
				continue
			}
			startTurn(tsStr, tsDT, tsOK)
			continue
		}
		if cur == nil {
			initTS := tk.startedAt
			if initTS == "" {
				initTS = tk.createdAt
			}
			if initTS == "" {
				initTS = tsStr
			}
			idt, iok := parseTS(initTS)
			startTurn(initTS, idt, iok)
		}
		if tsOK {
			cur.lastEvDT = tsDT
			cur.lastEvOK = true
		}
		if kind == "tool" || kind == "assistant" || kind == "agent_output" {
			cur.hadAnyAct = true
			if !cur.firstActOK && tsOK {
				cur.firstActDT = tsDT
				cur.firstActOK = true
				cur.firstActAt = tsStr
			}
		}
		switch kind {
		case "tool":
			cur.toolCalls++
			cur.categories[cat]++
			tSig := cat + "|" + tool
			if tSig == cur.lastSig {
				cur.consecSame++
			} else {
				cur.lastSig = tSig
				cur.consecSame = 1
			}
			if cur.consecSame > cur.maxConsecSame {
				cur.maxConsecSame = cur.consecSame
			}
			if isErr {
				cur.toolErrs++
			}
			if isQ {
				cur.hadQuestion = true
			}
		case "assistant":
			cur.hasAssistant = true
			cur.endDT = tsDT
			cur.endOK = tsOK
		case "error":
			cur.hadAnyAct = true
			cur.toolErrs++
			if !cur.firstActOK && tsOK {
				cur.firstActDT = tsDT
				cur.firstActOK = true
				cur.firstActAt = tsStr
			}
		}
	}

	if len(turnsRaw) == 0 && (tk.startedAt != "" || tk.status == "finished" || tk.status == "failed" || tk.status == "stopped") {
		initTS := tk.startedAt
		if initTS == "" {
			initTS = tk.createdAt
		}
		if initTS == "" {
			initTS = nowISO
		}
		idt, iok := parseTS(initTS)
		startTurn(initTS, idt, iok)
	}

	turns := make([]computedTurn, 0, len(turnsRaw))
	var turnDurs, ttfas []int64
	allCats := make(map[string]int)
	asstTurns, totalTools, totalToolErrs, thrashTurns, qTurns := 0, 0, 0, 0, 0

	for idx, raw := range turnsRaw {
		hasNext := idx+1 < len(turnsRaw)
		endDT, endOK := raw.endDT, raw.endOK
		if !endOK && raw.lastEvOK {
			endDT, endOK = raw.lastEvDT, true
		}
		if !endOK && !hasNext {
			if fdt, fok := parseTS(tk.finishedAt); fok && raw.startOK && !fdt.Before(raw.startDT) {
				endDT, endOK = fdt, true
			}
		}
		ttfa := diffMS(raw.startDT, raw.firstActDT, raw.startOK, raw.firstActOK, maxTTFAMS)
		dur := diffMS(raw.startDT, endDT, raw.startOK, endOK, maxTurnDurationMS)
		thrash := 0
		if raw.toolCalls >= 20 || raw.maxConsecSame >= 4 || raw.toolErrs >= 3 {
			thrash = 1
		}
		completed := 0
		if raw.hasAssistant || (!hasNext && tk.status == "finished" && (tk.exitCode == nil || *tk.exitCode == 0)) {
			completed = 1
		}
		hadQ := 0
		if raw.hadQuestion {
			hadQ = 1
			qTurns++
		}
		var endStr *string
		if endOK {
			s := endDT.Format("2006-01-02T15:04:05Z")
			endStr = &s
		}
		cb, _ := json.Marshal(raw.categories)
		if ttfa != nil {
			ttfas = append(ttfas, *ttfa)
		}
		if dur != nil {
			turnDurs = append(turnDurs, *dur)
		}
		asstTurns += completed
		totalTools += raw.toolCalls
		totalToolErrs += raw.toolErrs
		thrashTurns += thrash
		for k, v := range raw.categories {
			allCats[k] += v
		}
		turns = append(turns, computedTurn{
			index: raw.index, startedAt: raw.startedAt, firstActAt: optStrPtr(raw.firstActAt),
			endedAt: endStr, ttfaMS: ttfa, durMS: dur, toolCalls: raw.toolCalls,
			toolErrors: raw.toolErrs, thrash: thrash, hadQuestion: hadQ, completed: completed, catsJSON: string(cb),
		})
	}

	var qWaits []int64
	dTotal, dFail, dUnc := len(deliveries), 0, 0
	for _, d := range deliveries {
		switch strings.ToLower(d.status) {
		case "failed":
			dFail++
		case "uncertain":
			dUnc++
		}
		sdt, sok := parseTS(d.createdAt)
		edt, eok := parseTS(d.deliveredAt)
		if w := diffMS(sdt, edt, sok, eok, maxQueueWaitMS); w != nil {
			qWaits = append(qWaits, *w)
		}
	}

	sRef, sOK := parseTS(tk.startedAt)
	if !sOK {
		sRef, sOK = parseTS(tk.createdAt)
	}
	eRef, eOK := parseTS(tk.finishedAt)
	if !eOK {
		eRef, eOK = parseTS(tk.lastActivityAt)
	}
	taskDur := diffMS(sRef, eRef, sOK, eOK, maxTurnDurationMS)

	ro := 0
	if tk.readOnly {
		ro = 1
	}
	shipped := 0
	csha := strings.TrimSpace(tk.commitSHA)
	bsha := strings.TrimSpace(tk.baseCommitSHA)
	if !tk.readOnly && (strings.TrimSpace(tk.prURL) != "" || (csha != "" && csha != bsha)) {
		shipped = 1
	}
	effModel := strings.TrimSpace(tk.model)
	if effModel == "" && hasTok {
		effModel = strings.TrimSpace(tok.reportedModel)
	}
	hasErr := 0
	if strings.TrimSpace(tk.errText) != "" || tk.status == "failed" {
		hasErr = 1
	}
	hasImpErr := 0
	if strings.TrimSpace(tk.importErr) != "" {
		hasImpErr = 1
	}
	blk := 0
	if tk.natAct == "blocked" {
		blk = 1
	}
	title := strings.TrimSpace(tk.title)
	if title == "" {
		flat := strings.Join(strings.Fields(tk.prompt), " ")
		if len([]rune(flat)) > 140 {
			title = string([]rune(flat)[:140]) + "…"
		} else {
			title = flat
		}
	}
	qCount := qTurns
	if strings.TrimSpace(tk.pendingPrompt) != "" && qCount == 0 {
		qCount = 1
	}

	var maxTurn, maxQWait *int64
	for _, d := range turnDurs {
		if maxTurn == nil || d > *maxTurn {
			v := d
			maxTurn = &v
		}
	}
	for _, w := range qWaits {
		if maxQWait == nil || w > *maxQWait {
			v := w
			maxQWait = &v
		}
	}
	var errPtr *string
	if strings.TrimSpace(tk.errText) != "" {
		clean := redact.Text(strings.TrimSpace(tk.errText))
		if len(clean) > 300 {
			clean = clean[:300]
		}
		errPtr = &clean
	}
	allCatsB, _ := json.Marshal(allCats)
	ag := strings.ToLower(strings.TrimSpace(tk.agent))
	if ag == "" {
		ag = "unknown"
	}
	st := strings.ToLower(strings.TrimSpace(tk.status))
	if st == "" {
		st = "unknown"
	}

	return computedTaskMetric{
		taskID: tk.id, projectID: tk.projectID, agent: ag, model: optStrPtr(effModel),
		title: title, status: st, exitCode: tk.exitCode, readOnly: ro,
		createdAt: optStrPtr(tk.createdAt), startedAt: optStrPtr(tk.startedAt),
		finishedAt: optStrPtr(tk.finishedAt), lastActivityAt: optStrPtr(tk.lastActivityAt),
		durMS: taskDur, turnCount: len(turns), asstTurns: asstTurns,
		toolCalls: totalTools, toolErrors: totalToolErrs, catsJSON: string(allCatsB),
		thrashTurns: thrashTurns, qCount: qCount,
		avgTurn: avgIntPtr(turnDurs), p50Turn: pctIntPtr(turnDurs, 50), p95Turn: pctIntPtr(turnDurs, 95), maxTurn: maxTurn,
		avgTTFA: avgIntPtr(ttfas), p50TTFA: pctIntPtr(ttfas, 50), p95TTFA: pctIntPtr(ttfas, 95),
		avgQWait: avgIntPtr(qWaits), maxQWait: maxQWait,
		delivTotal: dTotal, delivFail: dFail, delivUnc: dUnc,
		hasErr: hasErr, hasImpErr: hasImpErr, blocked: blk, shipped: shipped,
		errText: errPtr, inTok: tok.input, outTok: tok.output, cacheTok: tok.cacheRead,
		maxEvID: maxEv, sig: sig, syncedAt: nowISO,
	}, turns
}

func upsertTaskAndTurns(ctx context.Context, conn *sql.Conn, m computedTaskMetric, turns []computedTurn) error {
	_, err := conn.ExecContext(ctx, `
		INSERT INTO task_metrics(
			task_id, project_id, agent, model, title, status, exit_code, read_only,
			created_at, started_at, finished_at, last_activity_at, duration_ms,
			turn_count, assistant_turns, tool_calls, tool_errors, tool_categories_json,
			thrash_turns, question_count, avg_turn_ms, p50_turn_ms, p95_turn_ms, max_turn_ms,
			avg_ttfa_ms, p50_ttfa_ms, p95_ttfa_ms, avg_queue_wait_ms, max_queue_wait_ms,
			delivery_total, delivery_failed, delivery_uncertain,
			has_error, has_import_error, blocked, shipped, error_text,
			input_tokens, output_tokens, cache_read_tokens,
			source_max_event_id, source_signature, synced_at
		) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
		ON CONFLICT(task_id) DO UPDATE SET
			project_id=excluded.project_id,
			agent=excluded.agent,
			model=excluded.model,
			title=excluded.title,
			status=excluded.status,
			exit_code=excluded.exit_code,
			read_only=excluded.read_only,
			created_at=excluded.created_at,
			started_at=excluded.started_at,
			finished_at=excluded.finished_at,
			last_activity_at=excluded.last_activity_at,
			duration_ms=excluded.duration_ms,
			turn_count=excluded.turn_count,
			assistant_turns=excluded.assistant_turns,
			tool_calls=excluded.tool_calls,
			tool_errors=excluded.tool_errors,
			tool_categories_json=excluded.tool_categories_json,
			thrash_turns=excluded.thrash_turns,
			question_count=excluded.question_count,
			avg_turn_ms=excluded.avg_turn_ms,
			p50_turn_ms=excluded.p50_turn_ms,
			p95_turn_ms=excluded.p95_turn_ms,
			max_turn_ms=excluded.max_turn_ms,
			avg_ttfa_ms=excluded.avg_ttfa_ms,
			p50_ttfa_ms=excluded.p50_ttfa_ms,
			p95_ttfa_ms=excluded.p95_ttfa_ms,
			avg_queue_wait_ms=excluded.avg_queue_wait_ms,
			max_queue_wait_ms=excluded.max_queue_wait_ms,
			delivery_total=excluded.delivery_total,
			delivery_failed=excluded.delivery_failed,
			delivery_uncertain=excluded.delivery_uncertain,
			has_error=excluded.has_error,
			has_import_error=excluded.has_import_error,
			blocked=excluded.blocked,
			shipped=excluded.shipped,
			error_text=excluded.error_text,
			input_tokens=excluded.input_tokens,
			output_tokens=excluded.output_tokens,
			cache_read_tokens=excluded.cache_read_tokens,
			source_max_event_id=excluded.source_max_event_id,
			source_signature=excluded.source_signature,
			synced_at=excluded.synced_at`,
		m.taskID, m.projectID, m.agent, m.model, m.title, m.status, m.exitCode, m.readOnly,
		m.createdAt, m.startedAt, m.finishedAt, m.lastActivityAt, m.durMS,
		m.turnCount, m.asstTurns, m.toolCalls, m.toolErrors, m.catsJSON,
		m.thrashTurns, m.qCount, m.avgTurn, m.p50Turn, m.p95Turn, m.maxTurn,
		m.avgTTFA, m.p50TTFA, m.p95TTFA, m.avgQWait, m.maxQWait,
		m.delivTotal, m.delivFail, m.delivUnc,
		m.hasErr, m.hasImpErr, m.blocked, m.shipped, m.errText,
		m.inTok, m.outTok, m.cacheTok, m.maxEvID, m.sig, m.syncedAt,
	)
	if err != nil {
		return err
	}
	if _, err := conn.ExecContext(ctx, "DELETE FROM turn_metrics WHERE task_id=?", m.taskID); err != nil {
		return err
	}
	for _, t := range turns {
		if _, err := conn.ExecContext(ctx, `
			INSERT INTO turn_metrics(
				task_id, turn_index, agent, model, project_id,
				started_at, first_activity_at, ended_at,
				ttfa_ms, duration_ms, tool_calls, tool_errors,
				thrash, had_question, completed, categories_json
			) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
			m.taskID, t.index, m.agent, m.model, m.projectID,
			t.startedAt, t.firstActAt, t.endedAt,
			t.ttfaMS, t.durMS, t.toolCalls, t.toolErrors,
			t.thrash, t.hadQuestion, t.completed, t.catsJSON,
		); err != nil {
			return err
		}
	}
	return nil
}
