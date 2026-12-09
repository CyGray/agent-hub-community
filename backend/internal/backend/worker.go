// Package backend supervises the existing domain engine during the Go migration.
package backend

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"
)

const workerStartupTimeout = 3 * time.Minute

type Worker struct {
	Client *http.Client
	Proxy  http.Handler
	cmd    *exec.Cmd
	dir    string
	done   chan struct{}
	err    error
}

// Start gives each worker a private socket directory, never a second TCP port.
func Start(ctx context.Context, python, root string, output io.Writer) (*Worker, error) {
	if _, err := os.Stat(filepath.Join(root, "go_worker.py")); err != nil {
		return nil, fmt.Errorf("domain worker: %w", err)
	}
	dir, err := os.MkdirTemp("", "agent-hub-worker-")
	if err != nil {
		return nil, err
	}
	socket := filepath.Join(dir, "worker.sock")
	cmd := exec.Command(python, filepath.Join(root, "go_worker.py"), "--socket", socket)
	cmd.Dir, cmd.Stdout, cmd.Stderr = root, output, output
	// Keep independently managed task units alive; only the domain worker follows us.
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGTERM}
	if err := cmd.Start(); err != nil {
		os.RemoveAll(dir)
		return nil, fmt.Errorf("start domain worker: %w", err)
	}
	w := &Worker{cmd: cmd, dir: dir, done: make(chan struct{})}
	go func() {
		w.err = cmd.Wait()
		close(w.done)
	}()
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "unix", socket)
		},
		MaxIdleConns: 16, MaxIdleConnsPerHost: 16, MaxConnsPerHost: 32, IdleConnTimeout: 20 * time.Second,
		ResponseHeaderTimeout: 3 * time.Minute,
		DisableCompression:    true,
	}
	w.Client = &http.Client{Transport: transport}
	w.Proxy = &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.Out.URL.Scheme, r.Out.URL.Host = "http", "worker"
			r.Out.Host = r.In.Host
		},
		Transport: transport, FlushInterval: -1,
		ErrorHandler: func(rw http.ResponseWriter, r *http.Request, err error) {
			rw.Header().Set("Content-Type", "application/json; charset=utf-8")
			rw.WriteHeader(http.StatusBadGateway)
			io.WriteString(rw, `{"error":"Domain worker unavailable"}`)
		},
	}
	ready, cancel := context.WithTimeout(ctx, workerStartupTimeout)
	defer cancel()
	tick := time.NewTicker(25 * time.Millisecond)
	defer tick.Stop()
	for {
		conn, err := (&net.Dialer{}).DialContext(ready, "unix", socket)
		if err == nil {
			conn.Close()
			return w, nil
		}
		select {
		case <-w.done:
			w.Stop()
			return nil, fmt.Errorf("domain worker exited during startup: %v", w.err)
		case <-ready.Done():
			w.Stop()
			return nil, fmt.Errorf("domain worker not ready: %w", ready.Err())
		case <-tick.C:
		}
	}
}

func (w *Worker) Done() <-chan struct{} { return w.done }

func (w *Worker) Err() error {
	<-w.done
	if w.err == nil {
		return errors.New("domain worker exited unexpectedly")
	}
	return w.err
}

func (w *Worker) Stop() {
	w.Client.CloseIdleConnections()
	select {
	case <-w.done:
	default:
		w.cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-w.done:
		case <-time.After(5 * time.Second):
			w.cmd.Process.Kill()
			<-w.done
		}
	}
	os.RemoveAll(w.dir)
}
