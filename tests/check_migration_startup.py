#!/usr/bin/env python3
"""Exercise first Go/worker startup on a disposable copy of a verified backup."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]


def counts(path):
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as database:
        return {table: database.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                for table in ('projects', 'tasks', 'events', 'conversation_requests', 'conversation_queue')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-database', required=True, type=Path)
    parser.add_argument('--binary', type=Path, default=SOURCE / 'bin/agent-hub')
    parser.add_argument('--record', type=Path, default=Path('/tmp/agent-hub-go-migration-startup.json'))
    args = parser.parse_args()
    original = args.backup_database.resolve(strict=True)
    with original.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    process = None
    with tempfile.TemporaryDirectory(prefix='agent-hub-startup-check-') as directory:
        root = Path(directory)
        database = root / 'tasks.sqlite3'
        shutil.copyfile(original, database)
        before = counts(database)
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE migration_writer_probe(id INTEGER PRIMARY KEY,tick INTEGER)')
        launcher = f'''
import sys,types
from pathlib import Path
sys.path.insert(0,{str(SOURCE)!r})
import go_worker
server=go_worker.legacy_server
harness=server.harness
conversations=server.conversations
root=Path({str(root)!r})
harness.DB_PATH=root/'tasks.sqlite3'
harness.STATE_DIR=root/'state'
harness.LOG_DIR=root/'logs'
harness.SESSION_LOCK_DIR=root/'locks'
harness.reconcile=lambda:None
conversations.discover=lambda:None
conversations.start_queue_dispatcher=lambda:setattr(conversations,'_queue_thread',types.SimpleNamespace(is_alive=lambda:True))
server.push_notifications.init=lambda *_:False
raise SystemExit(go_worker.main())
'''
        (root / 'go_worker.py').write_text(launcher)
        log_path = root / 'runtime.log'
        started = time.monotonic()
        writer_stop = threading.Event()
        writer_commits = []
        writer_errors = []

        def write_probe():
            try:
                with sqlite3.connect(database, timeout=0.1) as connection:
                    tick = 0
                    while not writer_stop.is_set():
                        try:
                            connection.execute('INSERT INTO migration_writer_probe VALUES (1,?) ON CONFLICT(id) DO UPDATE SET tick=excluded.tick', (tick,))
                            connection.commit()
                            writer_commits.append(time.monotonic())
                            tick += 1
                        except sqlite3.OperationalError as error:
                            connection.rollback()
                            if 'locked' not in str(error).lower():
                                raise
                        writer_stop.wait(0.05)
            except Exception as error:
                writer_errors.append(type(error).__name__)

        writer = threading.Thread(target=write_probe, daemon=True)
        writer.start()
        with log_path.open('wb') as log:
            process = subprocess.Popen([str(args.binary.resolve()), '--root', str(root), '--port', '0'],
                stdout=log, stderr=subprocess.STDOUT, env=os.environ | {
                    'AGENT_HUB_PYTHON': sys.executable, 'AGENT_HUB_LOG_DIR': str(root / 'logs'),
                    'AGENT_HUB_ALLOWED_HOSTS': '127.0.0.1,localhost',
                })
            try:
                deadline = started + 175
                payload = None
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError('Isolated Go startup failed: ' + log_path.read_text()[-4000:])
                    match = re.search(r'Go edge listening on http://127\.0\.0\.1:(\d+)', log_path.read_text())
                    if match:
                        with urllib.request.urlopen('http://127.0.0.1:' + match[1] + '/api/health/ready', timeout=10) as response:
                            payload = json.load(response)
                        break
                    time.sleep(0.25)
                if payload is None:
                    raise TimeoutError('Isolated migration did not finish within startup grace')
                elapsed = time.monotonic() - started
                writer_stop.set()
                writer.join(timeout=2)
                assert not writer.is_alive() and not writer_errors, writer_errors
                times = [started, *writer_commits, time.monotonic()]
                max_pause = max(right - left for left, right in zip(times, times[1:]))
                assert len(writer_commits) >= 2 and max_pause < 10, (len(writer_commits), max_pause)
                after = counts(database)
                with sqlite3.connect(database) as connection:
                    integrity = connection.execute('PRAGMA quick_check').fetchone()[0]
                assert before == after, (before, after)
                assert payload.get('runtime') == 'go' and payload.get('ready') is True, payload
                assert integrity == 'ok', integrity
                with original.open('rb') as stream:
                    assert hashlib.file_digest(stream, 'sha256').hexdigest() == checksum
                result = {'startup_seconds': round(elapsed, 3), 'row_counts': after, 'integrity': integrity,
                          'runtime': payload['runtime'], 'ready': payload['ready'],
                          'source_backup_unchanged': True, 'execution_adapters': 'inert; no agents/discovery/dispatch',
                          'concurrent_writer_commits': len(writer_commits), 'max_writer_pause_seconds': round(max_pause, 3)}
                args.record.write_text(json.dumps(result, indent=2) + '\n')
                args.record.chmod(0o600)
                print(json.dumps(result), flush=True)
            finally:
                writer_stop.set()
                writer.join(timeout=2)
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == '__main__':
    main()
