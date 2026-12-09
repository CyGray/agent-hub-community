package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

func isTruthyQueryParam(val string) bool {
	switch strings.ToLower(strings.TrimSpace(val)) {
	case "1", "true", "yes":
		return true
	default:
		return false
	}
}

func servePerformanceDirect(
	w http.ResponseWriter,
	r *http.Request,
	roStore *store.Store,
	rollup *metrics.RollupWorker,
	workerClient *http.Client,
	rec *metrics.Recorder,
	streams int64,
) {
	if roStore == nil {
		servePerformance(w, r, workerClient, rec, streams)
		return
	}
	q := r.URL.Query()
	if q.Get("source") != "" || q.Get("status") != "" || q.Get("sort") != "" || q.Get("include_turns") != "" || q.Get("rebuild") != "" {
		servePerformance(w, r, workerClient, rec, streams)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	rawDays := strings.ToLower(strings.TrimSpace(q.Get("days")))
	var daysPtr *int
	if rawDays == "" {
		d := 7
		daysPtr = &d
	} else if rawDays != "all" && rawDays != "0" && rawDays != "none" {
		d, err := strconv.Atoi(rawDays)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			_ = json.NewEncoder(w).Encode(map[string]string{"error": "days must be an integer or 'all'"})
			return
		}
		if d < 1 || d > 365 {
			w.WriteHeader(http.StatusBadRequest)
			_ = json.NewEncoder(w).Encode(map[string]string{"error": "days must be between 1 and 365"})
			return
		}
		daysPtr = &d
	}

	limit := 10
	if rawLimit := strings.TrimSpace(q.Get("limit")); rawLimit != "" {
		v, err := strconv.Atoi(rawLimit)
		if err != nil {
			w.WriteHeader(http.StatusBadRequest)
			_ = json.NewEncoder(w).Encode(map[string]string{"error": "limit must be an integer"})
			return
		}
		limit = v
	}

	forceSync := isTruthyQueryParam(q.Get("force_sync")) || isTruthyQueryParam(q.Get("refresh"))
	var forcedRes *metrics.RollupResult
	if forceSync && rollup != nil {
		res, err := rollup.SyncOnce(r.Context())
		if err != nil {
			w.WriteHeader(http.StatusInternalServerError)
			_ = json.NewEncoder(w).Encode(map[string]string{"error": "metrics rollup failed: " + err.Error()})
			return
		}
		forcedRes = &res
	}

	var httpSnap *metrics.Snapshot
	if rec != nil {
		snap := rec.Snapshot(streams)
		httpSnap = &snap
	}
	payload, err := roStore.GetPerformance(r.Context(), store.PerfOpts{
		Days:      daysPtr,
		Agent:     q.Get("agent"),
		Model:     q.Get("model"),
		ProjectID: q.Get("project_id"),
		Limit:     limit,
	}, httpSnap)
	if err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		_ = json.NewEncoder(w).Encode(map[string]string{"error": err.Error()})
		return
	}

	if rollup != nil {
		st := rollup.Status()
		syncObj := map[string]any{
			"background":          true,
			"background_running":  st.Running,
			"interval_secs":       st.IntervalSecs,
			"last_sync_at":        st.LastSyncAt,
			"source_max_event_id": st.SourceMaxEventID,
			"skipped":             !forceSync,
		}
		if forcedRes != nil {
			syncObj["synced"] = forcedRes.Synced
			syncObj["removed"] = forcedRes.Removed
			syncObj["elapsed_ms"] = forcedRes.ElapsedMS
			syncObj["source_max_event_id"] = forcedRes.SourceMaxEventID
		}
		if st.LastError != "" {
			syncObj["last_error"] = st.LastError
		}
		payload["sync"] = syncObj
	}
	_ = json.NewEncoder(w).Encode(payload)
}

func servePerformance(w http.ResponseWriter, r *http.Request, client *http.Client, rec *metrics.Recorder, streams int64) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	timeout := 5 * time.Second
	q := r.URL.Query()
	if isTruthyQueryParam(q.Get("force_sync")) || isTruthyQueryParam(q.Get("refresh")) {
		timeout = 30 * time.Second
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	req := r.Clone(ctx)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host, req.URL.Path = "http", "worker", "/api/performance"
	req.Host = "worker"
	req.Header.Del("Accept-Encoding")
	resp, err := client.Do(req)
	if err != nil {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"Domain worker unavailable"}`)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		w.WriteHeader(resp.StatusCode)
		io.Copy(w, io.LimitReader(resp.Body, 1<<20))
		return
	}
	var payload map[string]any
	if err := json.NewDecoder(io.LimitReader(resp.Body, 8<<20)).Decode(&payload); err != nil || payload == nil {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"Invalid domain performance response"}`)
		return
	}
	if rec != nil {
		payload["http"] = rec.Snapshot(streams)
	}
	json.NewEncoder(w).Encode(payload)
}
