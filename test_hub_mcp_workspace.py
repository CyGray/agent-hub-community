"""Tests for direct-coding workspaces (hub_mcp_workspace).

Everything runs against temporary Git repositories and a fake Hub project
registry; no network and no production checkout is touched.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

import hub_mcp_files
import hub_mcp_help
import hub_mcp_workspace as workspace
from hub_mcp_workspace import WorkspaceError, WorkspaceService

IDENTITY = {"uid": "uid-a", "email": "a@example.com"}
OTHER = {"uid": "uid-b", "email": "b@example.com"}


def git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})


def git_text(*args, cwd):
    return git(*args, cwd=cwd).stdout.strip()


class FakeHub:
    def __init__(self):
        self.projects = []

    def request(self, method, path, payload=None):
        if method == "GET" and path == "/api/projects":
            return {"projects": [dict(item) for item in self.projects]}
        raise AssertionError(f"unexpected Hub call: {method} {path}")


class Fixture:
    """A repository with a bare origin that is ahead of the local HEAD."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "demo"
        self.repo.mkdir()
        git("init", "-b", "main", cwd=self.repo)
        for key, value in (("user.email", "dev@example.com"), ("user.name", "Dev"),
                           ("commit.gpgsign", "false"), ("init.defaultBranch", "main")):
            git("config", key, value, cwd=self.repo)
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        git("add", "-A", cwd=self.repo)
        git("commit", "-m", "initial", cwd=self.repo)
        self.local_head = git_text("rev-parse", "HEAD", cwd=self.repo)

        self.origin = root / "demo-origin.git"
        self.origin.mkdir()
        git("init", "--bare", cwd=self.origin)
        git("remote", "add", "origin", str(self.origin), cwd=self.repo)
        git("push", "-u", "origin", "main", cwd=self.repo)
        git("--git-dir", str(self.origin), "symbolic-ref", "HEAD", "refs/heads/main", cwd=self.root)

        self.pusher = root / "demo-pusher"
        git("clone", "-b", "main", str(self.origin), str(self.pusher), cwd=root)
        for key, value in (("user.email", "dev@example.com"), ("user.name", "Dev"),
                           ("commit.gpgsign", "false")):
            git("config", key, value, cwd=self.pusher)
        (self.pusher / "b.txt").write_text("two\n", encoding="utf-8")
        git("add", "-A", cwd=self.pusher)
        git("commit", "-m", "advance origin", cwd=self.pusher)
        git("push", "origin", "main", cwd=self.pusher)
        self.origin_main = git_text("--git-dir", str(self.origin), "rev-parse", "main", cwd=self.root)

    def advance_origin(self, name="c.txt", content="three\n", message="advance again"):
        (self.pusher / name).write_text(content, encoding="utf-8")
        git("add", "-A", cwd=self.pusher)
        git("commit", "-m", message, cwd=self.pusher)
        git("push", "origin", "main", cwd=self.pusher)
        return git_text("--git-dir", str(self.origin), "rev-parse", "main", cwd=self.root)


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git = Fixture(self.root)
        self.hub = FakeHub()
        self.hub.projects = [{
            "id": "demo", "name": "demo", "path": str(self.git.repo), "default_branch": "main",
        }]
        self.worktree_root = self.root / "worktrees"
        self.db = self.root / "state" / "workspaces.sqlite3"
        self.files = hub_mcp_files.Files({"shell_access": True, "command_timeout": 10})

    def tearDown(self):
        self.temp.cleanup()

    def service(self, files=None, **config):
        base = {
            "workspace_root": str(self.worktree_root),
            "db_path": str(self.db),
            "fetch_on_create": True,
            "max_workspaces_per_principal": 8,
            "max_workspaces_total": 40,
        }
        base.update(config)
        return WorkspaceService(self.hub, files or self.files, config=base)

    def create(self, service=None, identity=IDENTITY, **args):
        args.setdefault("project_id", "demo")
        service = service or self.service()
        return service.create_coding_workspace(args, identity)


