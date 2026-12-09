package store

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"agent-hub/internal/metrics"
)

var agentLabels = map[string]string{
	"agy":    "Antigravity",
	"claude": "Claude",
	"codex":  "Codex",
	"cmd":    "Command Code",
}

func NormalizeAgentFilter(raw string) string {
	s := strings.ToLower(strings.TrimSpace(raw))
	switch s {
	case "antigravity":
		return "agy"
	case "commandcode", "command-code", "cmdc":
		return "cmd"
	default:
		return s
	}
}

type PerfOpts struct {
	Days      *int
	Agent     string
	Model     string
	ProjectID string
	Limit     int
}

type taskMetricRow struct {
	TaskID             string
	ProjectID          string
	Agent              string
	Model              string
	Title              string
	Status             string
	ExitCode           *int64
	ReadOnly           bool
	CreatedAt          string
	StartedAt          string
	FinishedAt         string
	LastActivityAt     string
	DurationMS         *int64
	TurnCount          int
	AssistantTurns     int
	ToolCalls          int
	ToolErrors         int
	ThrashTurns        int
	QuestionCount      int
	MaxTurnMS          *int64
	P50TTFAMS          *int64
	AvgQueueWaitMS     *int64
	DeliveryTotal      int
	DeliveryFailed     int
	DeliveryUncertain  int
	HasError           bool
	HasImportError     bool
	Blocked            bool
	Shipped            bool
	ErrorText          *string
	InputTokens        int64
	OutputTokens       int64
	CacheReadTokens    int64
}

type turnMetricRow struct {
	TaskID         string
	TTFA           *int64
	DurationMS     *int64
	ToolCalls      int
	ToolErrors     int
	Thrash         int
	HadQuestion    int
	Completed      int
	CategoriesJSON string
}

