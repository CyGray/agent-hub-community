from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import git_view


class GitViewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agent-hub-git-view-")
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Git View Test")
        (self.repo / "tracked.txt").write_text("one\ntwo\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("commit", "-qm", "Initial commit")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args], check=check, capture_output=True, text=True)

    def test_status_reports_real_worktree_state_and_history(self):
        tracked = self.repo / "tracked.txt"
        tracked.write_text("one\nchanged\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        tracked.write_text("one\nchanged\nworking\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("new\nfile", encoding="utf-8")
        (self.repo / "binary.bin").write_bytes(b"\x00\x01\x02")

        result = git_view.status({"cwd": str(self.repo)})
        files = {file["path"]: file for file in result["files"]}

        self.assertEqual(result["branch"], self.git("branch", "--show-current").stdout.strip())
        self.assertEqual(result["head"], self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(result["commits"][0]["subject"], "Initial commit")
        self.assertEqual(files["tracked.txt"]["status"], "MM")
        self.assertTrue(files["tracked.txt"]["staged"])
        self.assertTrue(files["tracked.txt"]["unstaged"])
        self.assertEqual(files["tracked.txt"]["additions"], 2)
        self.assertEqual(files["untracked.txt"]["status"], "??")
        self.assertFalse(files["untracked.txt"]["staged"])
        self.assertTrue(files["untracked.txt"]["unstaged"])
        self.assertEqual(files["untracked.txt"]["additions"], 2)
        self.assertTrue(files["binary.bin"]["binary"])
        self.assertEqual(files["binary.bin"]["additions"], 0)
        self.assertEqual(files["binary.bin"]["deletions"], 0)

    def test_diff_is_literal_and_separates_staged_from_unstaged(self):
        unusual = "dir/[literal]*\nname.txt"
        unusual_path = self.repo / unusual
        unusual_path.parent.mkdir()
        unusual_path.write_text("before\n", encoding="utf-8")
        self.git("add", unusual)
        unusual_path.write_text("after\n", encoding="utf-8")

        unstaged = git_view.diff({"worktree": str(self.repo)}, unusual)
        staged = git_view.diff({"project_path": str(self.repo)}, unusual, staged=True)
        self.assertEqual(unstaged["path"], unusual)
        self.assertIn("-before", unstaged["diff"])
        self.assertIn("+after", unstaged["diff"])
        self.assertIn("+before", staged["diff"])
        self.assertNotIn("+after", staged["diff"])

        (self.repo / "untracked[glob].txt").write_text("untracked\n", encoding="utf-8")
        untracked = git_view.diff({"cwd": str(self.repo)}, "untracked[glob].txt")
        self.assertIn("+untracked", untracked["diff"])

    def test_diff_rejects_traversal_and_absolute_paths(self):
        for path in ("../tracked.txt", "dir/../../tracked.txt", "/tmp/tracked.txt", ""):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "relative|traversal|non-empty"):
                    git_view.diff({"cwd": str(self.repo)}, path)

    def test_unborn_and_detached_heads_are_explicit(self):
        unborn_root = Path(self.temp.name) / "unborn"
        unborn_root.mkdir()
        subprocess.run(["git", "-C", str(unborn_root), "init", "-q"], check=True)
        unborn_branch = subprocess.run(
            ["git", "-C", str(unborn_root), "branch", "--show-current"], check=True, capture_output=True, text=True
        ).stdout.strip()
        unborn = git_view.status({"project_path": str(unborn_root)})
        self.assertEqual(unborn["branch"], unborn_branch)
        self.assertIsNone(unborn["head"])
        self.assertEqual(unborn["commits"], [])

        self.git("checkout", "-q", "--detach", "HEAD")
        detached = git_view.status({"cwd": str(self.repo)})
        self.assertIsNone(detached["branch"])
        self.assertEqual(detached["head"], self.git("rev-parse", "HEAD").stdout.strip())

    def test_invalid_workspace_is_rejected_clearly(self):
        with tempfile.TemporaryDirectory(prefix="agent-hub-not-git-") as directory:
            with self.assertRaisesRegex(ValueError, "Not a Git worktree"):
                git_view.status({"cwd": directory})
        with self.assertRaisesRegex(ValueError, "Invalid Git cwd"):
            git_view.status({"cwd": str(self.repo / "missing")})

    def test_diff_is_bounded(self):
        path = self.repo / "large.txt"
        path.write_text("long output line\n" * 200000, encoding="utf-8")
        self.git("add", "large.txt")
        with mock.patch.object(git_view, "MAX_DIFF_OUTPUT", 128):
            result = git_view.diff({"cwd": str(self.repo)}, "large.txt", staged=True)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["diff"].encode("utf-8")), 128)

    def test_multiple_commits_have_exact_hashes(self):
        self.git("commit", "--allow-empty", "-qm", "Second commit")
        result = git_view.status({"cwd": str(self.repo)})
        expected = self.git("log", "--format=%H").stdout.splitlines()
        self.assertEqual([item["sha"] for item in result["commits"]], expected)

    def test_untracked_reads_share_a_total_budget(self):
        (self.repo / "a.txt").write_text("line\n" * 20)
        (self.repo / "b.txt").write_text("line\n" * 20)
        budget = [10]
        first = git_view._untracked_stats(self.repo, "a.txt", budget)
        second = git_view._untracked_stats(self.repo, "b.txt", budget)
        self.assertEqual(budget, [0])
        self.assertTrue(first[3])
        self.assertEqual(second, (0, 0, False, True))


if __name__ == "__main__":
    unittest.main()
