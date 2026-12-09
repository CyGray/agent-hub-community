from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

import hub_workflow_store as module
from hub_workflow_store import WorkflowStore


def step(key, *, depends_on=None, approval=False, access='read-only',
         prompt='do the thing', max_attempts=1, timeout=1800, parent=None):
    return {
        'key': key,
        'prompt': prompt,
        'agent': 'cmd',
        'model': 'deepseek/deepseek-v4.1-flash',
        'access': access,
        'read_only': access == 'read-only',
        'permission_mode': 'read-only' if access == 'read-only' else 'auto-accept',
        'depends_on': depends_on or [],
        'parent_key': parent,
        'max_attempts': max_attempts,
        'timeout_seconds': timeout,
        'approval_required': approval,
    }


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'workflows.sqlite3'
        self.store = WorkflowStore(self.path)
        self.store.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def create(self, steps=None, *, owner='uid-a', key='key-1', fingerprint='fp-1',
               max_concurrency=1, failure_mode='fail_fast', policy=None):
        steps = steps or [step('a')]
        return self.store.create_workflow(
            owner_uid=owner, owner_email=owner + '@example.com', idempotency_key=key,
            fingerprint=fingerprint, project_id='agent-hub', name='Test',
            steps=steps, policy=policy or {}, max_concurrency=max_concurrency,
            failure_mode=failure_mode,
        )

    # -- storage -------------------------------------------------------

    def test_database_uses_wal_and_private_mode(self):
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_create_is_idempotent_per_owner(self):
        first = self.create()
        self.assertTrue(first['created'])
        second = self.create()
        self.assertFalse(second['created'])
        self.assertEqual(first['workflow']['id'], second['workflow']['id'])
        with self.assertRaises(ValueError):
            self.create(fingerprint='different')
        other = self.create(owner='uid-b')
        self.assertTrue(other['created'])
        self.assertNotEqual(other['workflow']['id'], first['workflow']['id'])

    def test_owner_scope_hides_other_workflows(self):
        workflow = self.create()['workflow']
        self.assertIsNone(self.store.get_workflow('uid-b', workflow['id']))
        self.assertEqual(self.store.list_workflows('uid-b'), [])
        with self.assertRaises(ValueError):
            self.store.approve_step('uid-b', workflow['id'], 'a', 'approve')

    def test_restart_keeps_records(self):
        workflow = self.create()['workflow']
        self.store.claim_ready_steps(workflow['id'], 1)
        reopened = WorkflowStore(self.path)
        reopened.initialize()
        loaded = reopened.get_workflow('uid-a', workflow['id'])
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded['steps'][0]['status'], 'launching')
        self.assertEqual(loaded['steps'][0]['attempt'], 1)

    # -- claims --------------------------------------------------------

    def test_claim_respects_dependencies_and_concurrency(self):
        workflow = self.create([
            step('a'), step('b', depends_on=['a']), step('c'),
        ], max_concurrency=2)['workflow']
        first = self.store.claim_ready_steps(workflow['id'], 2)
        self.assertEqual([item['step_key'] for item in first], ['a', 'c'])
        second = self.store.claim_ready_steps(workflow['id'], 2)
        self.assertEqual(second, [])
        self.store.mark_step_finished(first[0]['id'], 'completed')
        third = self.store.claim_ready_steps(workflow['id'], 2)
        self.assertEqual([item['step_key'] for item in third], ['b'])

    def test_concurrent_claims_never_duplicate(self):
        workflow = self.create(
            [step('a'), step('b'), step('c')], max_concurrency=3)['workflow']
        collected = []
        lock = threading.Lock()

        def claim():
            claimed = self.store.claim_ready_steps(workflow['id'], 3)
            with lock:
                collected.extend(claimed)

        threads = [threading.Thread(target=claim) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(collected), 3)
        self.assertEqual(len({item['id'] for item in collected}), 3)

    def test_claim_keeps_workflow_awaiting_approval(self):
        workflow = self.create([
            step('a', approval=True), step('b'),
        ], max_concurrency=2)['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 2)
        self.assertEqual([item['step_key'] for item in claimed], ['b'])
        steps = {item['key']: item for item in workflow['steps']}
        self.assertEqual(steps['a']['status'], 'awaiting_approval')
        self.assertTrue(steps['a']['approval_required'])

    def test_approve_and_reject_transitions(self):
        workflow = self.create([step('a', approval=True)])['workflow']
        self.assertEqual(self.store.claim_ready_steps(workflow['id'], 1), [])
        approved = self.store.approve_step('uid-a', workflow['id'], 'a', 'approve')
        current = {item['key']: item for item in approved['steps']}['a']
        self.assertEqual(current['status'], 'pending')
        self.assertEqual(current['approval_status'], 'approved')
        self.assertEqual(len(self.store.claim_ready_steps(workflow['id'], 1)), 1)

        other = self.create([step('a', approval=True)], key='key-2')['workflow']
        rejected = self.store.approve_step('uid-a', other['id'], 'a', 'reject', 'no')
        current = {item['key']: item for item in rejected['steps']}['a']
        self.assertEqual(current['status'], 'cancelled')
        self.assertEqual(current['approval_status'], 'rejected')

    def test_cancel_marks_waiting_steps_and_reports_running(self):
        workflow = self.create([
            step('a'), step('b', depends_on=['a']),
        ])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)
        self.store.mark_step_launched(claimed[0]['id'], 'conv-1')
        outcome = self.store.request_cancel('uid-a', workflow['id'])
        self.assertEqual(outcome['running_conversations'], ['conv-1'])
        steps = {item['key']: item for item in outcome['workflow']['steps']}
        self.assertEqual(steps['b']['status'], 'cancelled')

    def test_stale_launch_returns_to_pending(self):
        workflow = self.create([step('a')])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)
        self.assertEqual(claimed[0]['attempt'], 1)
        self.assertEqual(self.store.reset_stale_launches(0), 1)
        current = self.store.get_step(workflow['id'], 'a')
        self.assertEqual(current['status'], 'pending')
        self.assertEqual(current['attempt'], 0)

    def test_launch_failure_retries_then_fails(self):
        workflow = self.create([step('a', max_attempts=2)])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)[0]
        self.assertEqual(self.store.fail_step_launch(claimed['id'], 'boom', True), 'pending')
        second = self.store.claim_ready_steps(workflow['id'], 1)[0]
        self.assertEqual(second['attempt'], 2)
        self.assertEqual(self.store.fail_step_launch(second['id'], 'boom', True), 'failed')

    # -- results and events -------------------------------------------

    def test_results_are_redacted_and_bounded(self):
        workflow = self.create([step('a')])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)[0]
        finished = self.store.mark_step_finished(
            claimed['id'], 'completed',
            result_summary='api_key=super-secret-value ' + 'x' * 9000,
            commit_sha='abc123',
        )
        self.assertNotIn('super-secret-value', finished['result_summary'])
        self.assertIn('[REDACTED]', finished['result_summary'])
        self.assertLessEqual(len(finished['result_summary']), module.MAX_RESULT + 40)
        self.assertEqual(finished['commit_sha'], 'abc123')

    def test_event_outbox_is_ordered_and_scoped(self):
        workflow = self.create()['workflow']
        before = self.store.max_event_id()
        first = self.store.record_event(workflow['id'], None, 'agent.completed', {'step': 'a'})
        second = self.store.record_event(workflow['id'], None, 'workflow.completed', {})
        self.assertGreater(first['id'], before)
        events = self.store.events_after(before)
        self.assertEqual([event['type'] for event in events],
                         ['agent.completed', 'workflow.completed'])
        self.assertEqual(events[0]['data'], {'step': 'a'})
        self.assertEqual(self.store.events_after(second['id']), [])

    def test_event_payloads_are_redacted(self):
        workflow = self.create()['workflow']
        event = self.store.record_event(
            workflow['id'], None, 'agent.failed', {'note': 'api_key=super-secret-value'})
        self.assertNotIn('super-secret-value', json.dumps(event))
        self.assertIn('[REDACTED]', json.dumps(self.store.events_after(0)))

    def test_owned_conversation_scope(self):
        workflow = self.create([step('a')])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)[0]
        self.store.mark_step_launched(claimed['id'], 'conv-1')
        self.assertEqual(self.store.owned_conversation_ids('uid-a', ['conv-1']), {'conv-1'})
        self.assertEqual(self.store.owned_conversation_ids('uid-b', ['conv-1']), set())
        self.assertEqual(self.store.owned_conversation_ids('uid-a', ['conv-2']), set())

    def test_refresh_completes_and_finalizes_once(self):
        workflow = self.create([step('a')])['workflow']
        claimed = self.store.claim_ready_steps(workflow['id'], 1)[0]
        self.store.mark_step_finished(claimed['id'], 'completed')
        self.assertEqual(self.store.refresh_status(workflow['id']), 'completed')
        event_count = len(self.store.events_after(0))
        self.store.refresh_status(workflow['id'])
        self.assertEqual(len(self.store.events_after(0)), event_count)

    def test_prune_only_removes_old_workflow_rows(self):
        workflow = self.create()['workflow']
        self.store.finalize_workflow(workflow['id'], 'completed')
        with sqlite3.connect(self.path) as connection:
            connection.execute(
                "UPDATE workflows SET finished_at='2020-01-01T00:00:00.000Z' WHERE id=?",
                (workflow['id'],),
            )
            connection.execute(
                "UPDATE workflow_events SET created_at='2020-01-01T00:00:00.000Z'",
            )
        removed = self.store.prune()
        self.assertEqual(removed['workflows'], 1)
        self.assertEqual(self.store.get_workflow('uid-a', workflow['id']), None)

    def test_json_columns_are_decoded(self):
        workflow = self.create([step('a', depends_on=[])])['workflow']
        self.assertIsInstance(workflow['policy'], dict)
        self.assertIsInstance(workflow['steps'][0]['depends_on'], list)
        self.assertEqual(workflow['steps'][0]['key'], 'a')


if __name__ == '__main__':
    unittest.main()