func (s *Store) GetPerformance(ctx context.Context, opts PerfOpts, httpSnap *metrics.Snapshot) (map[string]any, error) {
	agentFilter := NormalizeAgentFilter(opts.Agent)
	modelFilter := strings.TrimSpace(opts.Model)
	projectFilter := strings.TrimSpace(opts.ProjectID)
	limit := opts.Limit
	if limit <= 0 {
		limit = 10
	}
	if limit > 50 {
		limit = 50
	}

	var windowDays any
	var cutoffISO string
	if opts.Days != nil && *opts.Days > 0 {
		wd := min(*opts.Days, 365)
		windowDays = wd
		cutoffISO = time.Now().UTC().AddDate(0, 0, -wd).Format("2006-01-02T15:04:05Z")
	}

	var taskRows []taskMetricRow
	var turnRows []turnMetricRow
	var lastSyncAt any

	mdb, err := s.MetricsDB()
	if err != nil {
		if !os.IsNotExist(err) {
			return nil, err
		}
		// Empty scorecard if metrics.sqlite3 has not been initialized yet
		return buildEmptyPerformance(windowDays, agentFilter, modelFilter, projectFilter, httpSnap), nil
	}

	var clauses []string
	var params []any
	if cutoffISO != "" {
		clauses = append(clauses, "COALESCE(last_activity_at, finished_at, started_at, created_at) >= ?")
		params = append(params, cutoffISO)
	}
	if agentFilter != "" {
		clauses = append(clauses, "agent = ?")
		params = append(params, agentFilter)
	}
	if modelFilter != "" {
		clauses = append(clauses, "COALESCE(model, 'unspecified') = ?")
		params = append(params, modelFilter)
	}
	if projectFilter != "" {
		clauses = append(clauses, "project_id = ?")
		params = append(params, projectFilter)
	}
	whereSQL := ""
	if len(clauses) > 0 {
		whereSQL = "WHERE " + strings.Join(clauses, " AND ")
	}

	rows, err := mdb.QueryContext(ctx, fmt.Sprintf(`
		SELECT task_id, COALESCE(project_id,''), agent, COALESCE(model,''), COALESCE(title,''),
		       status, exit_code, read_only, COALESCE(created_at,''), COALESCE(started_at,''),
		       COALESCE(finished_at,''), COALESCE(last_activity_at,''), duration_ms,
		       turn_count, assistant_turns, tool_calls, tool_errors, thrash_turns, question_count,
		       max_turn_ms, p50_ttfa_ms, avg_queue_wait_ms, delivery_total, delivery_failed,
		       delivery_uncertain, has_error, has_import_error, blocked, shipped, error_text,
		       input_tokens, output_tokens, cache_read_tokens
		FROM task_metrics %s
		ORDER BY created_at DESC`, whereSQL), params...)
	if err != nil {
		return nil, err
	}

	var taskIDs []string
	for rows.Next() {
		var r taskMetricRow
		var ec, dur, maxTurn, p50ttfa, qwait sql.NullInt64
		var errTxt sql.NullString
		var ro, he, hie, blk, shp int
		if scanErr := rows.Scan(
			&r.TaskID, &r.ProjectID, &r.Agent, &r.Model, &r.Title,
			&r.Status, &ec, &ro, &r.CreatedAt, &r.StartedAt,
			&r.FinishedAt, &r.LastActivityAt, &dur,
			&r.TurnCount, &r.AssistantTurns, &r.ToolCalls, &r.ToolErrors, &r.ThrashTurns, &r.QuestionCount,
			&maxTurn, &p50ttfa, &qwait, &r.DeliveryTotal, &r.DeliveryFailed,
			&r.DeliveryUncertain, &he, &hie, &blk, &shp, &errTxt,
			&r.InputTokens, &r.OutputTokens, &r.CacheReadTokens,
		); scanErr != nil {
			rows.Close()
			return nil, scanErr
		}
		r.ReadOnly = ro != 0
		r.HasError = he != 0
		r.HasImportError = hie != 0
		r.Blocked = blk != 0
		r.Shipped = shp != 0
		r.ExitCode = nullIntPtr(ec)
		r.DurationMS = nullIntPtr(dur)
		r.MaxTurnMS = nullIntPtr(maxTurn)
		r.P50TTFAMS = nullIntPtr(p50ttfa)
		r.AvgQueueWaitMS = nullIntPtr(qwait)
		r.ErrorText = nullStrPtr(errTxt)
		taskRows = append(taskRows, r)
		taskIDs = append(taskIDs, r.TaskID)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}

	for i := 0; i < len(taskIDs); i += 200 {
		chunk := taskIDs[i:min(i+200, len(taskIDs))]
		ph := strings.TrimRight(strings.Repeat("?,", len(chunk)), ",")
		args := make([]any, len(chunk))
		for j, id := range chunk {
			args[j] = id
		}
		tRows, qerr := mdb.QueryContext(ctx, fmt.Sprintf(`
			SELECT task_id, ttfa_ms, duration_ms, tool_calls, tool_errors,
			       thrash, had_question, completed, categories_json
			FROM turn_metrics WHERE task_id IN (%s)`, ph), args...)
		if qerr != nil {
			return nil, qerr
		}
		for tRows.Next() {
			var tr turnMetricRow
			var ttfa, dur sql.NullInt64
			if scanErr := tRows.Scan(&tr.TaskID, &ttfa, &dur, &tr.ToolCalls, &tr.ToolErrors, &tr.Thrash, &tr.HadQuestion, &tr.Completed, &tr.CategoriesJSON); scanErr != nil {
				tRows.Close()
				return nil, scanErr
			}
			tr.TTFA = nullIntPtr(ttfa)
			tr.DurationMS = nullIntPtr(dur)
			turnRows = append(turnRows, tr)
		}
		tRows.Close()
	}

	var syncVal string
	if err := mdb.QueryRowContext(ctx, "SELECT value FROM meta WHERE key='last_sync_at'").Scan(&syncVal); err == nil && syncVal != "" {
		lastSyncAt = syncVal
	}

	turnsByTask := make(map[string][]turnMetricRow)
	var allTTFAs, allDurs []int64
	for _, tr := range turnRows {
		turnsByTask[tr.TaskID] = append(turnsByTask[tr.TaskID], tr)
		if tr.TTFA != nil {
			allTTFAs = append(allTTFAs, *tr.TTFA)
		}
		if tr.DurationMS != nil {
			allDurs = append(allDurs, *tr.DurationMS)
		}
	}
	cohortTTFA := percentileInt(allTTFAs, 50)
	cohortDur := percentileInt(allDurs, 50)

	overall := aggregateGroup(nil, taskRows, turnRows, cohortTTFA, cohortDur)

	byAgent := make(map[string][]taskMetricRow)
	for _, r := range taskRows {
		byAgent[r.Agent] = append(byAgent[r.Agent], r)
	}
	agentCards := make([]map[string]any, 0, len(byAgent))
	for ag, rows := range byAgent {
		var agTurns []turnMetricRow
		for _, r := range rows {
			agTurns = append(agTurns, turnsByTask[r.TaskID]...)
		}
		label := agentLabels[ag]
		if label == "" {
			label = ag
		}
		agentCards = append(agentCards, aggregateGroup(map[string]any{"agent": ag, "label": label}, rows, agTurns, cohortTTFA, cohortDur))
	}
	sortCards(agentCards)

	type modKey struct{ agent, model string }
	byModel := make(map[modKey][]taskMetricRow)
	for _, r := range taskRows {
		m := r.Model
		if m == "" {
			m = "unspecified"
		}
		byModel[modKey{r.Agent, m}] = append(byModel[modKey{r.Agent, m}], r)
	}
	modelCards := make([]map[string]any, 0, len(byModel))
	for k, rows := range byModel {
		var mTurns []turnMetricRow
		for _, r := range rows {
			mTurns = append(mTurns, turnsByTask[r.TaskID]...)
		}
		label := agentLabels[k.agent]
		if label == "" {
			label = k.agent
		}
		modelCards = append(modelCards, aggregateGroup(map[string]any{"agent": k.agent, "label": label, "model": k.model}, rows, mTurns, cohortTTFA, cohortDur))
	}
	sortCards(modelCards)

	underperformers := make([]map[string]any, 0)
	for _, c := range agentCards {
		flags := c["flags"].([]string)
		score := c["score"].(int)
		if len(flags) > 0 || score < 85 {
			tasksObj := c["tasks"].(map[string]any)
			turnsObj := c["turns"].(map[string]any)
			toolsObj := c["tools"].(map[string]any)
			underperformers = append(underperformers, map[string]any{
				"scope":           "agent",
				"agent":           c["agent"],
				"label":           c["label"],
				"model":           nil,
				"score":           score,
				"tasks":           tasksObj["total"],
				"failure_rate":    tasksObj["failure_rate"],
				"thrash_rate":     toolsObj["thrash_rate"],
				"duration_p50_ms": turnsObj["duration_p50_ms"],
				"ttfa_p50_ms":     turnsObj["ttfa_p50_ms"],
				"flags":           flags,
				"reasons":         c["reasons"],
			})
		}
	}
	for _, c := range modelCards {
		flags := c["flags"].([]string)
		score := c["score"].(int)
		tasksObj := c["tasks"].(map[string]any)
		if tasksObj["total"].(int) >= 3 && (len(flags) > 0 || score < 85) {
			turnsObj := c["turns"].(map[string]any)
			toolsObj := c["tools"].(map[string]any)
			underperformers = append(underperformers, map[string]any{
				"scope":           "model",
				"agent":           c["agent"],
				"label":           c["label"],
				"model":           c["model"],
				"score":           score,
				"tasks":           tasksObj["total"],
				"failure_rate":    tasksObj["failure_rate"],
				"thrash_rate":     toolsObj["thrash_rate"],
				"duration_p50_ms": turnsObj["duration_p50_ms"],
				"ttfa_p50_ms":     turnsObj["ttfa_p50_ms"],
				"flags":           flags,
				"reasons":         c["reasons"],
			})
		}
	}
	sort.Slice(underperformers, func(i, j int) bool {
		si, sj := underperformers[i]["score"].(int), underperformers[j]["score"].(int)
		if si != sj {
			return si < sj
		}
		fi, fj := len(underperformers[i]["flags"].([]string)), len(underperformers[j]["flags"].([]string))
		if fi != fj {
			return fi > fj
		}
		return underperformers[i]["tasks"].(int) > underperformers[j]["tasks"].(int)
	})
	if len(underperformers) > 15 {
		underperformers = underperformers[:15]
	}
	if len(agentCards) > 10 {
		agentCards = agentCards[:10]
	}
	if len(modelCards) > 20 {
		modelCards = modelCards[:20]
	}

	out := map[string]any{
		"window_days": windowDays,
		"filters": map[string]any{
			"agent":      strOrNil(agentFilter),
			"model":      strOrNil(modelFilter),
			"project_id": strOrNil(projectFilter),
		},
		"generated_at": utcNow(),
		"last_sync_at": lastSyncAt,
		"log_path":     performanceLogPath(),
		"summary": map[string]any{
			"score":    overall["score"],
			"tasks":    overall["tasks"],
			"turns":    overall["turns"],
			"tools":    overall["tools"],
			"shipping": overall["shipping"],
			"tokens":   overall["tokens"],
		},
		"queue_health":    overall["delivery"],
		"underperformers": underperformers,
		"agents":          agentCards,
		"models":          modelCards,
		"worst_tasks":     worstTasks(taskRows, limit),
		"recent_tasks":    recentTasks(taskRows, limit),
		"collected_at":    utcNow(),
	}
	if httpSnap != nil {
		routes := httpSnap.Routes
		if len(routes) > 15 {
			routes = routes[:15]
		}
		out["http"] = map[string]any{
			"uptime_seconds": httpSnap.UptimeSeconds,
			"total_requests": httpSnap.TotalRequests,
			"errors_4xx":     httpSnap.Errors4xx,
			"errors_5xx":     httpSnap.Errors5xx,
			"live_streams":   httpSnap.LiveStreams,
			"streams_opened": httpSnap.StreamsOpened,
			"routes":         routes,
		}
	}
	return out, nil
}

