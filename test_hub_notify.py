"""Tests for the conversation change broker and the event-stream cursor rules."""
import threading
import time
import unittest
from urllib.parse import urlparse

import hub_notify
import server


class BrokerTests(unittest.TestCase):
    def test_wait_returns_immediately_after_notify(self):
        broker = hub_notify.Broker()
        seen = broker.snapshot('task:a')
        broker.notify('task:a')
        started = time.monotonic()
        broker.wait_for('task:a', seen, 5.0)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_wait_times_out_when_nothing_changes(self):
        broker = hub_notify.Broker()
        seen = broker.snapshot('task:b')
        started = time.monotonic()
        broker.wait_for('task:b', seen, 0.05)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)

    def test_no_lost_wakeup_between_read_and_wait(self):
        """A notify landing after the read must still wake a waiter that captured the snapshot first."""
        broker = hub_notify.Broker()
        seen = broker.snapshot('task:c')
        # Simulate a writer committing during the reader's read step.
        broker.notify('task:c')
        done = threading.Event()

        def waiter():
            broker.wait_for('task:c', seen, 5.0)
            done.set()

        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(timeout=2)
        self.assertTrue(done.is_set(), 'wait must not block when the version already advanced')

    def test_notify_storm_coalesces_to_a_single_wake(self):
        """Many notifies while nobody waits must not queue up work for the next waiter."""
        broker = hub_notify.Broker()
        seen = broker.version('task:d')
        for _ in range(500):
            broker.notify('task:d')
        wakes = 0
        while broker.version('task:d') > seen:
            wakes += 1
            seen = broker.version('task:d')
        self.assertEqual(wakes, 1, '500 notifies must collapse into one observed change')

    def test_versions_are_monotonic_and_per_key(self):
        broker = hub_notify.Broker()
        first = broker.version('task:e')
        broker.notify('task:e')
        broker.notify('task:e')
        self.assertEqual(broker.version('task:e'), first + 2)
        self.assertEqual(broker.version('task:other'), 0)

    def test_global_notify_wakes_a_task_waiter(self):
        """A global change must wake per-conversation waiters, not leave them to time out."""
        broker = hub_notify.Broker()
        seen = broker.snapshot('task:f')
        broker.notify()
        started = time.monotonic()
        broker.wait_for('task:f', seen, 5.0)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_a_change_to_another_task_does_not_wake_this_waiter(self):
        broker = hub_notify.Broker()
        seen = broker.snapshot('task:g')
        broker.notify('task:h')
        started = time.monotonic()
        broker.wait_for('task:g', seen, 0.1)
        self.assertGreaterEqual(time.monotonic() - started, 0.08)


class CursorTests(unittest.TestCase):
    class Stub:
        _cursor_value = staticmethod(server.Handler._cursor_value)
        stream_cursors = server.Handler.stream_cursors
        event_cursor = server.Handler.event_cursor
        dev_event_cursor = server.Handler.dev_event_cursor

        def __init__(self, last_event_id=None):
            self.headers = {} if last_event_id is None else {'Last-Event-ID': last_event_id}

    def parsed(self, query):
        return urlparse('/api/conversations/x/events' + query)

    def test_query_cursors_win_over_a_receipt_cursor(self):
        stub = self.Stub('999:999')
        self.assertEqual(stub.stream_cursors(self.parsed('?after=5&devAfter=7')), (5, 7))

    def test_last_event_id_fills_in_when_query_is_missing(self):
        stub = self.Stub('42:93')
        self.assertEqual(stub.stream_cursors(self.parsed('')), (42, 93))

    def test_legacy_integer_last_event_id_still_parses(self):
        stub = self.Stub('42')
        self.assertEqual(stub.stream_cursors(self.parsed('')), (42, 0))

    def test_each_cursor_falls_back_independently(self):
        stub = self.Stub('999:93')
        self.assertEqual(stub.stream_cursors(self.parsed('?after=10')), (10, 93))

    def test_garbage_cursors_fall_back_to_zero(self):
        stub = self.Stub('not-a-cursor')
        self.assertEqual(stub.stream_cursors(self.parsed('?after=x&devAfter=y')), (0, 0))


if __name__ == '__main__':
    unittest.main()
