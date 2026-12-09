#!/usr/bin/env python3
"""Black-box smoke checks for a compiled Go edge and its disposable Python fixture."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parents[1]


def stage_root(root: Path) -> None:
    sys.path.insert(0, str(SOURCE_ROOT))
    import server

    for route, (source, _mime) in server.STATIC.items():
        target = root / ("index.html" if route == "/" else route.lstrip("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(Path(source).resolve())
    worker_tmp = root / "worker-tmp"
    worker_tmp.mkdir()
    fixture = SOURCE_ROOT / "tests" / "fixtures" / "go_domain_fixture.py"
    project = root / "fixture-project"
    project.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True, capture_output=True)
    launcher = (
        "import os, runpy\n"
        f"os.environ['AGENT_HUB_SOURCE_ROOT'] = {str(SOURCE_ROOT)!r}\n"
        f"os.environ['AGENT_HUB_FIXTURE_PROJECT'] = {str(project)!r}\n"
        f"runpy.run_path({str(fixture)!r}, run_name='__main__')\n"
    )
    (root / "go_worker.py").write_text(launcher, encoding="utf-8")


class Runtime:
    def __init__(self, binary: Path, root: Path, label: str):
        self.root = root
        self.log_path = root / f"{label}.log"
        env = os.environ | {
            "AGENT_HUB_ALLOWED_HOSTS": "127.0.0.1,localhost",
            "AGENT_HUB_PYTHON": sys.executable,
            "TMPDIR": str(root / "worker-tmp"),
        }
        self.log = self.log_path.open("wb")
        self.process = subprocess.Popen(
            [str(binary), "--root", str(root), "--host", "127.0.0.1", "--port", "0"],
            cwd=SOURCE_ROOT,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        try:
            self.port = self.wait_ready()
        except BaseException:
            self.abort()
            raise

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def log_text(self) -> str:
        if not self.log.closed:
            self.log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def wait_ready(self) -> int:
        pattern = re.compile(r"Go edge listening on http://127\.0\.0\.1:(\d+)")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"Go edge exited during startup:\n{self.log_text()}")
            match = pattern.search(self.log_text())
            if match:
                return int(match.group(1))
            time.sleep(0.025)
        raise TimeoutError(f"Go edge did not become ready within 10 seconds:\n{self.log_text()}")

    def request(self, method: str, path: str, body: object = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            data = response.read()
            return response.status, response.headers, data
        finally:
            conn.close()

    def child_pids(self) -> list[int]:
        children: set[int] = set()
        task_dir = Path(f"/proc/{self.process.pid}/task")
        for path in task_dir.glob("*/children"):
            children.update(int(value) for value in path.read_text().split())
        return sorted(children)

    def stop(self, expected: int) -> None:
        self.abort()
        code = self.process.returncode
        if code != expected:
            raise AssertionError(f"Go edge exit code {code}, expected {expected}:\n{self.log_text()}")
        if list((self.root / "worker-tmp").glob("agent-hub-worker-*")):
            raise AssertionError("Go edge left its worker socket directory behind")

    def abort(self) -> None:
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if not self.log.closed:
            self.log.close()


def assert_runtime(runtime: Runtime) -> None:
    status, headers, body = runtime.request("GET", "/api/health")
    health = json.loads(body)
    assert status == 200, (status, body)
    assert health["runtime"] == "go" and health["domain_runtime"] == "python", health
    assert health["live_streams"] == 0 and health["stream_cap"] is None, health
    for header in ("X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options", "Content-Security-Policy"):
        assert headers.get(header), f"health response missing {header}"

    for path in ("/api/conversations", "/api/models", "/api/projects", "/api/tasks", "/api/conversations/fixture-task/git"):
        status, headers, _body = runtime.request("GET", path)
        assert status == 200, f"{path}: {status}"
        assert headers.get("X-Content-Type-Options") == "nosniff", f"{path} lacks edge headers"

    status, _headers, body = runtime.request("POST", "/api/uploads", {"projectId": "fixture-project", "name": "image.png", "data": "iVBORw0KGgo="})
    assert status == 201, (status, body)
    image = json.loads(body)
    status, headers, body = runtime.request("GET", image["url"])
    assert status == 200 and body == b"\x89PNG\r\n\x1a\n", (status, body)
    assert headers.get("Content-Type") == "image/png", headers

    for path in (
        "/internal/fixture-state",
        "//internal/fixture-state",
        "///internal/conversations/fixture-task/terminal-target",
        "/%69nternal/events-page",
        "/internal%2fevents-page",
        "/%2finternal/fixture-state",
    ):
        status, _headers, _body = runtime.request("GET", path)
        assert status == 404, f"private path {path!r} returned {status}"

    conn = http.client.HTTPConnection("127.0.0.1", runtime.port, timeout=5)
    try:
        conn.request("GET", "/api/conversations/fixture-task/events?after=101&devAfter=300")
        response = conn.getresponse()
        assert response.status == 200, f"SSE status {response.status}"
        assert response.getheader("Content-Type", "").startswith("text/event-stream")
        frame = []
        while True:
            # HTTPResponse.read() decodes chunked transfer framing; read one byte
            # at a time so this still returns promptly for an open SSE stream.
            raw_line = bytearray()
            while True:
                char = response.read(1)
                if not char:
                    break
                raw_line.extend(char)
                if char == b"\n":
                    break
            line = raw_line.decode("utf-8", "replace")
            if not line:
                raise AssertionError("SSE ended before its initial frame")
            if line in ("\n", "\r\n"):
                break
            frame.append(line)
        text = "".join(frame)
        assert "id: 102:301" in text and "second fixture message" in text, text
        assert "first fixture message" not in text, text
    finally:
        conn.close()

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status, _headers, body = runtime.request("GET", "/api/health")
        if status == 200 and json.loads(body).get("live_streams") == 0:
            break
        time.sleep(0.025)
    else:
        raise AssertionError("conversation SSE count did not return to zero")


def run_browser_tests(base_url: str) -> bool:
    tests = sorted(SOURCE_ROOT.glob("test_*.cjs"))
    if not tests:
        print("No root test_*.cjs files found", file=sys.stderr)
        return False
    env = os.environ | {"HUB_TEST_URL": base_url}
    success = True
    for test in tests:
        result = subprocess.run(["node", str(test)], cwd=SOURCE_ROOT, env=env, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"PASS {test.name}")
            continue
        success = False
        print(f"FAIL {test.name} (exit {result.returncode})")
        output = (result.stdout + result.stderr).strip().splitlines()
        print("\n".join(output[-8:]))
    return success


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, help="absolute path to the compiled Go agent-hub binary")
    parser.add_argument("--browser", action="store_true", help="run root test_*.cjs files against the fixture edge")
    args = parser.parse_args()
    binary = args.binary.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("binary must be an executable file")

    with tempfile.TemporaryDirectory(prefix="agent-hub-go-runtime-") as temp:
        root = Path(temp)
        stage_root(root)
        graceful = failed = None
        try:
            graceful = Runtime(binary, root, "graceful")
            graceful_pid = graceful.child_pids()
            if len(graceful_pid) != 1:
                raise AssertionError(f"expected one supervised worker child, got {graceful_pid}")
            assert_runtime(graceful)
            browser_ok = not args.browser or run_browser_tests(graceful.base_url)
            graceful.stop(expected=0)
            if Path(f"/proc/{graceful_pid[0]}").exists():
                raise AssertionError("worker child survived graceful Go edge shutdown")

            failed = Runtime(binary, root, "worker-failure")
            children = failed.child_pids()
            if len(children) != 1:
                raise AssertionError(f"expected one supervised worker child, got {children}")
            worker_pid = children[0]
            status = Path(f"/proc/{worker_pid}/status").read_text()
            parent_line = next(line for line in status.splitlines() if line.startswith("PPid:"))
            if int(parent_line.split()[1]) != failed.process.pid:
                raise AssertionError("refusing to signal a process that is not this Go edge's child")
            os.kill(worker_pid, signal.SIGKILL)
            exit_code = failed.process.wait(timeout=12)
            failed.log.close()
            if exit_code == 0:
                raise AssertionError("Go edge reported success after its worker was killed")
            if list((root / "worker-tmp").glob("agent-hub-worker-*")):
                raise AssertionError("Go edge left its worker socket directory after worker failure")
        finally:
            for runtime in (graceful, failed):
                if runtime is not None:
                    runtime.abort()

    print("Go runtime checks passed (API, SSE replay, private routes, graceful stop, worker supervision)")
    return 0 if not args.browser or browser_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