func buildEmptyPerformance(windowDays any, agentFilter, modelFilter, projectFilter string, httpSnap *metrics.Snapshot) map[string]any {
	overall := aggregateGroup(nil, nil, nil, nil, nil)
	out := map[string]any{
		"window_days": windowDays,
		"filters": map[string]any{
			"agent":      strOrNil(agentFilter),
			"model":      strOrNil(modelFilter),
			"project_id": strOrNil(projectFilter),
		},
		"generated_at":    utcNow(),
		"last_sync_at":    nil,
		"log_path":        performanceLogPath(),
		"summary":         map[string]any{"score": overall["score"], "tasks": overall["tasks"], "turns": overall["turns"], "tools": overall["tools"], "shipping": overall["shipping"], "tokens": overall["tokens"]},
		"queue_health":    overall["delivery"],
		"underperformers": []map[string]any{},
		"agents":          []map[string]any{},
		"models":          []map[string]any{},
		"worst_tasks":     []map[string]any{},
		"recent_tasks":    []map[string]any{},
		"collected_at":    utcNow(),
	}
	if httpSnap != nil {
		out["http"] = httpSnap
	}
	return out
}

func aggregateGroup(keyFields map[string]any, taskRows []taskMetricRow, turnRows []turnMetricRow, cohortTTFA, cohortDur *int64) map[string]any {
	totalTasks := len(taskRows)
	var finished, failed, stopped, active, withExit, nonzeroExit, importErrors, blocked int
	var writeTasks, shippedTasks int
	var deliveryTotal, deliveryFailed, deliveryUncertain int
	var queueWaits []int64
	var tasksWithTokens int
	var tokIn, tokOut, tokCache int64

	for _, r := range taskRows {
		switch r.Status {
		case "finished", "archived":
			finished++
		case "failed":
			failed++
		case "stopped":
			stopped++
		case "running", "queued", "waiting", "dispatching":
			active++
		}
		if r.ExitCode != nil {
			withExit++
			if *r.ExitCode != 0 {
				nonzeroExit++
			}
		}
		if r.HasImportError {
			importErrors++
		}
		if r.Blocked {
			blocked++
		}
		if !r.ReadOnly && (r.Status == "finished" || r.Status == "archived" || r.Status == "failed") {
			writeTasks++
			if r.Shipped {
				shippedTasks++
			}
		}
		deliveryTotal += r.DeliveryTotal
		deliveryFailed += r.DeliveryFailed
		deliveryUncertain += r.DeliveryUncertain
		if r.AvgQueueWaitMS != nil {
			queueWaits = append(queueWaits, *r.AvgQueueWaitMS)
		}
		if r.InputTokens > 0 || r.OutputTokens > 0 || r.CacheReadTokens > 0 {
			tasksWithTokens++
			tokIn += r.InputTokens
			tokOut += r.OutputTokens
			tokCache += r.CacheReadTokens
		}
	}
	terminal := finished + failed + stopped
	deliveryOK := max(0, deliveryTotal-deliveryFailed-deliveryUncertain)

	totalTurns := len(turnRows)
	var completedTurns, thrashTurns, questionTurns, totalTools, totalToolErrors int
	var turnDurs, ttfas []int64
	cats := make(map[string]int)
	for _, t := range turnRows {
		if t.Completed != 0 {
			completedTurns++
		}
		if t.DurationMS != nil {
			turnDurs = append(turnDurs, *t.DurationMS)
		}
		if t.TTFA != nil {
			ttfas = append(ttfas, *t.TTFA)
		}
		if t.Thrash != 0 {
			thrashTurns++
		}
		if t.HadQuestion != 0 {
			questionTurns++
		}
		totalTools += t.ToolCalls
		totalToolErrors += t.ToolErrors
		if t.CategoriesJSON != "" && t.CategoriesJSON != "{}" {
			var parsed map[string]int
			if json.Unmarshal([]byte(t.CategoriesJSON), &parsed) == nil {
				for k, v := range parsed {
					cats[k] += v
				}
			}
		}
	}

	failureRate := rateVal(failed, terminal)
	completionRate := rateVal(finished, terminal)
	nonzeroExitRate := rateVal(nonzeroExit, withExit)
	importErrRate := rateVal(importErrors, totalTasks)
	thrashRate := rateVal(thrashTurns, totalTurns)
	toolErrRate := rateVal(totalToolErrors, max(totalTools, totalTurns))
	questionRate := rateVal(questionTurns, totalTurns)
	delivRel := rateVal(deliveryOK, deliveryTotal)
	shipRate := rateVal(shippedTasks, writeTasks)

	durP50 := percentileInt(turnDurs, 50)
	durP95 := percentileInt(turnDurs, 95)
	ttfaP50 := percentileInt(ttfas, 50)
	ttfaP95 := percentileInt(ttfas, 95)

	score := 100.0
	flags := []string{}
	reasons := []string{}

	if failureRate != nil {
		score -= min(40.0, *failureRate*150.0)
		if terminal >= 3 && *failureRate >= 0.15 {
			flags = append(flags, "high_failure_rate")
			reasons = append(reasons, fmt.Sprintf("%.1f%% task failure rate (%d/%d)", *failureRate*100, failed, terminal))
		}
	}
	if nonzeroExitRate != nil && withExit >= 3 && *nonzeroExitRate >= 0.20 {
		score -= min(15.0, *nonzeroExitRate*40.0)
		flags = append(flags, "high_nonzero_exit_rate")
		reasons = append(reasons, fmt.Sprintf("%.1f%% non-zero exit codes (%d/%d)", *nonzeroExitRate*100, nonzeroExit, withExit))
	}
	if delivRel != nil {
		bad := 1.0 - *delivRel
		score -= min(20.0, bad*100.0)
		if deliveryTotal >= 5 && bad >= 0.10 {
			flags = append(flags, "delivery_issues")
			reasons = append(reasons, fmt.Sprintf("%.1f%% failed/uncertain deliveries (%d failed, %d uncertain of %d)", bad*100, deliveryFailed, deliveryUncertain, deliveryTotal))
		}
	}
	if thrashRate != nil {
		score -= min(20.0, *thrashRate*80.0)
		if totalTurns >= 5 && *thrashRate >= 0.20 {
			flags = append(flags, "high_thrash")
			reasons = append(reasons, fmt.Sprintf("%.1f%% high-thrash turns (%d/%d)", *thrashRate*100, thrashTurns, totalTurns))
		}
	}
	if toolErrRate != nil {
		score -= min(15.0, *toolErrRate*60.0)
		if totalTools >= 10 && *toolErrRate >= 0.15 {
			flags = append(flags, "high_tool_errors")
			reasons = append(reasons, fmt.Sprintf("%.1f%% tool/error rate (%d errors)", *toolErrRate*100, totalToolErrors))
		}
	}
	if importErrRate != nil && totalTasks >= 3 && *importErrRate >= 0.10 {
		score -= min(10.0, *importErrRate*40.0)
		flags = append(flags, "high_import_errors")
		reasons = append(reasons, fmt.Sprintf("%.1f%% transcript import errors (%d/%d)", *importErrRate*100, importErrors, totalTasks))
	}
	if ttfaP50 != nil && len(ttfas) >= 3 {
		if *ttfaP50 >= 25_000 || (cohortTTFA != nil && *cohortTTFA > 0 && *ttfaP50 >= max(int64(10_000), int64(float64(*cohortTTFA)*1.8))) {
			score -= 10.0
			flags = append(flags, "slow_ttfa")
			p95v := *ttfaP50
			if ttfaP95 != nil {
				p95v = *ttfaP95
			}
			reasons = append(reasons, fmt.Sprintf("Slow time-to-first-activity: p50 %.1fs (p95 %.1fs)", float64(*ttfaP50)/1000.0, float64(p95v)/1000.0))
		}
	}
	if durP50 != nil && len(turnDurs) >= 3 {
		if *durP50 >= 300_000 || (cohortDur != nil && *cohortDur > 0 && *durP50 >= max(int64(60_000), int64(float64(*cohortDur)*1.8))) {
			score -= 10.0
			flags = append(flags, "slow_turns")
			p95v := *durP50
			if durP95 != nil {
				p95v = *durP95
			}
			reasons = append(reasons, fmt.Sprintf("Slow turns: p50 %.1fs (p95 %.1fs)", float64(*durP50)/1000.0, float64(p95v)/1000.0))
		}
	}
	if shipRate != nil && writeTasks >= 5 && *shipRate < 0.25 {
		score -= 8.0
		flags = append(flags, "low_ship_rate")
		reasons = append(reasons, fmt.Sprintf("Low commit/PR ship rate on write tasks: %.1f%% (%d/%d)", *shipRate*100, shippedTasks, writeTasks))
	}

	healthScore := max(0, min(100, int(math.Round(score))))
	avgToolsPerTurn := 0.0
	if totalTurns > 0 {
		avgToolsPerTurn = math.Round(float64(totalTools)/float64(totalTurns)*100) / 100
	}
	avgTurnsPerTask := 0.0
	if totalTasks > 0 {
		avgTurnsPerTask = math.Round(float64(totalTurns)/float64(totalTasks)*100) / 100
	}

	out := map[string]any{
		"score":   healthScore,
		"flags":   flags,
		"reasons": reasons,
		"tasks": map[string]any{
			"total":             totalTasks,
			"finished":          finished,
			"failed":            failed,
			"stopped":           stopped,
			"active":            active,
			"blocked":           blocked,
			"completion_rate":   fltPtrAny(completionRate),
			"failure_rate":      fltPtrAny(failureRate),
			"nonzero_exit_rate": fltPtrAny(nonzeroExitRate),
			"import_error_rate": fltPtrAny(importErrRate),
		},
		"turns": map[string]any{
			"total":           totalTurns,
			"completed":       completedTurns,
			"avg_per_task":    avgTurnsPerTask,
			"duration_avg_ms": intPtrAny(avgInt(turnDurs)),
			"duration_p50_ms": intPtrAny(durP50),
			"duration_p95_ms": intPtrAny(durP95),
			"ttfa_p50_ms":     intPtrAny(ttfaP50),
			"ttfa_p95_ms":     intPtrAny(ttfaP95),
		},
		"tools": map[string]any{
			"total":          totalTools,
			"avg_per_turn":   avgToolsPerTurn,
			"errors":         totalToolErrors,
			"error_rate":     fltPtrAny(toolErrRate),
			"thrash_turns":   thrashTurns,
			"thrash_rate":    fltPtrAny(thrashRate),
			"question_turns": questionTurns,
			"question_rate":  fltPtrAny(questionRate),
			"categories":     topCategories(cats, 10),
		},
		"delivery": map[string]any{
			"total":              deliveryTotal,
			"delivered":          deliveryOK,
			"failed":             deliveryFailed,
			"uncertain":          deliveryUncertain,
			"reliability_rate":   fltPtrAny(delivRel),
			"queue_wait_p50_ms":  intPtrAny(percentileInt(queueWaits, 50)),
			"queue_wait_p95_ms":  intPtrAny(percentileInt(queueWaits, 95)),
		},
		"shipping": map[string]any{
			"write_tasks":   writeTasks,
			"shipped_tasks": shippedTasks,
			"ship_rate":     fltPtrAny(shipRate),
		},
		"tokens": map[string]any{
			"tasks_with_usage": tasksWithTokens,
			"input":            tokIn,
			"output":           tokOut,
			"cache_read":       tokCache,
			"cache_hit_rate":   fltPtrAny(rateValInt64(tokCache, tokIn+tokCache)),
		},
	}
	for k, v := range keyFields {
		out[k] = v
	}
	return out
}