class CreationTests(WorkspaceTestCase):
    def test_base_is_current_remote_default_not_stale_local_head(self):
        result = self.create(request_id="req-creation-1")
        self.assertNotEqual(self.git.local_head, self.git.origin_main)
        self.assertEqual(result["base_commit"], self.git.origin_main)
        self.assertEqual(result["base_source"], "remote_head")
        self.assertTrue(result["base_fetched"])
        path = Path(result["path"])
        self.assertTrue(path.is_dir())
        self.assertTrue(path.is_relative_to(self.worktree_root.resolve()))
        self.assertTrue((path / "b.txt").is_file(), "workspace must start at the remote tip")

    def test_branch_path_and_worktree_shape(self):
        result = self.create()
        path = Path(result["path"])
        self.assertRegex(result["workspace_id"], r"^ws-[0-9a-f]{16}$")
        self.assertTrue(result["branch"].startswith("hub-ws/demo-"))
        self.assertEqual(git_text("branch", "--show-current", cwd=path), result["branch"])
        self.assertTrue((path / ".git").exists())

    def test_request_id_is_idempotent_and_rejects_different_parameters(self):
        service = self.service()
        first = self.create(service, request_id="req-idempotent-1")
        second = self.create(service, request_id="req-idempotent-1")
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["workspace_id"], second["workspace_id"])
        self.assertEqual(first["path"], second["path"])
        with self.assertRaises(WorkspaceError) as caught:
            self.create(service, request_id="req-idempotent-1", branch="other-branch")
        self.assertEqual(caught.exception.status, 409)

    def test_quota_is_bounded_per_principal(self):
        service = self.service(max_workspaces_per_principal=2)
        self.create(service, request_id="req-quota-1")
        self.create(service, request_id="req-quota-2")
        with self.assertRaises(WorkspaceError) as caught:
            self.create(service, request_id="req-quota-3")
        self.assertEqual(caught.exception.status, 429)

    def test_linked_worktree_project_is_rejected(self):
        linked = self.root / "linked"
        git("worktree", "add", "-b", "side", str(linked), "HEAD", cwd=self.git.repo)
        self.hub.projects[0]["path"] = str(linked)
        with self.assertRaises(WorkspaceError) as caught:
            self.create()
        self.assertEqual(caught.exception.status, 409)
        self.assertIn("main Git worktree", caught.exception.message)

    def test_concurrent_creation_has_no_duplicate_paths(self):
        service = self.service(max_workspaces_per_principal=4)
        successes, failures = [], []

        def run(index):
            try:
                successes.append(self.create(service, request_id=f"req-concurrent-{index}"))
            except WorkspaceError as error:
                failures.append(error)

        threads = [threading.Thread(target=run, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(successes), 4)
        self.assertEqual(len(failures), 4)
        self.assertEqual({item.status for item in failures}, {429})
        paths = [item["path"] for item in successes]
        self.assertEqual(len(paths), len(set(paths)))


class OwnershipAndRecoveryTests(WorkspaceTestCase):
    def test_other_principal_cannot_read_or_use_workspace(self):
        created = self.create()
        service = self.service()
        with self.assertRaises(WorkspaceError) as caught:
            service.get_coding_workspace({"workspace_id": created["workspace_id"]}, OTHER)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(WorkspaceError):
            service.run_workspace_command(
                {"workspace_id": created["workspace_id"], "command": "pwd"}, OTHER)
        self.assertEqual(service.list_coding_workspaces({}, OTHER)["workspaces"], [])

    def test_restart_sees_workspace_and_missing_path_is_reported(self):
        created = self.create()
        restarted = self.service()
        fetched = restarted.get_coding_workspace({"workspace_id": created["workspace_id"]}, IDENTITY)
        self.assertEqual(fetched["workspace_id"], created["workspace_id"])
        self.assertTrue(fetched["exists"])

        moved = self.root / "moved-away"
        shutil.move(created["path"], moved)
        listing = restarted.list_coding_workspaces({"include_missing": True}, IDENTITY)
        item = next(entry for entry in listing["workspaces"]
                    if entry["workspace_id"] == created["workspace_id"])
        self.assertFalse(item["exists"])
        self.assertEqual(item["status"], "missing")
        self.assertTrue(moved.is_dir(), "missing workspaces are never deleted")


class PathSafetyTests(WorkspaceTestCase):
    def test_traversal_symlink_and_sensitive_files_are_refused(self):
        created = self.create()
        service = self.service()
        path = Path(created["path"])
        switched = {"workspace_id": created["workspace_id"]}

        (path / ".env").write_text("SECRET=1\n", encoding="utf-8")
        os.symlink("/etc", path / "escape")

        for bad_path in ("../demo/a.txt", "escape/passwd", "/etc/passwd"):
            with self.subTest(path=bad_path):
                with self.assertRaises(WorkspaceError) as caught:
                    service.workspace_read_file({**switched, "path": bad_path}, IDENTITY)
                self.assertIn(caught.exception.status, (400, 403, 404))
        with self.assertRaises(WorkspaceError) as caught:
            service.workspace_read_file({**switched, "path": ".env"}, IDENTITY)
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(WorkspaceError):
            service.workspace_list_files({**switched, "path": ".."}, IDENTITY)
        with self.assertRaises(WorkspaceError):
            service.workspace_edit_file({
                "workspace_id": created["workspace_id"], "path": "escape/passwd",
                "edits": [{"old_string": "x", "new_string": "y"}]}, IDENTITY)

        os.symlink(path / "a.txt", path / "inside.txt")
        read = service.workspace_read_file({**switched, "path": "inside.txt"}, IDENTITY)
        self.assertEqual(read["path"], "a.txt")
        self.assertIn("content", read)

        listing = service.workspace_list_files({**switched, "include_hidden": True}, IDENTITY)
        symlink = next(item for item in listing["entries"] if item["name"] == "escape")
        self.assertFalse(symlink["symlink_target_inside_workspace"])
        sensitive = next(item for item in listing["entries"] if item["name"] == ".env")
        self.assertTrue(sensitive["sensitive"])


class GitToolTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.created = self.create()
        self.service = self.service()
        self.ws = Path(self.created["path"])
        self.args = {"workspace_id": self.created["workspace_id"]}

    def test_status_diff_log_and_branch(self):
        (self.ws / "a.txt").write_text("changed\n", encoding="utf-8")
        status = self.service.workspace_git_status(self.args, IDENTITY)
        self.assertFalse(status["clean"])
        self.assertGreaterEqual(status["modified"], 1)
        self.assertEqual(status["head_commit"], self.git.origin_main)

        diff = self.service.workspace_git_diff({**self.args, "path": "a.txt"}, IDENTITY)
        self.assertIn("+changed", diff["diff"])
        self.assertFalse(diff["empty"])

        log = self.service.workspace_git_log({**self.args, "limit": 5}, IDENTITY)
        self.assertGreaterEqual(log["returned"], 1)
        self.assertEqual(log["commits"][0]["commit"], self.git.origin_main)

        branch = self.service.workspace_git_branch(self.args, IDENTITY)
        current = [item for item in branch["branches"] if item["current"]]
        self.assertEqual([item["name"] for item in current], [self.created["branch"]])

    def test_commit_stages_only_explicit_paths_and_checks_head(self):
        (self.ws / "a.txt").write_text("changed\n", encoding="utf-8")
        (self.ws / "b.txt").write_text("untracked\n", encoding="utf-8")
        git("add", "b.txt", cwd=self.ws)

        with self.assertRaises(WorkspaceError) as caught:
            self.service.workspace_git_commit({
                **self.args, "message": "stale", "files": ["a.txt"],
                "expected_head": "0" * 40}, IDENTITY)
        self.assertEqual(caught.exception.status, 409)

        result = self.service.workspace_git_commit({
            **self.args, "message": "edit a only", "files": ["a.txt"],
            "expected_head": self.git.origin_main}, IDENTITY)
        changed = git_text("show", "--name-only", "--format=", "HEAD", cwd=self.ws).splitlines()
        self.assertEqual(changed, ["a.txt"])
        self.assertEqual(result["commit"], git_text("rev-parse", "HEAD", cwd=self.ws))
        staged = git_text("diff", "--cached", "--name-only", cwd=self.ws).splitlines()
        self.assertEqual(staged, ["b.txt"], "unrelated staged files must stay staged")

    def test_commit_refuses_secret_shaped_files(self):
        (self.ws / ".env").write_text("TOKEN=1\n", encoding="utf-8")
        with self.assertRaises(WorkspaceError) as caught:
            self.service.workspace_git_commit({
                **self.args, "message": "no secrets", "files": [".env"]}, IDENTITY)
        self.assertEqual(caught.exception.status, 403)

    def test_fetch_updates_only_the_remote_tracking_ref(self):
        args = {**self.args, "branch": "main"}
        first = self.service.workspace_git_fetch(args, IDENTITY)
        self.assertEqual(first["after"], self.git.origin_main)
        self.assertFalse(first["updated"])
        new_tip = self.git.advance_origin()
        second = self.service.workspace_git_fetch(args, IDENTITY)
        self.assertTrue(second["updated"])
        self.assertEqual(second["after"], new_tip)
        self.assertEqual(git_text("rev-parse", "HEAD", cwd=self.ws), self.git.origin_main,
                         "fetch must not move the workspace branch")


class CommandAndEditTests(WorkspaceTestCase):
    def test_command_cwd_timeout_and_audit(self):
        created = self.create()
        service = self.service()
        args = {"workspace_id": created["workspace_id"]}
        result = service.run_workspace_command({**args, "command": "pwd"}, IDENTITY)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(Path(result["stdout"].strip()).resolve(), Path(created["path"]).resolve())
        self.assertEqual(result["sandbox"], "none")

        timed = service.run_workspace_command(
            {**args, "command": "sleep 5", "timeout_seconds": 1}, IDENTITY)
        self.assertTrue(timed["timed_out"])

        fetched = service.get_coding_workspace(args, IDENTITY)
        self.assertIn("command", {item["operation"] for item in fetched["recent_operations"]})

    def test_edit_conflict_and_dry_run(self):
        created = self.create()
        service = self.service()
        args = {"workspace_id": created["workspace_id"]}
        read = service.workspace_read_file({**args, "path": "a.txt"}, IDENTITY)
        preview = service.workspace_edit_file({
            **args, "path": "a.txt", "dry_run": True,
            "edits": [{"old_string": "one", "new_string": "two"}],
            "expected_sha256": read["sha256"]}, IDENTITY)
        self.assertFalse(preview["written"])
        self.assertEqual((Path(created["path"]) / "a.txt").read_text(), "one\n")

        written = service.workspace_edit_file({
            **args, "path": "a.txt",
            "edits": [{"old_string": "one", "new_string": "two"}],
            "expected_sha256": read["sha256"]}, IDENTITY)
        self.assertTrue(written["written"])
        self.assertEqual((Path(created["path"]) / "a.txt").read_text(), "two\n")

        with self.assertRaises(WorkspaceError) as caught:
            service.workspace_edit_file({
                **args, "path": "a.txt",
                "edits": [{"old_string": "two", "new_string": "three"}],
                "expected_sha256": read["sha256"]}, IDENTITY)
        self.assertEqual(caught.exception.status, 409)


class WorkspaceCreateFileTests(WorkspaceTestCase):
    def test_nested_file_creation_dry_run_no_clobber_and_audit(self):
        service = self.service()
        created = self.create(service=service)
        root = Path(created["path"])
        args = {"workspace_id": created["workspace_id"],
                "path": "src/new/feature.py", "content": "print('hi')\\n"}
        preview = service.workspace_create_file({**args, "dry_run": True}, IDENTITY)
        self.assertFalse(preview["written"])
        self.assertFalse((root / "src").exists())
        result = service.workspace_create_file(args, IDENTITY)
        self.assertTrue(result["written"])
        self.assertEqual((root / "src/new/feature.py").read_text(), "print('hi')\\n")
        self.assertEqual(result["sha256"], hashlib.sha256((root / "src/new/feature.py").read_bytes()).hexdigest())
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_create_file(args, IDENTITY)
        self.assertEqual(denied.exception.status, 409)
        self.assertIn("create_file", {item["operation"] for item in
                      service.get_coding_workspace(
                          {"workspace_id": created["workspace_id"]}, IDENTITY)["recent_operations"]})

    def test_refuses_secrets_git_metadata_escape_and_other_owner(self):
        service = self.service()
        created = self.create(service=service)
        root = Path(created["path"])
        base = {"workspace_id": created["workspace_id"], "content": "hello"}
        for path in (".env", ".git/evil", "../outside.py"):
            with self.subTest(path=path), self.assertRaises(WorkspaceError):
                service.workspace_create_file({**base, "path": path}, IDENTITY)
        (root / "escape").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_create_file({**base, "path": "escape/evil.py"}, IDENTITY)
        self.assertEqual(denied.exception.status, 403)
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_create_file({**base, "path": "safe.py"}, OTHER)
        self.assertEqual(denied.exception.status, 404)
        self.assertFalse((root / "safe.py").exists())

    def test_empty_text_and_size_cap(self):
        service = self.service(max_edit_bytes=20)
        created = self.create(service=service)
        base = {"workspace_id": created["workspace_id"]}
        result = service.workspace_create_file({**base, "path": "empty.py", "content": ""}, IDENTITY)
        self.assertTrue(result["written"])
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_create_file({**base, "path": "oversized.py",
                                           "content": "X" * 100}, IDENTITY)
        self.assertEqual(denied.exception.status, 413)


class DocumentationTests(unittest.TestCase):
    def test_guide_and_example_match_the_registry(self):
        root = Path(__file__).resolve().parent
        guide = root / "docs" / "mcp" / "guides" / "coding-workspaces.md"
        example = root / "docs" / "mcp" / "examples" / "direct-coding-session.md"
        self.assertTrue(guide.is_file(), "missing workspace guide")
        self.assertTrue(example.is_file(), "missing workspace example")

        definitions = {item["name"]: item for item in workspace.TOOL_DEFINITIONS}
        text = guide.read_text(encoding="utf-8")
        meta_text = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL).group(1)
        meta = dict(line.split(":", 1) for line in meta_text.splitlines() if ":" in line)
        declared = {name.strip() for name in meta["tools"].split(",") if name.strip()}
        self.assertEqual(declared, set(definitions))

        body = example.read_text(encoding="utf-8")
        example_meta_text = re.match(r"^---\n(.*?)\n---\n", body, re.DOTALL).group(1)
        example_meta = dict(line.split(":", 1) for line in example_meta_text.splitlines() if ":" in line)
        calls = [json.loads(raw) for raw in re.findall(r"```mcp_call\n(.*?)```", body, re.DOTALL)]
        used = {call["tool"] for call in calls}
        declared_example = {name.strip() for name in example_meta["tools"].split(",") if name.strip()}
        self.assertEqual(declared_example, used)
        self.assertTrue(used.issubset(set(definitions)))
        for call in calls:
            errors = hub_mcp_help.validate_arguments(
                definitions[call["tool"]]["inputSchema"], call.get("arguments", {}))
            self.assertEqual(errors, [], f"{call['tool']} example drifted: {errors}")

    def test_registry_merges_workspace_tools_without_collisions(self):
        import hub_mcp_tools
        names = [tool["name"] for tool in workspace.TOOL_DEFINITIONS]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(hub_mcp_tools.TOOL_DEFINITIONS),
                         len({tool["name"] for tool in hub_mcp_tools.TOOL_DEFINITIONS}))
        registry = hub_mcp_tools.TOOLS_BY_NAME
        for tool in workspace.TOOL_DEFINITIONS:
            self.assertIs(registry.get(tool["name"]), tool)
            self.assertTrue(tool["description"])
            self.assertEqual(tool["category"], "workspace")
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["scopes"])
            self.assertIn("readOnlyHint", tool["annotations"])
            if tool["name"] not in {"create_coding_workspace", "list_coding_workspaces"}:
                self.assertIn("workspace_id", tool["inputSchema"]["required"])


