"""Browser PTY clients for existing managed tmux sessions; disconnect only detaches."""
from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / 'vendor/python'))
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, Pong, TextMessage
from wsproto.utilities import ProtocolError

import conversations
import hub_logger

logger = hub_logger.get_logger("terminal")

CLIENTS = threading.BoundedSemaphore(8)
MAX_INPUT = 128 * 1024
MAX_OUTPUT = 1024 * 1024


def resize(fd, cols, rows):
    if type(cols) is not int or type(rows) is not int or not (2 <= cols <= 500 and 2 <= rows <= 250):
        raise ValueError('Terminal size must be 2–500 columns and 2–250 rows')
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))


def input_message(fd, raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('Terminal message must be an object')
    if data.get('type') == 'resize':
        resize(fd, data.get('cols'), data.get('rows'))
        return b''
    if data.get('type') != 'input' or not isinstance(data.get('data'), str):
        raise ValueError('Unknown terminal message')
    value = data['data'].encode('utf-8')
    if len(value) > MAX_INPUT:
        raise ValueError('Terminal input is too large')
    return value


def serve(handler, task_id):
    # The HTTP handler validates Host/Origin before dispatch; browser upgrades
    # additionally require Origin so another site cannot open the private PTY.
    if not handler.headers.get('Origin'):
        raise ValueError('Terminal connection requires an Origin header')
    task = conversations.get(task_id)
    if task.get('archived_at'):
        raise ValueError('Restore this conversation to use its terminal')
    record = conversations.verified_terminal(task)
    name = conversations.validate_scx_name(conversations.terminal_tmux_name(record))
    ws = WSConnection(ConnectionType.SERVER)
    ws.initiate_upgrade_connection(
        [(key.encode('ascii'), value.encode('latin1')) for key, value in handler.headers.items()],
        handler.path,
    )
    list(ws.events())
    handshake = ws.send(AcceptConnection())
    if not CLIENTS.acquire(blocking=False):
        logger.warning("Terminal connection limit reached for task %s", task_id)
        raise ValueError('Too many terminal connections; close an unused terminal and retry')
    master = slave = None
    process = None
    upgraded = False
    sock = handler.connection
    try:
        master, slave = pty.openpty()
        resize(slave, 80, 24)
        env = os.environ.copy()
        env.pop('TMUX', None)
        env['TERM'] = 'xterm-256color'
        process = subprocess.Popen(
            ['tmux', 'attach-session', '-t', '=' + name],
            stdin=slave, stdout=slave, stderr=slave, env=env,
            start_new_session=True, close_fds=True,
        )
        os.close(slave)
        slave = None
        handler.close_connection = True
        sock.sendall(handshake)
        upgraded = True
        os.set_blocking(master, False)
        sock.setblocking(False)
        pending_input = bytearray()
        pending_output = bytearray()
        fragments = ''
        last_peer = last_ping = time.monotonic()
        closing = False
        while True:
            now = time.monotonic()
            if now - last_peer > 60:
                break
            if not closing and now - last_ping > 20:
                pending_output.extend(ws.send(Ping(payload=b'hub')))
                last_ping = now
            readers = [sock] + ([] if closing else [master])
            writers = ([sock] if pending_output else []) + ([master] if pending_input and not closing else [])
            readable, writable, _ = select.select(readers, writers, [], 1)
            if sock in writable:
                sent = sock.send(pending_output)
                del pending_output[:sent]
            if master in writable:
                sent = os.write(master, pending_input)
                del pending_input[:sent]
            if closing and not pending_output:
                break
            if master in readable:
                try:
                    output = os.read(master, 32768)
                except OSError:
                    output = b''
                if not output:
                    pending_output.extend(ws.send(CloseConnection(code=1000, reason='Terminal detached')))
                    closing = True
                else:
                    pending_output.extend(ws.send(BytesMessage(data=output)))
            if sock in readable:
                network = sock.recv(32768)
                if not network:
                    break
                last_peer = time.monotonic()
                ws.receive_data(network)
                for event in ws.events():
                    if isinstance(event, CloseConnection):
                        pending_output.extend(ws.send(event.response()))
                        closing = True
                    elif isinstance(event, Ping):
                        pending_output.extend(ws.send(event.response()))
                    elif isinstance(event, Pong):
                        pass
                    elif isinstance(event, TextMessage) and not closing:
                        fragments += event.data
                        if len(fragments) > MAX_INPUT:
                            raise ValueError('Terminal message is too large')
                        if event.message_finished:
                            if conversations.get(task_id).get('archived_at'):
                                raise ValueError('Archived conversation terminal is read-only.')
                            pending_input.extend(input_message(master, fragments))
                            fragments = ''
                    elif isinstance(event, BytesMessage):
                        raise ValueError('Terminal input must use JSON text messages')
            if len(pending_input) > MAX_INPUT or len(pending_output) > MAX_OUTPUT:
                raise ValueError('Terminal connection fell behind; reconnect to refresh')
    except (OSError, ValueError, ProtocolError, UnicodeError) as error:
        logger.warning("Terminal error for task %s: %s", task_id, error)
        if not upgraded:
            raise
        try:
            sock.settimeout(1)
            sock.sendall(ws.send(CloseConnection(code=1008, reason=str(error)[:100])))
        except (OSError, ProtocolError):
            pass
    finally:
        if slave is not None:
            os.close(slave)
        if master is not None:
            os.close(master)
        if process is not None:
            # Only the per-browser attach client is terminated, never tmux server.
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        CLIENTS.release()