func worstTasks(taskRows []taskMetricRow, limit int) []map[string]any {
	type scoredTask struct {
		sev  float64
		item map[string]any
	}
	var scored []scoredTask
	for _, r := range taskRows {
		var reasons []string
		sev := 0.0
		if r.Status == "failed" {
			sev += 100.0
			reasons = append(reasons, "task failed")
		}
		if r.ExitCode != nil && *r.ExitCode != 0 {
			sev += 40.0
			reasons = append(reasons, fmt.Sprintf("exit code %d", *r.ExitCode))
		}
		if r.DeliveryFailed > 0 {
			sev += 30.0 * float64(r.DeliveryFailed)
			reasons = append(reasons, fmt.Sprintf("%d failed delivery", r.DeliveryFailed))
		}
		if r.DeliveryUncertain > 0 {
			sev += 15.0 * float64(r.DeliveryUncertain)
			reasons = append(reasons, fmt.Sprintf("%d uncertain delivery", r.DeliveryUncertain))
		}
		if r.ThrashTurns > 0 {
			sev += 25.0 * float64(r.ThrashTurns)
			reasons = append(reasons, fmt.Sprintf("%d thrash turn(s)", r.ThrashTurns))
		}
		if r.ToolErrors >= 2 {
			sev += 10.0 * float64(r.ToolErrors)
			reasons = append(reasons, fmt.Sprintf("%d tool/agent errors", r.ToolErrors))
		}
		if r.HasImportError {
			sev += 20.0
			reasons = append(reasons, "transcript import error")
		}
		if r.MaxTurnMS != nil && *r.MaxTurnMS >= 300_000 {
			sev += min(40.0, float64(*r.MaxTurnMS)/30_000.0)
			reasons = append(reasons, fmt.Sprintf("slowest turn %.1fs", float64(*r.MaxTurnMS)/1000.0))
		}
		if sev <= 0 {
			continue
		}
		item := formatTaskSummary(r)
		item["reasons"] = reasons
		scored = append(scored, scoredTask{sev: sev, item: item})
	}
	sort.Slice(scored, func(i, j int) bool {
		if scored[i].sev != scored[j].sev {
			return scored[i].sev > scored[j].sev
		}
		return strVal(scored[i].item["created_at"]) > strVal(scored[j].item["created_at"])
	})
	if len(scored) > limit {
		scored = scored[:limit]
	}
	out := make([]map[string]any, len(scored))
	for i := range scored {
		out[i] = scored[i].item
	}
	return out
}