class WorkspaceCodeGraphTests(WorkspaceTestCase):
    def test_status_uses_owned_worktree_not_canonical_checkout(self):
        service = self.service()
        created = self.create(service=service)
        with mock.patch.object(service.codegraph, "get_codegraph_status",
                               return_value={"initialized": True}) as status:
            result = service.workspace_codegraph_status(
                {"workspace_id": created["workspace_id"]}, IDENTITY)
        self.assertEqual(result["head_commit"], created["base_commit"])
        self.assertEqual(result["workspace_id"], created["workspace_id"])
        self.assertEqual(result["source"], "coding_worktree")
        self.assertEqual(status.call_args.kwargs["workspace_root"], Path(created["path"]))
        self.assertEqual(status.call_args.args[0]["project_id"], "demo")
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_codegraph_status({"workspace_id": created["workspace_id"]}, OTHER)
        self.assertEqual(denied.exception.status, 404)

    def test_worktree_graph_symlink_is_rejected(self):
        service = self.service()
        created = self.create(service=service)
        outside = self.root / "outside-index"
        outside.mkdir()
        (Path(created["path"]) / ".codegraph").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_codegraph_status(
                {"workspace_id": created["workspace_id"]}, IDENTITY)
        self.assertEqual(denied.exception.status, 403)

    def test_initialization_requires_ignored_worktree_index(self):
        service = self.service()
        created = self.create(service=service)
        args = {"workspace_id": created["workspace_id"], "mode": "query",
                "query": "alpha", "initialize_if_missing": True}
        authorized = {**IDENTITY, "scopes": ["hub:read", "hub:write"]}
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_codegraph(args, authorized)
        self.assertEqual(denied.exception.status, 409)
        (Path(created["path"]) / ".gitignore").write_text(".codegraph/\n")
        with mock.patch.object(service.codegraph, "get_codegraph",
                               return_value={"result": [], "mode": "query"}) as query:
            service.workspace_codegraph(args, authorized)
        self.assertTrue(query.called)

    def test_query_is_scoped_and_initialization_requires_write_scope(self):
        service = self.service()
        created = self.create(service=service)
        args = {"workspace_id": created["workspace_id"], "mode": "query", "query": "alpha"}
        with mock.patch.object(service.codegraph, "get_codegraph",
                               return_value={"result": [], "mode": "query"}) as query:
            result = service.workspace_codegraph(args, IDENTITY)
        self.assertEqual(result["source"], "coding_worktree")
        self.assertEqual(query.call_args.kwargs["workspace_root"], Path(created["path"]))
        self.assertEqual(query.call_args.args[0]["project_id"], "demo")
        self.assertNotIn("workspace_id", query.call_args.args[0])
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_codegraph({**args, "initialize_if_missing": True},
                                        {"uid": "uid-a", "scopes": ["hub:read"]})
        self.assertEqual(denied.exception.status, 403)
        with self.assertRaises(WorkspaceError) as denied:
            service.workspace_codegraph(args, OTHER)
        self.assertEqual(denied.exception.status, 404)

