"""Run the local Hub against a synthetic repository and disposable state."""
import os
import tempfile
import subprocess
import pathlib
import socket
import time
import urllib.request
import sys

root = pathlib.Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix="hub-community-smoke-") as temp:
    d = pathlib.Path(temp)
    home = d / "home"
    home.mkdir()
    project = d / "project"
    project.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "AGENT_HUB_PYTHON": sys.executable,
        "AGENT_HUB_LOCAL_STATE": str(d / "state"),
        "AGENT_HUB_PORT": str(port),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    subprocess.run(["git", "init", "-q", str(project)], env=env, check=True)
    subprocess.run(
        [str(root / "scripts/start-local.sh"), "harness", "register-project",
         "--id", "demo", "--path", str(project)],
        env=env, check=True, timeout=10, stdout=subprocess.DEVNULL,
    )
    log = d / "smoke.log"
    with log.open("w") as output:
        args = [str(root / "scripts/start-local.sh")]
        if "--go" in sys.argv:
            args.append("go")
        process = subprocess.Popen(args, env=env, stdout=output, stderr=subprocess.STDOUT)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(45):
                if process.poll() is not None:
                    raise RuntimeError("server exited")
                try:
                    with urllib.request.urlopen(base + "/api/health", timeout=.3) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.15)
            else:
                raise RuntimeError("startup timeout")
            for path in ("/", "/app.js", "/api/health", "/api/projects", "/api/conversations", "/api/tasks"):
                with urllib.request.urlopen(base + path, timeout=2) as response:
                    body = response.read()
                    print(path, response.status, len(body))
                    if path == "/api/projects":
                        assert b"demo" in body, "registered synthetic project missing"
            print("Isolated local dashboard and harness smoke passed.")
        except Exception:
            print(log.read_text()[-2500:], file=sys.stderr)
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
