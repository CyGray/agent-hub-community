//go:build realbench

package tools

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"

	"agent-hub/internal/metrics"
	"agent-hub/internal/store"
)

func TestRealDBReadLatency(t *testing.T) {
	dir := os.Getenv("AGENT_HUB_REAL_BENCH_DIR")
	if dir == "" {
		t.Fatal("AGENT_HUB_REAL_BENCH_DIR must be set")
	}
	rootDir, _ := filepath.Abs(filepath.Join("..", "..", ".."))
	s := store.Open(store.Config{
		TasksDBPath:   filepath.Join(dir, "tasks.sqlite3"),
		MetricsDBPath: filepath.Join(dir, "metrics.sqlite3"),
	})
	defer s.Close()

	ex := NewExecutor(Config{RootDir: rootDir, HomeDir: dir, FileAccess: true}, s, &http.Client{}, metrics.New(), func() int64 { return 0 })
	ctx := context.Background()
	ident := Identity{UID: "bench", Email: "bench@example.com", Scopes: []string{"hub:read"}}

	convs, err := ex.CallTool(ctx, "list_conversations", map[string]any{"limit": 1}, ident)
	if err != nil {
		t.Fatal(err)
	}
	firstCID := ""
	if list, ok := convs["conversations"].([]map[string]any); ok && len(list) > 0 {
		firstCID, _ = list[0]["id"].(string)
	}
	if firstCID == "" {
		t.Fatal("expected at least one conversation in DB copy")
	}

	calls := []struct {
		name string
		args map[string]any
	}{
		{"list_projects", nil},
		{"list_conversations", map[string]any{"limit": 30}},
		{"get_hub_overview", nil},
		{"get_messages", map[string]any{"conversation_id": firstCID, "limit": 50}},
		{"get_agent_performance", map[string]any{"days": 7}},
	}
	for _, c := range calls {
		t0 := time.Now()
		if _, err := ex.CallTool(ctx, c.name, c.args, ident); err != nil {
			t.Fatalf("%s cold failed: %v", c.name, err)
		}
		cold := time.Since(t0)

		t1 := time.Now()
		for i := 0; i < 10; i++ {
			if _, err := ex.CallTool(ctx, c.name, c.args, ident); err != nil {
				t.Fatalf("%s warm failed: %v", c.name, err)
			}
		}
		avg := time.Since(t1) / 10
		t.Logf("%-24s cold=%8.3fms  warm_avg=%8.3fms", c.name, float64(cold.Microseconds())/1000.0, float64(avg.Microseconds())/1000.0)
		if avg >= 50*time.Millisecond {
			t.Fatalf("%s warm_avg=%v exceeded 50ms gate", c.name, avg)
		}
	}
}
