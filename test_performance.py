import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

HARNESS_ROOT = (Path(__file__).resolve().parent / "agent-harness")
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

import conversations
import harness
import performance
import server


def _seed_task(
    task_id: str,
    *,
    agent: str = "codex",
    model: str | None = "gpt-6.1-sol",
    project_id: str = "proj-1",
    status: str = "finished",
    exit_code: int | None = 0,
    read_only: int = 0,
    created_at: str = "2026-11-19T12:00:00Z",
    started_at: str = "2026-11-19T12:00:01Z",
    finished_at: str | None = "2026-11-19T12:01:00Z",
    base_commit_sha: str | None = "aaa111",
    commit_sha: str | None = "bbb222",
    pr_url: str | None = None,
    error: str | None = None,
    import_error: str | None = None,
    title: str | None = None,
    prompt: str | None = None,
) -> None:
    with harness.db() as db:
        db.execute(
            "INSERT OR IGNORE INTO projects(id, name, path, default_branch, created_at) VALUES (?,?,?,?,?)",
            (project_id, f"Project {project_id}", f"/tmp/{project_id}", "main", created_at),
        )
        db.execute(
            """
            INSERT INTO tasks(
                id, project_id, project_path, agent, native_session_id, prompt,
                created_at, started_at, finished_at, status, exit_code,
                log_path, base_commit_sha, commit_sha, pr_url, read_only,
                model, permission_mode, error
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                task_id, project_id, "/tmp/demo", agent, None, prompt if prompt is not None else f"Task {task_id}",
                created_at, started_at, finished_at, status, exit_code,
                f"/tmp/{task_id}.log", base_commit_sha, commit_sha, pr_url, read_only,
                model, "yolo", error,
            ),
        )
        db.execute(
            """
            INSERT INTO conversation_meta(task_id, title, last_activity_at, import_error, native_activity)
            VALUES (?,?,?,?,?)
            """,
            (task_id, title or f"Title {task_id}", finished_at or started_at, import_error, "idle"),
        )


def _add_event(task_id: str, created_at: str, stream: str, payload) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    with harness.db() as db:
        db.execute(
            "INSERT INTO events(task_id, created_at, stream, text) VALUES (?,?,?,?)",
            (task_id, created_at, stream, text),
        )


class PerformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_db_path = harness.DB_PATH
        self.old_metrics_env = os.environ.get("AGENT_HUB_METRICS_DB")
        self.old_log_env = os.environ.get("AGENT_HUB_PERFORMANCE_LOG")
        harness.DB_PATH = Path(self.tmp.name) / "tasks.sqlite3"
        os.environ["AGENT_HUB_METRICS_DB"] = str(Path(self.tmp.name) / "metrics.sqlite3")
        os.environ["AGENT_HUB_PERFORMANCE_LOG"] = str(Path(self.tmp.name) / "performance-log.jsonl")
        performance.reset_cache()
        conversations.init()

    def tearDown(self) -> None:
        performance.stop_background_sync(timeout=2.0)
        harness.DB_PATH = self.old_db_path
        if self.old_metrics_env is None:
            os.environ.pop("AGENT_HUB_METRICS_DB", None)
        else:
            os.environ["AGENT_HUB_METRICS_DB"] = self.old_metrics_env
        if self.old_log_env is None:
            os.environ.pop("AGENT_HUB_PERFORMANCE_LOG", None)
        else:
            os.environ["AGENT_HUB_PERFORMANCE_LOG"] = self.old_log_env
        performance.reset_cache()

    def test_extract_record_usage_across_agents(self) -> None:
        agy = performance.extract_record_usage(
            "agy",
            {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 400},
        )
        self.assertEqual(agy, {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 400, "model": "gemini-4-neon-high", "cumulative": False})

        claude = performance.extract_record_usage(
            "claude",
            {"type": "assistant", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 500, "cache_creation_input_tokens": 100, "output_tokens": 250, "cache_read_input_tokens": 800}}},
        )
        self.assertEqual(claude["input_tokens"], 600)
        self.assertEqual(claude["output_tokens"], 250)
        self.assertEqual(claude["cache_read_tokens"], 800)
        self.assertEqual(claude["model"], "claude-opus-5-5")

        codex = performance.extract_record_usage(
            "codex",
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5000, "cached_input_tokens": 2000, "output_tokens": 700}}}},
        )
        self.assertTrue(codex["cumulative"])
        self.assertEqual(codex["input_tokens"], 5000)
        self.assertEqual(codex["cache_read_tokens"], 2000)

        cmd = performance.extract_record_usage(
            "cmd",
            {"message": {"model": "deepseek/v4", "usage": {"prompt_tokens": 900, "completion_tokens": 150, "cached_tokens": 100}}},
        )
        self.assertEqual(cmd["input_tokens"], 900)
        self.assertEqual(cmd["output_tokens"], 150)
        self.assertEqual(cmd["cache_read_tokens"], 100)

    def test_turn_metrics_dedup_ttfa_thrash_and_delivery(self) -> None:
        _seed_task("t-thrash", agent="cmd", model="deepseek/v4", status="failed", exit_code=1, commit_sha="aaa111", error="boom")
        # Paired input + native user echo within 3s should count as 1 turn
        _add_event("t-thrash", "2026-11-19T12:00:00Z", "input", "Fix the bug")
        _add_event("t-thrash", "2026-11-19T12:00:02Z", "native", {"role": "user", "text": "Fix the bug"})
        # 4 consecutive identical Search calls -> thrash! Plus 2 errors
        for idx, sec in enumerate((10, 15, 20, 25)):
            _add_event(
                "t-thrash",
                f"2026-11-19T12:00:{sec:02d}Z",
                "native",
                {"role": "activity", "activity": {"category": "Search", "tool": "rg", "status": "error" if idx < 2 else "ok"}},
            )
        _add_event("t-thrash", "2026-11-19T12:00:40Z", "system", "Process exited with code 1; status=failed")
        with harness.db() as db:
            db.execute(
                "INSERT INTO conversation_requests(id, fingerprint, task_id, status, created_at, delivered_at) VALUES (?,?,?,?,?,?)",
                ("req-1", "fp-1", "t-thrash", "delivered", "2026-11-19T12:00:00Z", "2026-11-19T12:00:03Z"),
            )
            db.execute(
                "INSERT INTO conversation_requests(id, fingerprint, task_id, status, created_at, delivered_at) VALUES (?,?,?,?,?,?)",
                ("req-2", "fp-2", "t-thrash", "uncertain", "2026-11-19T12:00:30Z", "2026-11-19T12:00:35Z"),
            )

        performance.record_transcript_usage("t-thrash", "cmd", input_tokens=1500, output_tokens=200, cache_read_tokens=500)
        snap = performance.snapshot(days=None, refresh=True)

        self.assertEqual(snap["summary"]["tasks"]["total"], 1)
        self.assertEqual(snap["summary"]["tasks"]["failed"], 1)
        self.assertEqual(snap["summary"]["turns"]["total"], 1)
        self.assertEqual(snap["summary"]["turns"]["ttfa_p50_ms"], 10_000)
        self.assertEqual(snap["summary"]["turns"]["duration_p50_ms"], 40_000)
        self.assertEqual(snap["summary"]["tools"]["total"], 4)
        self.assertEqual(snap["summary"]["tools"]["thrash_turns"], 1)
        self.assertEqual(snap["summary"]["tools"]["errors"], 3)
        self.assertEqual(snap["queue_health"]["total"], 2)
        self.assertEqual(snap["queue_health"]["uncertain"], 1)
        self.assertEqual(snap["queue_health"]["queue_wait_p50_ms"], 4_000)
        self.assertEqual(snap["summary"]["tokens"]["input"], 1500)
        self.assertEqual(snap["summary"]["tokens"]["cache_read"], 500)
        self.assertEqual(len(snap["worst_tasks"]), 1)
        self.assertEqual(snap["worst_tasks"][0]["task_id"], "t-thrash")

    def test_underperformer_ranking_identifies_weak_agent(self) -> None:
        # Healthy agent: codex (4 fast, shipped, clean tasks)
        for i in range(4):
            tid = f"good-{i}"
            _seed_task(tid, agent="codex", model="gpt-6.1-sol", status="finished", exit_code=0, read_only=0, commit_sha=f"sha-{i}")
            _add_event(tid, "2026-11-19T12:00:00Z", "input", "Do work")
            _add_event(tid, "2026-11-19T12:00:02Z", "native", {"role": "activity", "activity": {"category": "Edit", "tool": "edit_file"}})
            _add_event(tid, "2026-11-19T12:00:15Z", "native", {"role": "assistant", "text": "Done"})

        # Underperforming agent: agy (3 failed out of 4, slow TTFA, thrash, no commits)
        for i in range(4):
            tid = f"bad-{i}"
            failed = i < 3
            _seed_task(
                tid,
                agent="agy",
                model="gemini-slow",
                status="failed" if failed else "finished",
                exit_code=3 if failed else 0,
                read_only=0,
                commit_sha="aaa111",
                error="executor crash" if failed else None,
            )
            _add_event(tid, "2026-11-19T12:00:00Z", "input", "Do work")
            for k in range(5):
                _add_event(
                    tid,
                    f"2026-11-19T12:00:{35 + k:02d}Z",
                    "native",
                    {"role": "activity", "activity": {"category": "Command", "tool": "bash", "status": "error"}},
                )
            if not failed:
                _add_event(tid, "2026-11-19T12:01:30Z", "native", {"role": "assistant", "text": "Finished"})

        snap = performance.snapshot(days=None, refresh=True)
        agents = {card["agent"]: card for card in snap["agents"]}
        self.assertGreater(agents["codex"]["score"], agents["agy"]["score"])
        self.assertIn("high_failure_rate", agents["agy"]["flags"])
        self.assertIn("slow_ttfa", agents["agy"]["flags"])
        self.assertEqual(agents["codex"]["flags"], [])
        self.assertTrue(any(u["agent"] == "agy" and u["scope"] == "agent" for u in snap["underperformers"]))
        self.assertTrue(any(u["agent"] == "agy" and u["model"] == "gemini-slow" for u in snap["underperformers"]))

        # Incremental sync without changes skips recomputation
        second = performance.sync(force=True)
        self.assertEqual(second["synced"], 0)

    def test_http_endpoint_filters_and_validation(self) -> None:
        _seed_task("http-1", agent="claude", model="opus", project_id="p-alpha", status="finished")
        _seed_task("http-2", agent="codex", model="gpt-6.1-sol", project_id="p-beta", status="failed", exit_code=1)

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance?days=all&agent=codex&refresh=1", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body["summary"]["tasks"]["total"], 1)
        self.assertEqual(body["agents"][0]["agent"], "codex")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance?days=999", timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance/tasks?days=all&sort=recent", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            tasks_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(tasks_body["total"], 2)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance/tasks/http-1", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            detail = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(detail["task_id"], "http-1")
        self.assertIn("turns", detail)

        with self.assertRaises(urllib.error.HTTPError) as ctx404:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance/tasks/does-not-exist", timeout=5)
        self.assertEqual(ctx404.exception.code, 404)

    def test_cmd_camelcase_codex_and_claude_dedup_telemetry(self) -> None:
        cmd_tel = performance.extract_record_telemetry(
            "cmd",
            {
                "type": "message",
                "id": "m-1",
                "model": "deepseek/deepseek-v4.1-flash",
                "effort": "high",
                "usage": {
                    "inputTokens": 24100,
                    "outputTokens": 75,
                    "cacheReadTokens": 13312,
                    "cacheWriteTokens": 200,
                    "costUsd": 0.00166,
                },
                "message": {"role": "assistant", "meta": {"messageId": "msg-uuid-1"}},
            },
        )
        assert cmd_tel is not None
        self.assertEqual(cmd_tel["input_tokens"], 24100)
        self.assertEqual(cmd_tel["output_tokens"], 75)
        self.assertEqual(cmd_tel["cache_read_tokens"], 13312)
        self.assertEqual(cmd_tel["cache_write_tokens"], 200)
        self.assertAlmostEqual(cmd_tel["cost_usd"], 0.00166)
        self.assertEqual(cmd_tel["model"], "deepseek/deepseek-v4.1-flash")
        self.assertEqual(cmd_tel["effort"], "high")

        # Claude transcript with duplicate streaming message.id + thinkingDurationMs
        claude_path = Path(self.tmp.name) / "claude-session.jsonl"
        claude_lines = [
            {"type": "attachment", "attachment": {"type": "model", "identity": {"modelId": "claude-opus-5-5"}}, "timestamp": "2026-11-22T10:00:01Z"},
            {"type": "assistant", "timestamp": "2026-11-22T10:00:05Z", "effort": "high", "thinkingDurationMs": 1200, "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 1000, "output_tokens": 40, "output_tokens_details": {"thinking_tokens": 25}, "service_tier": "standard"}}},
            {"type": "assistant", "timestamp": "2026-11-22T10:00:07Z", "effort": "high", "thinkingDurationMs": 1200, "message": {"id": "msg_1", "model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 1000, "output_tokens": 120, "output_tokens_details": {"thinking_tokens": 60}, "service_tier": "standard"}}},
        ]
        claude_path.write_text("\n".join(json.dumps(x) for x in claude_lines) + "\n", encoding="utf-8")

        _seed_task(
            "t-claude-dedup",
            agent="claude",
            model="opus",
            prompt="<PROJECT_RADAR>secret-context</PROJECT_RADAR>\n<USER_REQUEST>Check auth sk-1234567890abcdef</USER_REQUEST>",
            created_at="2026-11-22T10:00:00Z",
            started_at="2026-11-22T10:00:01Z",
            finished_at="2026-11-22T10:00:15Z",
        )
        with harness.db() as db:
            db.execute("UPDATE conversation_meta SET native_path=? WHERE task_id=?", (str(claude_path), "t-claude-dedup"))
        _add_event("t-claude-dedup", "2026-11-22T10:00:00Z", "input", "<PROJECT_RADAR>secret-context</PROJECT_RADAR>\n<USER_REQUEST>Check auth sk-1234567890abcdef</USER_REQUEST>")
        _add_event("t-claude-dedup", "2026-11-22T10:00:04Z", "native", {"role": "activity", "activity": {"category": "Read", "tool": "read_file"}})
        _add_event("t-claude-dedup", "2026-11-22T10:00:12Z", "native", {"role": "assistant", "text": "Auth looks good."})

        # Codex transcript with turn_context + token_usage_record + redundant cumulative token_count
        codex_path = Path(self.tmp.name) / "codex-session.jsonl"
        codex_lines = [
            {"type": "turn_context", "timestamp": "2026-11-22T11:00:01Z", "payload": {"model": "gpt-6.1-sol", "effort": "xhigh"}},
            {"type": "token_usage_record", "timestamp": "2026-11-22T11:00:08Z", "payload": {"response_id": "r-1", "usage": {"input_tokens": 3000, "cached_input_tokens": 2000, "output_tokens": 150, "reasoning_output_tokens": 45}}},
            {"type": "event_msg", "timestamp": "2026-11-22T11:00:09Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 3000, "cached_input_tokens": 2000, "output_tokens": 150, "reasoning_output_tokens": 45}}}},
        ]
        codex_path.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n", encoding="utf-8")
        _seed_task("t-codex-rec", agent="codex", model=None, created_at="2026-11-22T11:00:00Z", started_at="2026-11-22T11:00:01Z", finished_at="2026-11-22T11:00:15Z")
        with harness.db() as db:
            db.execute("UPDATE conversation_meta SET native_path=? WHERE task_id=?", (str(codex_path), "t-codex-rec"))
        _add_event("t-codex-rec", "2026-11-22T11:00:01Z", "input", "Inspect metrics")
        _add_event("t-codex-rec", "2026-11-22T11:00:12Z", "native", {"role": "assistant", "text": "Inspected."})

        snap = performance.snapshot(days=None, refresh=True, include_turns=True)
        claude_detail = performance.task_detail("t-claude-dedup")
        assert claude_detail is not None
        # Unified model ID & deduplicated output tokens (120, not 40+120=160)
        self.assertEqual(claude_detail["model"], "claude-opus-5-5")
        self.assertEqual(claude_detail["requested_model"], "opus")
        self.assertEqual(claude_detail["reported_model"], "claude-opus-5-5")
        self.assertEqual(claude_detail["reasoning_effort"], "high")
        self.assertEqual(claude_detail["tokens"]["output"], 120)
        self.assertEqual(claude_detail["tokens"]["input"], 510)
        self.assertEqual(claude_detail["tokens"]["cache_read"], 1000)
        self.assertEqual(claude_detail["tokens"]["reasoning"], 60)
        self.assertEqual(claude_detail["llm_calls"], 1)
        self.assertEqual(claude_detail["thinking_duration_ms"], 1200)
        self.assertIn("Check auth", claude_detail["initial_prompt"])
        self.assertNotIn("secret-context", claude_detail["initial_prompt"])
        self.assertNotIn("sk-1234567890abcdef", claude_detail["initial_prompt"])
        self.assertEqual(claude_detail["turns"][0]["assistant_summary"], "Auth looks good.")
        self.assertEqual(claude_detail["turns"][0]["tools"], {"read_file": 1})

        codex_detail = performance.task_detail("t-codex-rec")
        assert codex_detail is not None
        self.assertEqual(codex_detail["model"], "gpt-6.1-sol")
        self.assertEqual(codex_detail["reasoning_effort"], "xhigh")
        self.assertEqual(codex_detail["tokens"]["input"], 3000)
        self.assertEqual(codex_detail["tokens"]["output"], 150)
        self.assertEqual(codex_detail["tokens"]["reasoning"], 45)
        self.assertEqual(codex_detail["llm_calls"], 1)

        # Incremental append to Claude transcript updates only delta without double-counting
        with claude_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-11-22T10:02:10Z", "message": {"id": "msg_2", "model": "claude-opus-5-5", "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 500, "output_tokens": 80}}}) + "\n")
        _add_event("t-claude-dedup", "2026-11-22T10:02:00Z", "input", "Follow-up after finished_at")
        _add_event("t-claude-dedup", "2026-11-22T10:02:12Z", "native", {"role": "assistant", "text": "Follow-up complete."})

        res2 = performance.sync(force=True)
        self.assertGreaterEqual(res2["synced"], 1)
        claude_after = performance.task_detail("t-claude-dedup")
        assert claude_after is not None
        self.assertEqual(claude_after["turn_count"], 2)
        self.assertEqual(claude_after["tokens"]["output"], 200)
        self.assertEqual(claude_after["llm_calls"], 2)
        # Follow-up turn occurred ~132s after start, well past finished_at (15s) -> wall_duration_ms reflects real span
        self.assertGreaterEqual(claude_after["wall_duration_ms"], claude_after["active_duration_ms"])
        self.assertGreaterEqual(claude_after["wall_duration_ms"], 120_000)
        self.assertEqual(claude_after["turns"][0]["tokens"]["output"], 120)
        self.assertEqual(claude_after["turns"][1]["tokens"]["output"], 80)

        # Secondary model on trailing turn must not override dominant task model
        with claude_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-11-22T10:03:05Z", "message": {"id": "msg_3", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 3, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 100, "output_tokens": 25}}}) + "\n")
        _add_event("t-claude-dedup", "2026-11-22T10:03:00Z", "input", "Quick sonnet check")
        _add_event("t-claude-dedup", "2026-11-22T10:03:06Z", "native", {"role": "assistant", "text": "Checked."})
        performance.sync(force=True)
        claude_multi = performance.task_detail("t-claude-dedup")
        assert claude_multi is not None
        self.assertEqual(claude_multi["model"], "claude-opus-5-5")
        self.assertEqual(claude_multi["models_used"], {"claude-opus-5-5": 2, "claude-sonnet-5-5": 1})
        self.assertEqual(claude_multi["turns"][2]["model"], "claude-sonnet-5-5")

        # Performance JSONL log recorded and redacted
        log_file = performance.log_path()
        self.assertTrue(log_file.exists())
        log_text = log_file.read_text(encoding="utf-8")
        self.assertIn("t-claude-dedup", log_text)
        self.assertNotIn("sk-1234567890abcdef", log_text)
        self.assertIn("duration_p50_ms", snap["summary"]["tasks"])
        self.assertEqual(performance.normalize_model_id("agy", "Gemini 4 Neon (XHigh)"), "gemini-4-neon-xhigh")
    def test_snapshot_and_http_do_not_block_on_sync(self) -> None:
        _seed_task("nb-1", agent="codex", model="gpt-6.1-sol", project_id="p-alpha", status="finished")

        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        port = httpd.server_address[1]

        # Default snapshot() and /api/performance must read metrics.sqlite3 without invoking sync()
        with mock.patch.object(performance, "sync", side_effect=AssertionError("sync should not run on GET")):
            direct = performance.snapshot(days=None)
            self.assertEqual(direct["summary"]["tasks"]["total"], 0)
            self.assertTrue(direct["sync"]["skipped"])
            self.assertTrue(direct["sync"]["background"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance?days=all", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["summary"]["tasks"]["total"], 0)

        # Explicit force_sync=true refreshes metrics.sqlite3 synchronously
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance?days=all&force_sync=true", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            synced_body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(synced_body["summary"]["tasks"]["total"], 1)
        self.assertFalse(synced_body["sync"]["skipped"])

        # Subsequent default GET still skips sync() while returning the persisted task
        _seed_task("nb-2", agent="claude", model="opus", project_id="p-beta", status="finished")
        with mock.patch.object(performance, "sync", side_effect=AssertionError("sync should not run on GET")):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/performance?days=all", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                cached_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(cached_body["summary"]["tasks"]["total"], 1)

    def test_background_sync_populates_metrics_and_stops_cleanly(self) -> None:
        _seed_task("bg-1", agent="codex", model="gpt-6.1-sol", project_id="p-bg", status="finished")
        worker = performance.start_background_sync(interval=0.05)
        self.assertTrue(worker.is_alive())
        self.assertIs(performance.start_background_sync(interval=0.05), worker)

        deadline = time.monotonic() + 3.0
        snap = None
        while time.monotonic() < deadline:
            snap = performance.snapshot(days=None)
            if snap["summary"]["tasks"]["total"] == 1:
                break
            time.sleep(0.03)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["summary"]["tasks"]["total"], 1)
        self.assertTrue(snap["sync"]["background_running"])

        status = performance.background_sync_status()
        self.assertTrue(status["running"])
        self.assertIsNone(status["last_error"])

        performance.stop_background_sync(timeout=2.0)
        self.assertFalse(worker.is_alive())
        self.assertFalse(performance.background_sync_status()["running"])


if __name__ == "__main__":
    unittest.main()
