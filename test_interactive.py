import unittest

import interactive


def question(name='ask_user_question', questions=None, call_id='call_1'):
    return name, {'questions': questions if questions is not None else [{
        'question': 'Which store should the worker use?',
        'header': 'Which store?',
        'options': [
            {'label': 'Postgres (Recommended)', 'description': 'Existing managed database.'},
            {'label': 'SQLite', 'description': 'No new service.'},
        ],
    }]}, call_id


def result(text):
    return {'content': [{'type': 'text', 'text': text}]}


class InteractiveTests(unittest.TestCase):
    def test_hosted_questions_keep_order_labels_and_descriptions(self):
        prompt = interactive.question_prompt('ask_user_question', {
            'questions': [{
                'question': 'Which store should the worker use?',
                'header': 'Which store?',
                'options': [
                    {'label': 'Postgres (Recommended)', 'description': 'Existing managed database.'},
                    {'label': 'SQLite'},
                ],
            }],
        }, 'call_1')
        self.assertEqual(prompt['id'], 'call_1')
        self.assertEqual(prompt['kind'], 'question')
        self.assertEqual([option['label'] for option in prompt['questions'][0]['options']],
                         ['Postgres (Recommended)', 'SQLite'])
        self.assertEqual(prompt['questions'][0]['options'][0]['description'], 'Existing managed database.')
        self.assertEqual(prompt['questions'][0]['options'][1]['description'], '')
        self.assertTrue(interactive.answerable(prompt))

    def test_question_tool_names_are_recognized_across_agents(self):
        for name in ('ask_user_question', 'AskUserQuestion', 'ask_user', 'request_user_input'):
            with self.subTest(name=name):
                self.assertEqual(interactive.question_prompt(*question(name=name))['id'], 'call_1')
        for name in ('shell_command', 'read_file', 'task', ''):
            with self.subTest(name=name):
                self.assertIsNone(interactive.question_prompt(*question(name=name)))

    def test_incomplete_or_oversized_questions_are_not_hosted(self):
        self.assertIsNone(interactive.question_prompt('ask_user_question', {'questions': []}, 'call_1'))
        self.assertIsNone(interactive.question_prompt('ask_user_question', {'questions': [
            {'question': '', 'options': [{'label': 'Yes'}]}]}, 'call_1'))
        self.assertIsNone(interactive.question_prompt('ask_user_question', {'questions': [
            {'question': 'Ship it?', 'options': []}]}, 'call_1'))
        self.assertIsNone(interactive.question_prompt('ask_user_question', 'not-an-object', 'call_1'))
        prompt = interactive.question_prompt('ask_user_question', {'questions': [
            {'question': 'Pick one', 'options': [{'label': f'option {index}'} for index in range(12)]}]}, 'call_1')
        self.assertEqual(len(prompt['questions'][0]['options']), 12)
        self.assertFalse(interactive.answerable(prompt))
        self.assertIn('more choices', interactive.blocked_reason(prompt))

    def test_only_single_select_single_question_prompts_are_answerable(self):
        multi_question = interactive.question_prompt('ask_user_question', {'questions': [
            {'question': 'One?', 'options': [{'label': 'a'}]},
            {'question': 'Two?', 'options': [{'label': 'b'}]}]}, 'call_1')
        self.assertFalse(interactive.answerable(multi_question))
        self.assertIn('2 questions', interactive.blocked_reason(multi_question))
        multi_select = interactive.question_prompt('ask_user_question', {'questions': [
            {'question': 'One?', 'multiSelect': True, 'options': [{'label': 'a'}, {'label': 'b'}]}]}, 'call_1')
        self.assertFalse(interactive.answerable(multi_select))
        self.assertIn('multiple', interactive.blocked_reason(multi_select))
        self.assertFalse(interactive.answerable(interactive.notice_prompt('permission', 'Waiting')))
        self.assertIn('terminal', interactive.blocked_reason(interactive.notice_prompt('permission', 'Waiting')))
        self.assertIn('No question', interactive.blocked_reason(None))

    def test_answers_are_read_from_the_recorded_result(self):
        text = ("Which store should the worker use? → SQLite\n\n"
                "Continue with the user's answers in mind.")
        self.assertEqual(interactive.result_answers(result(text), ''),
                         [{'question': 'Which store should the worker use?', 'answer': 'SQLite'}])
        self.assertEqual(interactive.result_answers({}, text),
                         [{'question': 'Which store should the worker use?', 'answer': 'SQLite'}])
        self.assertEqual(interactive.result_answers({}, 'no arrow here\n\nContinue with the answers.'), [])

    def test_resolved_message_carries_question_options_and_answer(self):
        prompt = interactive.question_prompt(*question())
        message = interactive.resolved_message(prompt, [{'question': prompt['questions'][0]['question'], 'answer': 'SQLite'}],
                                               {'type': 'message'})
        self.assertEqual(message['role'], 'prompt')
        self.assertEqual(message['prompt']['phase'], 'result')
        self.assertEqual(message['prompt']['answer'], 'SQLite')
        self.assertEqual(len(message['prompt']['questions'][0]['options']), 2)
        self.assertIn('Which store?', message['text'])
        self.assertEqual(message['raw'], {'type': 'message'})
        declined = interactive.resolved_message(prompt, [], {'type': 'message'})
        self.assertEqual(declined['prompt']['answer'], 'not answered')
        self.assertFalse(declined['prompt']['assumed'])

    def test_an_assumed_answer_is_labelled_as_the_agents_own_default(self):
        prompt = interactive.question_prompt(*question())
        message = interactive.resolved_message(prompt, [{'question': prompt['questions'][0]['question'], 'answer': 'SQLite'}],
                                               {'type': 'message'}, assumed=True)
        self.assertTrue(message['prompt']['assumed'])
        self.assertIn('answered automatically', message['text'])
        self.assertFalse(interactive.resolved_message(
            prompt, [{'question': prompt['questions'][0]['question'], 'answer': 'SQLite'}], {'type': 'message'}
        )['prompt']['assumed'])

    def test_notice_prompts_stay_display_only(self):
        notice = interactive.notice_prompt('permission', 'Waiting for your approval', 'Codex is holding a prompt.')
        self.assertEqual(notice['kind'], 'permission')
        self.assertEqual(notice['summary'], 'Waiting for your approval')
        self.assertEqual(notice['questions'], [])
        self.assertFalse(interactive.answerable(notice))


if __name__ == '__main__':
    unittest.main()
