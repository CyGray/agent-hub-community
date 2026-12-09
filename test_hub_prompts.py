import threading
import unittest

import hub_prompts
import interactive


class HubPromptsTests(unittest.TestCase):
    def test_a_waiting_question_blocks_until_it_is_answered(self):
        prompt_id = hub_prompts.new_id()
        hub_prompts.register(prompt_id, 'task-1', {'id': prompt_id})
        answer = [{'question': 'Store?', 'answer': 'SQLite'}]
        result = {}

        def waiter():
            result['answers'] = hub_prompts.wait(prompt_id, 5)

        thread = threading.Thread(target=waiter)
        thread.start()
        # The waiting call must not return before the answer lands.
        self.assertEqual(hub_prompts.state(prompt_id), 'waiting')
        hub_prompts.answer(prompt_id, answer)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result['answers'], answer)
        self.assertEqual(hub_prompts.state(prompt_id), 'answered')

    def test_wait_only_times_out_while_the_question_is_still_waiting(self):
        prompt_id = hub_prompts.new_id()
        hub_prompts.register(prompt_id, 'task-1', {'id': prompt_id})
        self.assertIsNone(hub_prompts.wait(prompt_id, 0.05))
        self.assertEqual(hub_prompts.state(prompt_id), 'waiting')

    def test_an_unknown_or_finished_question_never_blocks(self):
        self.assertEqual(hub_prompts.state('nope'), 'unknown')
        self.assertEqual(hub_prompts.wait('nope', 5), [])
        self.assertIsNone(hub_prompts.answer('nope', [{'question': 'q', 'answer': 'a'}]))

    def test_answers_are_delivered_only_once(self):
        prompt_id = hub_prompts.new_id()
        hub_prompts.register(prompt_id, 'task-1', {'id': prompt_id})
        first = hub_prompts.answer(prompt_id, [{'question': 'q', 'answer': 'a'}])
        self.assertIsNotNone(first)
        # A duplicate answer (a retried request) finds nothing left to resolve.
        self.assertIsNone(hub_prompts.answer(prompt_id, [{'question': 'q', 'answer': 'b'}]))
        self.assertEqual(hub_prompts.wait(prompt_id, 1), [{'question': 'q', 'answer': 'a'}])

    def test_ids_are_unique_and_safe_for_a_url_path(self):
        ids = {hub_prompts.new_id() for _ in range(50)}
        self.assertEqual(len(ids), 50)
        for prompt_id in ids:
            self.assertRegex(prompt_id, r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

    def test_is_waiting_and_discard_for_task(self):
        prompt_id = hub_prompts.new_id()
        hub_prompts.register(prompt_id, 'task-alpha', {'id': prompt_id})
        self.assertTrue(hub_prompts.is_waiting(prompt_id))
        self.assertTrue(hub_prompts.is_waiting(prompt_id, 'task-alpha'))
        self.assertFalse(hub_prompts.is_waiting(prompt_id, 'task-beta'))
        hub_prompts.discard_for_task('task-alpha')
        self.assertFalse(hub_prompts.is_waiting(prompt_id))
        self.assertEqual(hub_prompts.state(prompt_id), 'unknown')

    def test_a_hub_prompt_is_answerable_without_a_terminal(self):
        prompt = interactive.prompt_from_questions({'questions': [{
            'question': 'Which store?',
            'options': [{'label': 'Postgres'}, {'label': 'SQLite'}],
        }]}, 'hubq-1')
        self.assertTrue(interactive.answerable(prompt))
        # The native tool's name is not what a Hub question is built from.
        self.assertIsNone(interactive.question_prompt('hub_ask_user_question', {'questions': [{
            'question': 'Which store?', 'options': [{'label': 'Postgres'}]}]}, 'hubq-1'))


if __name__ == '__main__':
    unittest.main()