class GatewayIntegrationTests(WorkspaceTestCase):
    def test_gateway_dispatches_workspace_tools(self):
        import hub_mcp_tools
        tools = hub_mcp_tools.Tools(self.hub, self.files, workspaces=self.service())
        published = {tool["name"] for tool in tools.definitions()}
        self.assertTrue(set(workspace.TOOL_NAMES) <= published)
        result = hub_mcp_tools.call_tool(tools, "list_coding_workspaces", {}, IDENTITY)
        self.assertEqual(result["workspaces"], [])
        with self.assertRaises(WorkspaceError):
            hub_mcp_tools.call_tool(tools, "get_coding_workspace",
                                    {"workspace_id": "ws-0123456789abcdef"}, OTHER)

    def test_shell_tool_is_hidden_without_shell_access(self):
        import hub_mcp_tools
        files = hub_mcp_files.Files({"shell_access": False, "file_access": False})
        service = self.service(files=files)
        tools = hub_mcp_tools.Tools(self.hub, files, workspaces=service)
        published = {tool["name"] for tool in tools.definitions()}
        self.assertNotIn("run_workspace_command", published)
        self.assertIn("workspace_read_file", published)
        created = self.create(service=service)
        with self.assertRaises(hub_mcp_files.FileError):
            hub_mcp_tools.call_tool(
                tools, "run_workspace_command",
                {"workspace_id": created["workspace_id"], "command": "true"}, IDENTITY)

    def test_unknown_tool_is_rejected(self):
        with self.assertRaises(WorkspaceError):
            workspace.call_tool(None, "not_a_workspace_tool", {}, IDENTITY)


if __name__ == "__main__":
    unittest.main()
