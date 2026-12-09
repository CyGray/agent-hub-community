from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCX = Path(os.environ.get("SCX_SOURCE", str(Path(__file__).resolve().parent / "bin" / "scx")))


class ScxLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="scx-tests-")
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.args_path = self.root / "codex-args.json"
        self.codex = self.bin / "codex"
        self.tmux = self.bin / "tmux"
        self.codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['SCX_TEST_ARGS']).write_text(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        self.tmux.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
        self.codex.chmod(0o700)
        self.tmux.chmod(0o700)

    def tearDown(self):
        self.temp.cleanup()

    def run_scx(self, *args):
        env = os.environ | {
            "HOME": str(self.home),
            "CODEX_BIN": str(self.codex),
            "TMUX_BIN": str(self.tmux),
            "SCX_TEST_ARGS": str(self.args_path),
        }
        return subprocess.run([str(SCX), *args], cwd=self.project, env=env, text=True, capture_output=True)

    def test_new_safe_and_model_reach_native_codex(self):
        result = self.run_scx("_new", "safe-thread", "safe", str(self.project), "gpt-6-astra")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.args_path.read_text()),
            ["--approve-for-me", "--model", "gpt-6-astra", "-C", str(self.project),
             "SCX bootstrap: reply exactly SCX_READY. Do not use tools or modify files."],
        )

    def test_new_read_only_uses_read_only_sandbox_and_never_asks_approval(self):
        result = self.run_scx("_new", "read-only-thread", "read-only", str(self.project), "gpt-6-astra")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.args_path.read_text()),
            ["--sandbox", "read-only", "--ask-for-approval", "never", "--model", "gpt-6-astra",
             "-C", str(self.project),
             "SCX bootstrap: reply exactly SCX_READY. Do not use tools or modify files."],
        )

    def test_resume_safe_and_model_reach_native_codex(self):
        native_id = "01234567-89ab-cdef-0123-456789abcdef"
        result = self.run_scx("_run", "safe-thread", native_id, "safe", str(self.project), "gpt-6-astra")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.args_path.read_text()),
            ["resume", "--approve-for-me", "--model", "gpt-6-astra", "-C", str(self.project), native_id],
        )

    def test_resume_read_only_uses_read_only_sandbox_and_never_asks_approval(self):
        native_id = "01234567-89ab-cdef-0123-456789abcdef"
        result = self.run_scx("_run", "read-only-thread", native_id, "read-only", str(self.project), "gpt-6-astra")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.args_path.read_text()),
            ["resume", "--sandbox", "read-only", "--ask-for-approval", "never",
             "--model", "gpt-6-astra", "-C", str(self.project), native_id],
        )

    def test_new_and_resume_preserve_effort_and_explicit_standard_tier(self):
        result = self.run_scx('_new', 'settings-thread', 'safe', str(self.project),
                              'gpt-6.1-sol', 'high', 'default')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads(self.args_path.read_text())
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn('service_tier="default"', args)
        state = self.home / '.local/state/scx/settings-thread.json'
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({'reasoning_effort': 'high', 'service_tier': 'default'}))
        result = self.run_scx('_run', 'settings-thread', '01234567-89ab-cdef-0123-456789abcdef',
                              'safe', str(self.project), 'gpt-6.1-sol')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads(self.args_path.read_text())
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn('service_tier="default"', args)

    def test_advertised_ultra_effort_reaches_codex(self):
        result = self.run_scx('_new', 'ultra-thread', 'safe', str(self.project), 'gpt-6.1-sol', 'ultra', 'default')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('model_reasoning_effort="ultra"', json.loads(self.args_path.read_text()))

    def test_invalid_settings_fail_before_codex_starts(self):
        result = self.run_scx('_new', 'settings-thread', 'safe', str(self.project), '', 'bogus', 'default')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.args_path.exists())

    def test_new_rejects_invalid_model_before_tmux_start(self):
        result = self.run_scx("new", "safe-thread", "--model", "bad/model")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid --model", result.stderr)
        self.assertFalse(self.args_path.exists())


if __name__ == "__main__":
    unittest.main()