func performanceLogPath() string {
	if override := strings.TrimSpace(os.Getenv("AGENT_HUB_PERFORMANCE_LOG")); override != "" {
		return override
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return "performance-log.jsonl"
	}
	return filepath.Join(home, ".local", "state", "agent-hub", "performance-log.jsonl")
}

func formatTaskSummary(r taskMetricRow) map[string]any {
	return map[string]any{
		"task_id":      r.TaskID,
		"title":        boundText(r.Title, 160),
		"agent":        r.Agent,
		"model":        strOrNil(r.Model),
		"project_id":   strOrNil(r.ProjectID),
		"status":       r.Status,
		"exit_code":    intPtrAny(r.ExitCode),
		"created_at":   r.CreatedAt,
		"turn_count":   r.TurnCount,
		"tool_calls":   r.ToolCalls,
		"tool_errors":  r.ToolErrors,
		"thrash_turns": r.ThrashTurns,
		"max_turn_ms":  intPtrAny(r.MaxTurnMS),
		"p50_ttfa_ms":  intPtrAny(r.P50TTFAMS),
		"error":        boundOpt(r.ErrorText, 240),
	}
}

func recentTasks(taskRows []taskMetricRow, limit int) []map[string]any {
	ordered := append([]taskMetricRow(nil), taskRows...)
	sort.SliceStable(ordered, func(i, j int) bool {
		return ordered[i].CreatedAt > ordered[j].CreatedAt
	})
	if len(ordered) > limit {
		ordered = ordered[:limit]
	}
	out := make([]map[string]any, len(ordered))
	for i, row := range ordered {
		out[i] = formatTaskSummary(row)
	}
	return out
}

