package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"

	"agent-hub/internal/conversations"
	"agent-hub/internal/metrics"
)

func serveHealth(w http.ResponseWriter, r *http.Request, client *http.Client, streams int64) {
	serveHealthWithState(w, r, client, streams, nil, nil)
}

func serveHealthWithState(
	w http.ResponseWriter,
	r *http.Request,
	client *http.Client,
	streams int64,
	coord *conversations.Coordinator,
	rollup *metrics.RollupWorker,
) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	req := r.Clone(ctx)
	req.RequestURI = ""
	req.URL.Scheme, req.URL.Host, req.URL.Path = "http", "worker", "/internal/health"
	req.Host = "worker"
	req.Header.Del("Accept-Encoding")
	resp, err := client.Do(req)
	if err != nil {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"Domain worker unavailable"}`)
		return
	}
	defer resp.Body.Close()
	var payload map[string]any
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusServiceUnavailable {
		w.WriteHeader(resp.StatusCode)
		io.Copy(w, io.LimitReader(resp.Body, 1<<20))
		return
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&payload); err != nil || payload == nil {
		w.WriteHeader(http.StatusBadGateway)
		io.WriteString(w, `{"error":"Invalid domain health response"}`)
		return
	}
	payload["live_streams"], payload["stream_cap"] = streams, nil
	payload["runtime"], payload["domain_runtime"] = "go", "python"

	statusCode := resp.StatusCode
	if coord != nil {
		dispatcherAlive := coord.DispatcherAlive()
		dbReady, _ := payload["database_ready"].(bool)
		ready := dbReady && dispatcherAlive
		payload["queue_dispatcher_alive"] = dispatcherAlive
		payload["queue_dispatcher_ready"] = dispatcherAlive
		payload["queue_dispatcher_runtime"] = "go"
		payload["go_state"] = true
		payload["ready"] = ready
		payload["ok"] = ready
		if ready {
			payload["status"] = "ready"
			statusCode = http.StatusOK
		} else {
			payload["status"] = "not_ready"
			statusCode = http.StatusServiceUnavailable
		}
		if rollup != nil {
			payload["metrics_rollup_running"] = rollup.Status().Running
		}
	}
	if statusCode != http.StatusOK {
		w.WriteHeader(statusCode)
	}
	json.NewEncoder(w).Encode(payload)
}
