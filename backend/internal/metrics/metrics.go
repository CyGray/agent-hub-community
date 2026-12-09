package metrics

import (
	"bufio"
	"math"
	"net"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	ringCapacity  = 256
	maxRoutes     = 64
	slowThreshold = 500 * time.Millisecond
)

type routeBucket struct {
	route     string
	requests  int64
	errors4xx int64
	errors5xx int64
	slowCount int64
	maxMs     float64
	sumMs     float64
	samples   [ringCapacity]float64
	count     int
	cursor    int
}

type RouteStats struct {
	Route     string  `json:"route"`
	Requests  int64   `json:"requests"`
	Errors4xx int64   `json:"errors_4xx"`
	Errors5xx int64   `json:"errors_5xx"`
	SlowCount int64   `json:"slow_500ms"`
	AvgMs     float64 `json:"avg_ms"`
	P50Ms     float64 `json:"p50_ms"`
	P95Ms     float64 `json:"p95_ms"`
	MaxMs     float64 `json:"max_ms"`
}

type Snapshot struct {
	StartedAt     string       `json:"started_at"`
	UptimeSeconds int64        `json:"uptime_seconds"`
	TotalRequests int64        `json:"total_requests"`
	Errors4xx     int64        `json:"errors_4xx"`
	Errors5xx     int64        `json:"errors_5xx"`
	LiveStreams   int64        `json:"live_streams"`
	StreamsOpened int64        `json:"streams_opened"`
	Routes        []RouteStats `json:"routes"`
}

type Recorder struct {
	mu            sync.Mutex
	startedAt     time.Time
	totalRequests int64
	errors4xx     int64
	errors5xx     int64
	streamsOpened int64
	routes        map[string]*routeBucket
}

func New() *Recorder {
	return &Recorder{
		startedAt: time.Now().UTC(),
		routes:    make(map[string]*routeBucket),
	}
}

// NormalizeRoute collapses dynamic IDs so route cardinality remains bounded.
func NormalizeRoute(method, path string) string {
	trimmed := strings.Trim(path, "/")
	if trimmed == "" {
		return method + " /"
	}
	parts := strings.Split(trimmed, "/")
	if len(parts) >= 3 && parts[0] == "api" {
		switch parts[1] {
		case "conversations", "tasks", "projects":
			parts[2] = ":id"
			if len(parts) >= 5 && parts[3] == "queue" {
				parts[4] = ":item"
			}
		case "uploads":
			if len(parts) >= 3 {
				parts[2] = ":project"
			}
			if len(parts) >= 4 {
				parts[3] = ":file"
			}
		case "dev":
			if len(parts) >= 3 {
				parts[2] = ":id"
			}
		case "performance":
			if len(parts) >= 4 && parts[2] == "tasks" {
				parts[3] = ":id"
			}
		}
	}
	return method + " /" + strings.Join(parts, "/")
}

func (r *Recorder) RecordStreamOpen() {
	r.mu.Lock()
	r.streamsOpened++
	r.mu.Unlock()
}

func (r *Recorder) Record(method, path string, status int, dur time.Duration) {
	route := NormalizeRoute(method, path)
	ms := float64(dur.Microseconds()) / 1000.0
	if ms < 0 {
		ms = 0
	}

	r.mu.Lock()
	defer r.mu.Unlock()

	r.totalRequests++
	if status >= 400 && status < 500 {
		r.errors4xx++
	} else if status >= 500 {
		r.errors5xx++
	}

	bucket := r.routes[route]
	if bucket == nil {
		if len(r.routes) >= maxRoutes {
			route = method + " /api/*"
			bucket = r.routes[route]
		}
		if bucket == nil {
			bucket = &routeBucket{route: route}
			r.routes[route] = bucket
		}
	}
	bucket.requests++
	if status >= 400 && status < 500 {
		bucket.errors4xx++
	} else if status >= 500 {
		bucket.errors5xx++
	}
	if dur >= slowThreshold {
		bucket.slowCount++
	}
	bucket.sumMs += ms
	if ms > bucket.maxMs {
		bucket.maxMs = ms
	}
	bucket.samples[bucket.cursor] = ms
	bucket.cursor = (bucket.cursor + 1) % ringCapacity
	if bucket.count < ringCapacity {
		bucket.count++
	}
}

func (r *Recorder) Snapshot(liveStreams int64) Snapshot {
	r.mu.Lock()
	defer r.mu.Unlock()

	routes := make([]RouteStats, 0, len(r.routes))
	for _, b := range r.routes {
		vals := make([]float64, b.count)
		copy(vals, b.samples[:b.count])
		sort.Float64s(vals)
		avg := 0.0
		if b.requests > 0 {
			avg = round1(b.sumMs / float64(b.requests))
		}
		routes = append(routes, RouteStats{
			Route:     b.route,
			Requests:  b.requests,
			Errors4xx: b.errors4xx,
			Errors5xx: b.errors5xx,
			SlowCount: b.slowCount,
			AvgMs:     avg,
			P50Ms:     round1(percentile(vals, 50)),
			P95Ms:     round1(percentile(vals, 95)),
			MaxMs:     round1(b.maxMs),
		})
	}
	sort.Slice(routes, func(i, j int) bool {
		if routes[i].P95Ms != routes[j].P95Ms {
			return routes[i].P95Ms > routes[j].P95Ms
		}
		return routes[i].Requests > routes[j].Requests
	})

	return Snapshot{
		StartedAt:     r.startedAt.Format(time.RFC3339),
		UptimeSeconds: int64(time.Since(r.startedAt).Seconds()),
		TotalRequests: r.totalRequests,
		Errors4xx:     r.errors4xx,
		Errors5xx:     r.errors5xx,
		LiveStreams:   liveStreams,
		StreamsOpened: r.streamsOpened,
		Routes:        routes,
	}
}

func percentile(sorted []float64, pct float64) float64 {
	if len(sorted) == 0 {
		return 0
	}
	if len(sorted) == 1 {
		return sorted[0]
	}
	rank := (pct / 100.0) * float64(len(sorted)-1)
	lo := int(math.Floor(rank))
	hi := int(math.Ceil(rank))
	if lo == hi {
		return sorted[lo]
	}
	return sorted[lo] + (sorted[hi]-sorted[lo])*(rank-float64(lo))
}

func round1(v float64) float64 {
	return math.Round(v*10.0) / 10.0
}

type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(p []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(p)
}

func (w *statusWriter) Flush() {
	if flusher, ok := w.ResponseWriter.(http.Flusher); ok {
		flusher.Flush()
	}
}

func (w *statusWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	if hijacker, ok := w.ResponseWriter.(http.Hijacker); ok {
		return hijacker.Hijack()
	}
	return nil, nil, http.ErrNotSupported
}

func (w *statusWriter) Unwrap() http.ResponseWriter {
	return w.ResponseWriter
}

// Wrap instruments non-streaming HTTP requests while leaving streaming handlers untouched.
func (r *Recorder) Wrap(next http.Handler, isStream func(*http.Request) bool) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if isStream != nil && isStream(req) {
			r.RecordStreamOpen()
			next.ServeHTTP(w, req)
			return
		}
		start := time.Now()
		sw := &statusWriter{ResponseWriter: w}
		next.ServeHTTP(sw, req)
		status := sw.status
		if status == 0 {
			status = http.StatusOK
		}
		r.Record(req.Method, req.URL.Path, status, time.Since(start))
	})
}
