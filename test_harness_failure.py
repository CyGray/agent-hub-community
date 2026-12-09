"""Which agent output lines mark a whole task failed (harness.extract_agent_failure).

The harness lives outside this repository; AGENT_HARNESS_ROOT selects the copy under test.
"""
import importlib.util
import json
import os
from pathlib import Path
import unittest

HARNESS_ROOT = Path(os.environ.get("AGENT_HARNESS_ROOT", str(Path(__file__).resolve().parent / "agent-harness")))


def load_harness():
    spec = importlib.util.spec_from_file_location("harness_under_test", HARNESS_ROOT / "harness.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = load_harness()


def failure(frame):
    return harness.extract_agent_failure(frame if isinstance(frame, str) else json.dumps(frame))


class ExtractAgentFailureTests(unittest.TestCase):
    def test_claude_bookkeeping_frames_do_not_fail_the_run(self):
        # Recorded from runs that went on to finish with a successful result.
        self.assertIsNone(failure({"type": "system", "subtype": "task_notification", "task_id": "bixfrcuon",
                                   "status": "failed", "summary": "Inspect failure logs and workflow inventory"}))
        self.assertIsNone(failure({"type": "system", "subtype": "api_retry", "attempt": 1,
                                   "retry_delay_ms": 0, "error_status": None, "error": "unknown"}))
        self.assertIsNone(failure({"type": "rate_limit_event", "status": "failed",
                                   "rate_limit_info": {"status": "allowed"}}))

    def test_claude_result_frame_still_decides_the_run(self):
        self.assertIsNone(failure({"type": "result", "subtype": "success", "is_error": False, "result": "Done."}))
        self.assertEqual(failure({"type": "result", "subtype": "success", "is_error": True, "result": "Credit balance is too low"}),
                         "Credit balance is too low")
        self.assertEqual(failure({"type": "result", "subtype": "error_during_execution", "is_error": True}),
                         "Agent reported status error_during_execution")

    def test_other_agents_real_failures_are_still_reported(self):
        # Codex turn failure, Command Code error result and plain-text error, Antigravity cancellation.
        self.assertIn("invalid_request_error", failure({"type": "turn.failed", "error": {"message": "invalid_request_error"}}))
        self.assertEqual(failure({"type": "result", "subtype": "error", "error": "Not authenticated. Please run \"cmd login\" first."}),
                         "Not authenticated. Please run \"cmd login\" first.")
        self.assertEqual(failure("Error: The API server encountered an error. Please try again later."),
                         "Error: The API server encountered an error. Please try again later.")
        self.assertEqual(failure({"status": "CANCELED"}), "Agent reported status canceled")

    def test_ordinary_output_is_not_a_failure(self):
        self.assertIsNone(failure({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}))
        self.assertIsNone(failure("plain progress text"))
        self.assertIsNone(failure({"type": "system", "subtype": "init", "session_id": "s"}))


if __name__ == "__main__":
    unittest.main()
