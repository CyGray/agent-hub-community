"""Exercise WebSocket framing and PTY lifecycle against an isolated tmux server."""
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent-harness"))
import terminal_bridge as bridge
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Request, TextMessage


class TerminalTests(unittest.TestCase):
    def test_input_validation(self):
        self.assertEqual(bridge.input_message(-1, '{"type":"input","data":"a\\u0003"}'), b'a\x03')
        for raw in ['[]', '{}', '{"type":"input","data":null}', '{"type":"resize","cols":true,"rows":24}']:
            with self.assertRaises(ValueError):
                bridge.input_message(-1, raw)

    def test_interactive_detach_preserves_session(self):
        label = 'hub-test-' + uuid.uuid4().hex
        tmux = ['tmux', '-L', label]
        subprocess.run(tmux + ['new-session', '-d', '-s', 'test', '/bin/cat'], check=True)
        original_popen = subprocess.Popen

        def attach(args, **kwargs):
            self.assertEqual(args, ['tmux', 'attach-session', '-t', '=test'])
            return original_popen(tmux + args[1:], **kwargs)

        class Handler(BaseHTTPRequestHandler):
            rbufsize = 0

            def do_GET(self):
                bridge.serve(self, 'test-task')

            def log_message(self, *args):
                pass

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        sock = None
        try:
            with mock.patch.object(bridge.conversations, 'get', return_value={'archived_at': None}), mock.patch.object(
                bridge.conversations, 'verified_terminal', return_value={'name': 'test'}
            ), mock.patch.object(bridge.subprocess, 'Popen', side_effect=attach):
                sock = socket.create_connection(httpd.server_address, timeout=5)
                ws = WSConnection(ConnectionType.CLIENT)
                sock.sendall(ws.send(Request(host='localhost', target='/terminal', extra_headers=[(b'origin', b'http://localhost')])))
                accepted = False
                while not accepted:
                    ws.receive_data(sock.recv(32768))
                    accepted = any(isinstance(event, AcceptConnection) for event in ws.events())
                # Deliberately split a message across frames, including Unicode.
                message = json.dumps({'type': 'input', 'data': 'hub-roundtrip-✓\r'})
                sock.sendall(ws.send(TextMessage(data=message[:15], message_finished=False)))
                sock.sendall(ws.send(TextMessage(data=message[15:], message_finished=True)))
                sock.sendall(ws.send(TextMessage(data=json.dumps({'type': 'resize', 'cols': 45, 'rows': 30}))))
                output = b''
                deadline = time.monotonic() + 5
                while b'hub-roundtrip-' not in output and time.monotonic() < deadline:
                    ws.receive_data(sock.recv(32768))
                    for event in ws.events():
                        if isinstance(event, BytesMessage):
                            output += event.data
                self.assertIn(b'hub-roundtrip-', output)
                sock.sendall(ws.send(CloseConnection(code=1000)))
                ws.receive_data(sock.recv(32768))
                sock.close()
                sock = None
            self.assertEqual(subprocess.run(tmux + ['has-session', '-t', '=test']).returncode, 0)
        finally:
            if sock:
                sock.close()
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
            subprocess.run(tmux + ['kill-server'], check=False)


if __name__ == '__main__':
    unittest.main()
