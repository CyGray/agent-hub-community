import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import push_notifications as push


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def subscription(endpoint="https://fcm.googleapis.com/fcm/send/example"):
    return {
        "endpoint": endpoint,
        "keys": {
            "p256dh": b64url(b"\x04" + bytes(range(1, 65))),
            "auth": b64url(bytes(range(16))),
        },
    }


def waiting_task(prompt_id="prompt-1"):
    return {
        "id": "task-123",
        "status": "waiting",
        "pending_prompt": {
            "id": prompt_id,
            "kind": "question",
            "question": "sensitive user supplied question text",
        },
    }


class PushNotificationTests(unittest.TestCase):
    def test_full_outbox_retries_unseen_alerts_after_space_is_available(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(push, '_MAX_OUTBOX', 2):
            service = push.PushService(state_dir=temp, sender=mock.Mock())
            self.assertTrue(service.initialize())
            service._baseline = False
            tasks = [waiting_task('prompt-' + str(index)) | {'id': 'task-' + str(index)} for index in range(3)]
            self.assertEqual(service.observe({'conversations': tasks}), 2)
            self.assertEqual(len(service._state['seen']), 2)
            service.subscribe(subscription())
            service._started = time.monotonic() - 10
            self.assertTrue(service.deliver_one())
            self.assertEqual(service.observe({'conversations': tasks}), 1)
            self.assertEqual(len(service._state['seen']), 3)
            self.assertEqual(len(service._state['outbox']), 2)

    def test_endpoint_and_subscription_validation_blocks_ssrf(self):
        valid = subscription()
        self.assertEqual(push.validate_subscription(valid), valid)
        for endpoint in (
            "http://fcm.googleapis.com/fcm/send/example",
            "https://127.0.0.1/fcm/send/example",
            "https://localhost/fcm/send/example",
            "https://attacker.example/fcm/send/example",
            "https://fcm.googleapis.com:444/fcm/send/example",
            "https://fcm.googleapis.com/fcm/send/example\n",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                push.validate_endpoint(endpoint)
        invalid = subscription()
        invalid["keys"]["p256dh"] = b64url(b"not a curve point")
        with self.assertRaises(ValueError):
            push.validate_subscription(invalid)

    def test_startup_seeds_existing_attention_without_notification(self):
        with tempfile.TemporaryDirectory() as temp:
            old = waiting_task()
            service = push.PushService(lambda: {"conversations": [old]}, temp, sender=mock.Mock())
            try:
                self.assertTrue(service.initialize())
                self.assertEqual(service._state["outbox"], [])
                self.assertTrue(service._state["seen"])
                self.assertEqual(Path(temp).stat().st_mode & 0o777, 0o700)
                self.assertEqual(service.key_file.stat().st_mode & 0o777, 0o600)
            finally:
                service.stop()

    def test_durable_dedupe_and_private_generic_notification_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            sender = mock.Mock()
            first = push.PushService(state_dir=temp, sender=sender)
            self.assertTrue(first.initialize())
            first._baseline = False
            task = waiting_task()
            self.assertEqual(first.observe({"conversations": [task]}), 1)
            self.assertEqual(first.observe({"conversations": [task]}), 0)
            state_bytes = first.state_file.read_text(encoding="utf-8")
            self.assertNotIn("sensitive user supplied question text", state_bytes)
            self.assertNotIn("prompt-1", state_bytes)

            second = push.PushService(state_dir=temp, sender=sender)
            self.assertTrue(second.initialize())
            self.assertEqual(second.observe({"conversations": [task]}), 0)
            self.assertEqual(len(second._state["outbox"]), 1)

            second.subscribe(subscription())
            second._started = time.monotonic() - 10
            self.assertTrue(second.deliver_one())
            sender.assert_called_once()
            payload = json.loads(sender.call_args.kwargs["data"])
            self.assertEqual(payload["title"], "Agent Hub: question waiting")
            self.assertEqual(payload["data"]["kind"], "question")
            self.assertEqual(payload["data"]["taskId"], "task-123")
            self.assertNotIn("sensitive user supplied question text", sender.call_args.kwargs["data"])
            self.assertFalse(second._state["outbox"])

    def test_push_delivery_is_spaced_and_completion_is_not_an_event(self):
        with tempfile.TemporaryDirectory() as temp:
            sender = mock.Mock()
            service = push.PushService(state_dir=temp, sender=sender)
            self.assertTrue(service.initialize())
            service.subscribe(subscription())
            service._started = time.monotonic() - 10
            service._baseline = False

            self.assertEqual(service.observe({"conversations": [{"id": "done", "status": "finished"}]}), 0)
            question = waiting_task()
            self.assertEqual(service.observe({"conversations": [question]}), 1)
            self.assertTrue(service.deliver_one())

            failed = {"id": "failed-task", "status": "failed", "updated_at": "2026-10-23T10:00:00Z", "error": "private failure detail"}
            self.assertEqual(service.observe({"conversations": [failed]}), 1)
            self.assertFalse(service.deliver_one())
            service._last_send = time.monotonic() - push._SEND_SPACING - 1
            self.assertTrue(service.deliver_one())
            self.assertEqual(sender.call_count, 2)
            state_bytes = service.state_file.read_text(encoding="utf-8")
            self.assertNotIn("private failure detail", state_bytes)

    def test_network_failure_retries_and_expired_endpoint_is_removed(self):
        from pywebpush import WebPushException
        from requests.exceptions import Timeout

        with tempfile.TemporaryDirectory() as temp:
            sender = mock.Mock(side_effect=[Timeout("offline"), None])
            service = push.PushService(state_dir=temp, sender=sender)
            self.assertTrue(service.initialize())
            service.subscribe(subscription())
            service._started = time.monotonic() - 10
            service._baseline = False
            self.assertEqual(service.observe({"conversations": [waiting_task()]}), 1)
            self.assertTrue(service.deliver_one())
            endpoint = subscription()["endpoint"]
            attempt = service._state["outbox"][0]["attempts"][endpoint]
            self.assertEqual(attempt["count"], 1)
            self.assertGreater(attempt["next_at"], time.time())
            attempt["next_at"] = 0
            service._last_send = time.monotonic() - push._SEND_SPACING - 1
            self.assertTrue(service.deliver_one())
            self.assertFalse(service._state["outbox"])

        with tempfile.TemporaryDirectory() as temp:
            response = type("Expired", (), {"status_code": 410})()
            sender = mock.Mock(side_effect=WebPushException("expired", response=response))
            service = push.PushService(state_dir=temp, sender=sender)
            self.assertTrue(service.initialize())
            service.subscribe(subscription())
            service._started = time.monotonic() - 10
            service._baseline = False
            service.observe({"conversations": [waiting_task()]})
            self.assertTrue(service.deliver_one())
            self.assertFalse(service._state["subscriptions"])
            self.assertFalse(service._state["outbox"])

    def test_pywebpush_encrypts_payload_for_subscriber_without_network_delivery(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from http_ece import decrypt
        from pywebpush import webpush
        from requests import Response

        client_private = ec.generate_private_key(ec.SECP256R1())
        client_public = client_private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        auth_secret = bytes(range(16))
        client_subscription = subscription()
        client_subscription["keys"] = {"p256dh": b64url(client_public), "auth": b64url(auth_secret)}
        captured = {}
        session = mock.Mock()

        def intercept_post(endpoint, **kwargs):
            captured.update(endpoint=endpoint, **kwargs)
            response = Response()
            response.status_code = 201
            response.reason = "Created"
            response._content = b""
            return response

        session.post.side_effect = intercept_post

        def local_webpush(**kwargs):
            return webpush(**kwargs, requests_session=session)

        with tempfile.TemporaryDirectory() as temp:
            service = push.PushService(state_dir=temp, sender=local_webpush)
            self.assertTrue(service.initialize())
            service.subscribe(client_subscription)
            service._started = time.monotonic() - 10
            service._baseline = False
            service.observe({"conversations": [waiting_task()]})
            self.assertTrue(service.deliver_one())

        self.assertEqual(captured["endpoint"], client_subscription["endpoint"])
        self.assertEqual(captured["timeout"], 8)
        plaintext = decrypt(captured["data"], private_key=client_private, auth_secret=auth_secret)
        payload = json.loads(plaintext)
        self.assertEqual(payload["data"]["kind"], "question")
        self.assertNotIn("sensitive user supplied question text", plaintext.decode("utf-8"))

    def test_spawned_subagent_never_notifies_the_person(self):
        self.assertIn("key", push._notification(waiting_task()))
        self.assertIsNone(push._notification({**waiting_task(), "spawn_role": "subagent"}))
        self.assertIsNone(push._notification({
            "id": "task-child", "status": "failed", "spawn_role": "subagent",
            "attention_reason": {"type": "error", "text": "child failed"},
        }))

    def test_permission_prompt_uses_approval_kind_and_completion_is_ignored(self):
        approval = push._notification({
            "id": "task-approval",
            "pending_prompt": {"id": "approval-1", "kind": "permission", "description": "sensitive text"},
        })
        self.assertEqual(approval["kind"], "approval")
        self.assertIsNone(push._notification({"id": "task-done", "status": "finished"}))

    def test_run_skips_polling_when_subscriptions_are_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            getter = mock.Mock(return_value={"conversations": []})
            service = push.PushService(snapshot_getter=getter, state_dir=temp, sender=mock.Mock())
            with mock.patch.object(push, "_POLL_SECONDS", 0.02):
                self.assertTrue(service.initialize())
                try:
                    self.assertEqual(getter.call_count, 1)  # _seed_startup ran once
                    time.sleep(0.08)
                    self.assertEqual(getter.call_count, 1)  # _run skipped polling with 0 subscribers
                    service.subscribe(subscription())
                    deadline = time.monotonic() + 1.0
                    while getter.call_count < 2 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertGreaterEqual(getter.call_count, 2)
                finally:
                    service.stop()


if __name__ == "__main__":
    unittest.main()
