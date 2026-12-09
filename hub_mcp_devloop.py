"""Bounded solo-developer verification helpers for owner-scoped Hub workspaces.

No command is supplied as shell text. Check runners are still project code and
therefore NOT a sandbox. The caller's WorkspaceService performs ownership checks.
"""
from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

CHECK_ID = re.compile(r"^check-[0-9a-f]{16}$")
TARGET = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,160}$")
GO_PACKAGE = re.compile(r"^\./[A-Za-z0-9_./-]{0,150}$")
SCRIPT = {"test", "lint", "typecheck", "build", "check"}
RUNNERS = {"unittest", "pytest", "go_test", "cargo_test", "npm_script"}
MAX_RESULT_BYTES = 24_000
MAX_RESULTS_PER_WORKSPACE = 120


def _safe_environment():
    # Avoid unintentionally forwarding gateway OAuth/API keys to test code.
    # This is NOT an OS security boundary: executable project code can still
    # access files and host services owned by the gateway account.
    keys = ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "GOPATH", "GOCACHE",
            "CARGO_HOME", "RUSTUP_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    result = {k: os.environ[k] for k in keys if k in os.environ}
    home_node = str(Path.home() / ".nvm" / "versions" / "node" / "v24.20.0" / "bin")
    result["PATH"] = home_node + os.pathsep + result.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    result["CI"] = "1"
    result["NO_COLOR"] = "1"
    result["GIT_TERMINAL_PROMPT"] = "0"
    return result


def _tail_file(handle, limit=MAX_RESULT_BYTES):
    handle.flush()
    size = handle.seek(0, os.SEEK_END)
    handle.seek(max(0, size - limit))
    return handle.read().decode("utf-8", "replace"), size > limit