func sortCards(cards []map[string]any) {
	sort.Slice(cards, func(i, j int) bool {
		si, sj := cards[i]["score"].(int), cards[j]["score"].(int)
		if si != sj {
			return si < sj
		}
		ti := cards[i]["tasks"].(map[string]any)["total"].(int)
		tj := cards[j]["tasks"].(map[string]any)["total"].(int)
		return ti > tj
	})
}

func topCategories(cats map[string]int, limit int) map[string]int {
	type kv struct {
		k string
		v int
	}
	pairs := make([]kv, 0, len(cats))
	for k, v := range cats {
		pairs = append(pairs, kv{k, v})
	}
	sort.Slice(pairs, func(i, j int) bool {
		if pairs[i].v != pairs[j].v {
			return pairs[i].v > pairs[j].v
		}
		return pairs[i].k < pairs[j].k
	})
	if len(pairs) > limit {
		pairs = pairs[:limit]
	}
	out := make(map[string]int, len(pairs))
	for _, p := range pairs {
		out[p.k] = p.v
	}
	return out
}

func percentileInt(vals []int64, pct float64) *int64 {
	if len(vals) == 0 {
		return nil
	}
	ordered := append([]int64(nil), vals...)
	sort.Slice(ordered, func(i, j int) bool { return ordered[i] < ordered[j] })
	if len(ordered) == 1 {
		v := ordered[0]
		return &v
	}
	rank := (pct / 100.0) * float64(len(ordered)-1)
	lo := int(math.Floor(rank))
	hi := int(math.Ceil(rank))
	if lo == hi {
		v := ordered[lo]
		return &v
	}
	weight := rank - float64(lo)
	v := int64(math.Round(float64(ordered[lo]) + float64(ordered[hi]-ordered[lo])*weight))
	return &v
}

func avgInt(vals []int64) *int64 {
	if len(vals) == 0 {
		return nil
	}
	var sum int64
	for _, v := range vals {
		sum += v
	}
	v := int64(math.Round(float64(sum) / float64(len(vals))))
	return &v
}

func rateVal(num, den int) *float64 {
	if den <= 0 {
		return nil
	}
	v := math.Round(float64(num)/float64(den)*10000) / 10000
	return &v
}

func rateValInt64(num, den int64) *float64 {
	if den <= 0 {
		return nil
	}
	v := math.Round(float64(num)/float64(den)*10000) / 10000
	return &v
}

func fltPtrAny(p *float64) any {
	if p == nil {
		return nil
	}
	return *p
}

func intPtrAny(p *int64) any {
	if p == nil {
		return nil
	}
	return *p
}

func boundOpt(p *string, limit int) any {
	if p == nil || *p == "" {
		return nil
	}
	return boundText(*p, limit)
}