def _run(argv, cwd, seconds=120, max_bytes=MAX_RESULT_BYTES, env=None):
    started = time.monotonic()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            # prlimit runs before exec without using preexec_fn (unsafe in
            # ThreadingHTTPServer). This caps child CPU, core and file size.
            limiter = shutil.which("prlimit")
            if not limiter:
                raise OSError("prlimit is required for bounded checks")
            restricted = [limiter, f"--cpu={seconds + 5}:{seconds + 10}",
                          "--fsize=16777216", "--core=0", "--", *argv]
            proc = subprocess.Popen(
                restricted, cwd=str(cwd), env=env or _safe_environment(),
                stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                start_new_session=True)
        except (OSError, ValueError) as error:
            return {"exit_code": None, "timed_out": False, "stdout": "",
                    "stderr": str(error)[:500], "duration_ms": 0, "truncated": False}
        timed_out = False
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
        stdout, cut1 = _tail_file(out, max_bytes)
        stderr, cut2 = _tail_file(err, max_bytes // 2)
    return {"exit_code": proc.returncode, "timed_out": timed_out,
            "stdout": stdout, "stderr": stderr,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "truncated": cut1 or cut2}


def _summary(kind, combined):
    """Best-effort parser; never mark a run passed based on parsed counts."""
    matches = {}
    if kind == "unittest":
        found = re.search(r"Ran (\d+) tests? in ", combined)
        if found:
            matches["total"] = int(found.group(1))
        failed = re.search(r"FAILED \(([^)]+)\)", combined)
        if failed:
            for key, count in re.findall(r"(failures|errors|skipped)=(\d+)", failed.group(1)):
                matches[key] = int(count)
        else:
            okay = re.search(r"(?m)^OK(?: \(skipped=(\d+)\))?$", combined)
            if okay:
                skipped = int(okay.group(1) or 0)
                if skipped:
                    matches["skipped"] = skipped
                matches["passed"] = max(0, matches.get("total", 0) - skipped)
    elif kind == "pytest":
        for count, label in re.findall(
                r"(\d+) (passed|failed|skipped|errors?|warnings?|xfailed|xpassed)", combined):
            matches[label] = int(count)
    elif kind == "go_test":
        # go test -json emits one JSON event per line.
        for line in combined.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            if event.get("Test") and event.get("Action") in ("pass", "fail", "skip"):
                key = {"pass": "passed", "fail": "failed", "skip": "skipped"}[event["Action"]]
                matches[key] = matches.get(key, 0) + 1
    elif kind == "cargo_test":
        for count, label in re.findall(r"(\d+) (passed|failed|ignored|measured|filtered out)", combined):
            matches[label.replace(" ", "_")] = int(count)
    return matches


class DevLoop:
    def __init__(self, workspaces, config=None):
        self.ws = workspaces
        config = config or {}
        self.root = Path(config.get("result_root") or
            Path.home() / ".local" / "state" / "agent-hub" / "workspace-checks").expanduser()
        self.browser_script = Path(__file__).resolve().parent / "tools" / "mcp_browser_probe.cjs"

    def _record(self, args, identity):
        return self.ws._record(identity, args.get("workspace_id"))

    def _check_folder(self, workspace_id):
        folder = self.root / workspace_id
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return folder

    def _save(self, folder, result):
        from hub_mcp_workspace import WorkspaceError
        current = list(folder.glob("check-*.json"))
        if len(current) >= MAX_RESULTS_PER_WORKSPACE:
            raise WorkspaceError("Check receipt quota reached; archive old receipts with an operator", 429)
        path = folder / (result["check_id"] + ".json")
        payload = json.dumps(result, ensure_ascii=False).encode("utf-8")
        descriptor, tmp = tempfile.mkstemp(prefix=".check-", dir=folder)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _argv(self, args, root):
        from hub_mcp_workspace import WorkspaceError
        kind = args.get("kind")
        if kind not in RUNNERS:
            raise WorkspaceError("kind must be unittest, pytest, go_test, cargo_test, or npm_script")
        target = args.get("target")
        if kind == "unittest":
            if target is None:
                return kind, [sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py", "-q"]
            if not isinstance(target, str) or not TARGET.fullmatch(target):
                raise WorkspaceError("unittest target must be a dotted module name")
            return kind, [sys.executable, "-m", "unittest", target, "-q"]
        if kind == "pytest":
            executable = shutil.which("pytest", path=_safe_environment()["PATH"])
            argv = [executable, "-q"] if executable else [sys.executable, "-m", "pytest", "-q"]
            if target is not None:
                resolved = self.ws._resolve(root, target, must_exist=True)
                self.ws._guard_secret(root, resolved)
                if not resolved.is_file() and not resolved.is_dir():
                    raise WorkspaceError("pytest target must be a file or directory")
                argv.append(str(resolved))
            return kind, argv
        if kind == "go_test":
            target = target or "./..."
            if not isinstance(target, str) or not GO_PACKAGE.fullmatch(target) or ".." in target.split("/"):
                raise WorkspaceError("go_test target must be ./... or a relative Go package")
            return kind, ["go", "test", "-json", target]
        if kind == "cargo_test":
            if target is not None:
                raise WorkspaceError("cargo_test does not accept target")
            return kind, ["cargo", "test", "--", "--nocapture"]
        if target not in SCRIPT:
            raise WorkspaceError("npm_script target must be test, lint, typecheck, build, or check")
        if not (root / "package.json").is_file():
            raise WorkspaceError("npm_script requires package.json in this workspace", 409)
        return kind, ["npm", "run", target]

    def workspace_run_check(self, args, identity):
        from hub_mcp_workspace import WorkspaceError, redact_text
        record, root = self._record(args, identity)
        kind, argv = self._argv(args, root)
        seconds = args.get("timeout_seconds", 120)
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 5 <= seconds <= 300:
            raise WorkspaceError("timeout_seconds must be between 5 and 300")
        folder = self._check_folder(record["workspace_id"])
        if len(list(folder.glob("check-*.json"))) >= MAX_RESULTS_PER_WORKSPACE:
            raise WorkspaceError("Check receipt quota reached", 429)
        head = self.ws._git_ok(root, ["rev-parse", "HEAD"]).strip()
        dirty = self.ws._snapshot(root, record["base_commit"]).get("clean") is False
        ran = _run(argv, root, seconds)
        combined = ran["stdout"] + "\n" + ran["stderr"]
        counts = _summary(kind, combined)
        check_id = "check-" + uuid.uuid4().hex[:16]
        result = {"check_id": check_id, "workspace_id": record["workspace_id"],
                  "project_id": record["project_id"], "kind": kind,
                  "target": args.get("target"), "head_commit": head,
                  "workspace_dirty": dirty, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "status": ("timeout" if ran["timed_out"] else "passed" if ran["exit_code"] == 0 else "failed"),
                  "exit_code": ran["exit_code"], "duration_ms": ran["duration_ms"],
                  "counts": counts, "counts_partial": ran["truncated"],
                  "stdout_tail": redact_text(ran["stdout"], MAX_RESULT_BYTES),
                  "stderr_tail": redact_text(ran["stderr"], MAX_RESULT_BYTES // 2),
                  "output_truncated": ran["truncated"], "sandboxed": False,
                  "execution": "argv_only_no_shell", "warning":
                  "Runs project code as gateway user; resource caps are not OS isolation."}
        self._save(folder, result)
        self.ws.store.audit(record["workspace_id"], identity["uid"], "run_check",
                            f"{kind}:{args.get('target') or ''}", ran["exit_code"])
        return {**result, "stdout_tail": result["stdout_tail"][-6_000:],
                "stderr_tail": result["stderr_tail"][-3_000:]}

    def workspace_check_result(self, args, identity):
        from hub_mcp_workspace import WorkspaceError
        record, root = self._record(args, identity)
        check_id = args.get("check_id")
        if not isinstance(check_id, str) or not CHECK_ID.fullmatch(check_id):
            raise WorkspaceError("Invalid check_id", 404)
        path = self.root / record["workspace_id"] / (check_id + ".json")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise WorkspaceError("Unknown check_id for this workspace", 404)
        data["head_now"] = self.ws._git_ok(root, ["rev-parse", "HEAD"]).strip()
        data["head_changed_since_check"] = data["head_now"] != data["head_commit"]
        return data

    def workspace_browser_smoke(self, args, identity):
        from hub_mcp_workspace import WorkspaceError, redact_text
        record, root = self._record(args, identity)
        port = args.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            raise WorkspaceError("port must be 1024 to 65535")
        if port in {8787, 8790, 8791, 5432, 6379}:
            raise WorkspaceError("This port is reserved for internal services", 403)
        path = args.get("path", "/")
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or len(path) > 512:
            raise WorkspaceError("path must be a bounded URL path starting with /")
        if any(ord(c) < 32 or c in "\\\\" for c in path):
            raise WorkspaceError("Invalid URL path")
        seconds = args.get("timeout_seconds", 25)
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 5 <= seconds <= 40:
            raise WorkspaceError("timeout_seconds must be 5 to 40")
        if not self.browser_script.is_file():
            raise WorkspaceError("Browser probe script is not deployed", 503)
        project = self.ws.projects.get(record["project_id"])
        probe = {
            "project_root": project["path"], "workspace_root": str(root),
            "port": port, "path": path, "timeout_ms": (seconds - 2) * 1000,
            "screenshot": args.get("screenshot") is True}
        folder = self._check_folder(record["workspace_id"])
        if len(list(folder.glob("check-*.json"))) >= MAX_RESULTS_PER_WORKSPACE:
            raise WorkspaceError("Check receipt quota reached", 429)
        if probe["screenshot"] and len(list(folder.glob("shot-*.png"))) >= 10:
            raise WorkspaceError("Screenshot quota reached for this workspace", 429)
        screenshot_path = folder / ("shot-" + uuid.uuid4().hex[:16] + ".png")
        probe["screenshot_path"] = str(screenshot_path)
        check = _run(["node", str(self.browser_script), json.dumps(probe)], root, seconds)
        try:
            payload = json.loads(check["stdout"].strip())
        except ValueError:
            payload = {"ok": False, "error": check["stderr"][-700:] or
                       "Browser runner unavailable or produced invalid JSON"}
        result = {
            "workspace_id": record["workspace_id"],
            "port": port, "path": path, "duration_ms": check["duration_ms"],
            "timed_out": check["timed_out"], "exit_code": check["exit_code"],
            "browser": "playwright_chromium",
            **payload}
        if screenshot_path.is_file():
            size = screenshot_path.stat().st_size
            if size > 4_000_000:
                screenshot_path.unlink()
                result["screenshot_error"] = "Screenshot exceeded the 4 MB artifact limit"
            else:
                result["screenshot_path"] = str(screenshot_path)
                result["screenshot_bytes"] = size
        # Redact before persisting or returning browser-originated text.
        for key in ("error", "title"):
            if isinstance(result.get(key), str):
                result[key] = redact_text(result[key], 1000)
        for key in ("console_errors", "failed_requests"):
            if isinstance(result.get(key), list):
                result[key] = [redact_text(str(item), 400) for item in result[key][:8]]
        result["http_status"] = result.pop("status", None)
        result["status"] = "passed" if result.get("ok") else "failed"
        result["check_id"] = "check-" + uuid.uuid4().hex[:16]
        result["kind"] = "browser_smoke"
        result["head_commit"] = self.ws._git_ok(root, ["rev-parse", "HEAD"]).strip()
        result["created_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        self._save(folder, result)
        self.ws.store.audit(record["workspace_id"], identity["uid"], "browser_smoke",
                            f"localhost:{port}{path}", check["exit_code"])
        return result

    def workspace_release_snapshot(self, args, identity):
        """Read-only deployment diagnostics; never restart or roll back units."""
        record, root = self._record(args, identity)
        project = self.ws.projects.get(record["project_id"])
        project_root = Path(project["path"]).resolve()
        workspace_head = self.ws._git_ok(root, ["rev-parse", "HEAD"]).strip()
        checkout_head = self.ws._git_ok(project_root, ["rev-parse", "HEAD"]).strip()
        manifest_path = project_root / "bin" / "release.json"
        manifest = None
        if manifest_path.is_symlink():
            manifest = {"error": "Release manifest is a symlink; refusing to read"}
        elif manifest_path.is_file() and manifest_path.resolve().is_relative_to(project_root):
            try:
                stored = json.loads(manifest_path.read_text(encoding="utf-8"))
                source = stored.get("source", {})
                manifest = {"commit": source.get("commit"),
                            "built_at": stored.get("built_at"),
                            "binary_sha256": stored.get("binary", {}).get("sha256")}
            except (OSError, ValueError, AttributeError):
                manifest = {"error": "Release manifest is not valid JSON"}
        services = {}
        for unit in ("agent-hub.service", "agent-hub-mcp.service", "agent-hub-mcp-tunnel.service"):
            response = _run(["systemctl", "--user", "is-active", unit], root, 5, 150)
            services[unit] = response["stdout"].strip() or "unknown"
        health = {}
        for label, port, path in (("go_hub", 8787, "/api/health/ready"), ("mcp", 8791, "/healthz")):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", path)
                response = conn.getresponse()
                body = response.read(12_000)
                conn.close()
                health[label] = {"http_status": response.status, "ok": response.status == 200}
                if label == "go_hub" and response.status == 200:
                    parsed = json.loads(body)
                    health[label]["ready"] = parsed.get("ready")
                    health[label]["runtime_commit"] = (parsed.get("release") or {}).get("commit")
            except (OSError, ValueError, TypeError) as error:
                health[label] = {"ok": False, "error": type(error).__name__}
        return {
            "workspace_id": record["workspace_id"], "project_id": record["project_id"],
            "workspace_head": workspace_head, "checkout_head": checkout_head,
            "manifest": manifest, "services": services, "health": health,
            "source_matches_manifest": bool(manifest and checkout_head == manifest.get("commit")),
            "running_release_matches_manifest": bool(manifest and
                health.get("go_hub", {}).get("runtime_commit") == manifest.get("commit")),
            "deployed": False, "read_only": True,
            "note": "Inspection only. Does not deploy, restart, modify databases, or roll back."}
