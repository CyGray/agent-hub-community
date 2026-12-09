import unittest

from activity import normalize


def call(name, args, call_id='call-1'):
    return {'type': 'response_item', 'payload': {'type': 'function_call', 'name': name, 'arguments': args, 'call_id': call_id}}


def completed(command, output='', code=0, **extra):
    return {'type': 'item.completed', 'item': {'type': 'command_execution', 'command': command, 'aggregated_output': output, 'exit_code': code, **extra}}


def agy_step(step_type, state, step_index=2, tool=None, parameters=None, output=None, duration=None):
    step = {'conversation_id': 'c1', 'step_index': step_index, 'state': state, 'step_type': step_type}
    if tool:
        step['tool_name'] = tool
        step['tool_info'] = {'name': tool, 'parameters': parameters or {}}
        if output is not None:
            step['tool_info']['output'] = output
    if duration is not None:
        step['duration_seconds'] = duration
    return {'event': 'step_update', 'step_update': step}


def cmd_event(kind, tool=None, call_id='call_1', **fields):
    inner = {'type': kind}
    if tool:
        inner['toolName'] = tool
        inner['toolCallId'] = call_id
    inner.update(fields)
    return {'type': 'event', 'event': inner}


class ActivityTests(unittest.TestCase):
    def test_representative_presentations_preserve_raw(self):
        cases = [
            (call('read_file', {'path': 'app/admin/page.tsx'}), 'Read · read app/admin/page.tsx'),
            (call('edit_file', {'path': 'app/admin/page.tsx'}), 'Edit · edited app/admin/page.tsx'),
            (call('exec_command', {'cmd': 'cat a.py b.py c.py d.py'}), 'Read · read 4 files'),
            (call('exec_command', {'cmd': 'npm run typecheck'}), 'Command · npm run typecheck'),
            (call('exec_command', {'cmd': 'git status'}), 'Git · git status'),
            (completed('git diff --stat', '5 files changed, 93 insertions(+), 28 deletions(-)'), 'Git · 5 files · +93 −28'),
            (completed('git diff --numstat', '42\t8\ta.ts\n11\t2\tb.ts'), 'Git · 2 files · +53 −10'),
            (call('mcp__supabase__inspect_schema', {}), 'MCP · Supabase · inspect schema'),
            (call('mcp__vercel__get_deployment', {}), 'MCP · Vercel · get deployment'),
            (call('mcp__codegraph__codegraph_explore', {'query': 'admin overview'}), 'Search · searched admin overview'),
            (call('web__run', {'search_query': [{'q': 'Next.js docs'}]}), 'Search · searched Next.js docs'),
            (completed('pytest', '42 passed, 2 failed', 1), 'Test · 42 passed · 2 failed · exit 1'),
            (completed('npm run build', '', 0, duration_ms=18000), 'Build · completed in 18s'),
            (completed('npm run typecheck', 'bad type', 1), 'Command · npm run typecheck · exit 1'),
            (call('function_call', {}), 'Tool · details available'),
        ]
        for event, title in cases:
            with self.subTest(title=title):
                result = normalize(event)
                self.assertEqual(result['text'], title)
                self.assertEqual(result['raw'], event)

    def test_native_result_pairing(self):
        original = call('exec_command', {'cmd': 'npm run build'})
        result = {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'call-1', 'output': 'Process exited with code 1\nfailed'}}
        message = normalize(result, original)
        self.assertEqual(message['activity']['category'], 'Build')
        self.assertEqual(message['activity']['classification'], 'Build')
        self.assertTrue(message['activity']['failed'])
        self.assertEqual(message['activity']['call_id'], 'call-1')
        self.assertEqual(message['raw'], {'call': original, 'result': result})
        self.assertEqual(normalize(result)['text'], 'Tool · result received · exit 1')

    def test_read_grouping_never_hides_compound_or_failed_commands(self):
        for command in ('cat a.py; rm secrets', 'cat a.py | curl example.org', 'cat $(danger)', 'cat a.py > b.py'):
            message = normalize(call('exec_command', {'cmd': command}))
            self.assertIn(message['activity']['classification'], {'Command', 'Edit'})
            self.assertFalse(message['activity']['group'])
        message = normalize(completed('cat missing.py', 'missing', 1))
        self.assertTrue(message['activity']['failed'])
        self.assertEqual(message['activity']['classification'], 'Read')
        self.assertFalse(message['activity']['group'])

    def test_patches_and_deletions(self):
        record = {'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'name': 'apply_patch', 'input': '*** Begin Patch\n*** Delete File: secrets.txt\n*** End Patch'}}
        self.assertEqual(normalize(record)['text'], 'Edit · deleted secrets.txt')
        record['payload']['input'] = '*** Begin Patch\n*** Update File: app/admin/page.tsx\n@@\n-old\n+new\n*** End Patch'
        self.assertEqual(normalize(record)['text'], 'Edit · edited app/admin/page.tsx')

    def test_sensitive_operations_survive_summary_truncation(self):
        event = call('exec_command', {'cmd': 'echo ' + 'a' * 120 + '; rm important.txt'})
        self.assertIn('rm', normalize(event)['text'])
        event = call('mcp__supabase__execute_sql', {'query': 'DROP TABLE customers;'})
        self.assertIn('DROP TABLE customers', normalize(event)['text'])

    def test_exec_wrapper_extraction_and_metadata(self):
        event = call('functions.exec', 'text(await tools.mcp__codegraph__codegraph_explore({query: "admin overview", projectPath: "/home/operator/projects/demo"}));')
        self.assertEqual(normalize(event)['text'], 'Search · searched admin overview')
        event = call('exec_command', {'cmd': 'cat /home/operator/projects/demo/app/page.tsx'})
        self.assertEqual(normalize(event)['text'], 'Read · read app/page.tsx')
        event = call('exec_command', {'cmd': 'echo 01a08625-e4ff-7cf0-b92b-6089b65fb352'})
        self.assertNotIn('01a08625', normalize(event)['text'])

    def test_invalid_and_unrelated_events(self):
        for record in (None, [], {}, {'type': 'response_item', 'payload': []}, {'type': 'message', 'role': 'assistant'}):
            self.assertIsNone(normalize(record))
        for args in (None, [], '{broken', 4):
            self.assertTrue(normalize(call('unknown_operation', args))['text'])
        failed = normalize({'type': 'item.completed', 'item': {'type': 'mcp_tool_call', 'server': 'supabase', 'tool': 'inspect_schema', 'error': 'denied'}})
        self.assertTrue(failed['activity']['failed'])

    def test_antigravity_stream_steps_share_the_activity_vocabulary(self):
        active = normalize(agy_step('tool', 'ACTIVE', tool='run_command', parameters={'CommandLine': 'ls -la'}))
        self.assertEqual(active['text'], 'Read · ls -la')
        self.assertEqual(active['activity']['classification'], 'Read')
        self.assertEqual(active['activity']['tool'], 'ls')
        self.assertEqual(active['activity']['phase'], 'call')
        done = normalize(agy_step('tool', 'DONE', tool='run_command', parameters={'CommandLine': 'ls -la'},
                                  output='total 8', duration=0.048))
        self.assertEqual(done['text'], 'Read · ls -la · 0.048s')
        self.assertEqual(done['activity']['phase'], 'result')
        self.assertEqual(done['activity']['call_id'], active['activity']['call_id'])
        read = normalize(agy_step('tool', 'ACTIVE', step_index=5, tool='view_file',
                                  parameters={'AbsolutePath': '/home/operator/projects/demo/app/page.tsx'}))
        self.assertEqual(read['text'], 'Read · read app/page.tsx')
        self.assertEqual(read['activity']['classification'], 'Read')
        self.assertEqual(read['activity']['tool'], 'view_file')
        edited = normalize(agy_step('tool', 'DONE', step_index=6, tool='write_to_file',
                                    parameters={'AbsolutePath': '/home/operator/projects/demo/docs/025_PLAN.md'}, output='saved'))
        self.assertEqual(edited['text'], 'Edit · edited docs/025_PLAN.md')
        self.assertEqual(edited['activity']['classification'], 'Edit')
        self.assertEqual(edited['activity']['tool'], 'write_to_file')
        self.assertEqual(edited['raw']['step_update']['step_index'], 6)
        renamed = normalize(agy_step('tool', 'DONE', step_index=7, tool='multi_replace_file_content',
                                     parameters={'TargetFile': '/home/operator/projects/demo/app.css'}))
        self.assertEqual(renamed['text'], 'Edit · edited app.css')
        self.assertEqual(renamed['activity']['classification'], 'Edit')
        self.assertEqual(renamed['activity']['tool'], 'multi_replace_file_content')

    def test_antigravity_non_tool_steps_stay_out_of_the_feed(self):
        for step_type in ('user_input', 'agent_response'):
            self.assertIsNone(normalize(agy_step(step_type, 'DONE', parameters={'text_delta': 'chunk'})))
        self.assertIsNone(normalize({'event': 'init', 'conversation_id': 'c1'}))

    def test_command_code_stream_tool_calls_use_the_shared_vocabulary(self):
        shell = normalize(cmd_event('tool_queued', 'shell_command', input={'command': 'git status', 'description': 'Check git state'}))
        self.assertEqual(shell['text'], 'Git · git status')
        self.assertEqual(shell['activity']['classification'], 'Git')
        self.assertEqual(shell['activity']['tool'], 'git')
        self.assertEqual(shell['activity']['phase'], 'call')
        self.assertEqual(shell['activity']['call_id'], 'call_1')
        self.assertEqual(normalize(cmd_event('tool_queued', 'read_file', input={'file_path': '/home/operator/projects/demo/app/page.tsx'}))['text'],
                         'Read · read app/page.tsx')
        self.assertEqual(normalize(cmd_event('tool_queued', 'read_file', input={'paths': ['/home/operator/projects/demo/lib/a.ts', '/home/operator/projects/demo/lib/b.ts']}))['text'],
                         'Read · read lib/a.ts')
        self.assertEqual(normalize(cmd_event('tool_queued', 'edit_file', input={'file_path': '/home/operator/projects/demo/app.css'}))['text'],
                         'Edit · edited app.css')
        self.assertEqual(normalize(cmd_event('tool_queued', 'read_directory', input={'path': '/home/operator/projects/demo/app/api'}))['text'],
                         'Read · read app/api')
        self.assertEqual(normalize(cmd_event('tool_queued', 'grep', input={'pattern': 'turnstile'}))['text'], 'Search · searched turnstile')

    def test_command_code_completions_and_stream_noise_stay_out_of_the_feed(self):
        self.assertIsNone(normalize(cmd_event('tool_completed', 'shell_command', result=[{'type': 'text', 'text': 'clean'}])))
        denied = normalize(cmd_event('tool_denied', 'shell_command'))
        self.assertEqual(denied['text'], 'Command · shell_command · failed')
        self.assertTrue(denied['activity']['failed'])
        for kind in ('run_start', 'turn_start', 'message_start', 'text_delta', 'thinking_delta', 'message_update',
                     'tool_running', 'tool_update', 'run_end', 'message_end', 'model_request_end'):
            self.assertIsNone(normalize(cmd_event(kind, delta='x', input={'command': 'ls'})), kind)

    def test_common_tools_classification_and_inputs(self):
        # Search tools: rg, fd, zg, grep, glob
        rg_call = normalize(call('exec_command', {'cmd': 'rg -n "hello" /src'}))
        self.assertEqual(rg_call['activity']['classification'], 'Search')
        self.assertEqual(rg_call['activity']['tool'], 'rg')

        fd_call = normalize(call('exec_command', {'cmd': 'fd -e py'}))
        self.assertEqual(fd_call['activity']['classification'], 'Search')
        self.assertEqual(fd_call['activity']['tool'], 'fd')

        zg_call = normalize(call('exec_command', {'cmd': 'zg search "query"'}))
        self.assertEqual(zg_call['activity']['classification'], 'Search')
        self.assertEqual(zg_call['activity']['tool'], 'zg')

        glob_call = normalize(call('glob', {'pattern': '**/*.js'}))
        self.assertEqual(glob_call['activity']['classification'], 'Search')
        self.assertEqual(glob_call['activity']['tool'], 'glob')

        # Search stays Search through pipes, redirects, quoted regex and `cd &&` chains.
        for command in ('rg -n "foo|bar" .', 'rg -n foo . | head', 'rg -n "class |def " app.py',
                        'rg foo > out.txt', 'rg -n "a" x.py 2>/dev/null', 'cd /repo && rg -n foo .',
                        'fd -e py | sort', 'zg query "x" | head'):
            with self.subTest(command=command):
                message = normalize(call('exec_command', {'cmd': command}))
                self.assertEqual(message['activity']['classification'], 'Search')
                self.assertIn(message['activity']['tool'], {'rg', 'fd', 'zg'})

        # Git tools
        git_call = normalize(call('exec_command', {'cmd': 'git checkout -b feature'}))
        self.assertEqual(git_call['activity']['classification'], 'Git')
        self.assertEqual(git_call['activity']['tool'], 'git')

        # Read tools
        view_call = normalize(call('view_file', {'AbsolutePath': '/foo/bar.txt'}))
        self.assertEqual(view_call['activity']['classification'], 'Read')
        self.assertEqual(view_call['activity']['tool'], 'view_file')

        # Edit tools
        edit_call = normalize(call('replace_file_content', {'TargetFile': '/foo/bar.txt'}))
        self.assertEqual(edit_call['activity']['classification'], 'Edit')
        self.assertEqual(edit_call['activity']['tool'], 'replace_file_content')

        # Additional tools: agent, question, browser, schedule, image
        agent_call = normalize(call('invoke_subagent', {'Role': 'Researcher'}))
        self.assertEqual(agent_call['activity']['classification'], 'Agent')

        q_call = normalize(call('ask_question', {'question': 'Proceed?'}))
        self.assertEqual(q_call['activity']['classification'], 'Question')

        browser_call = normalize(call('read_browser_page', {'Url': 'https://example.com'}))
        self.assertEqual(browser_call['activity']['classification'], 'Browser')

        sched_call = normalize(call('schedule', {'DurationSeconds': 60}))
        self.assertEqual(sched_call['activity']['classification'], 'Schedule')

        img_call = normalize(call('generate_image', {'Prompt': 'A sunrise'}))
        self.assertEqual(img_call['activity']['classification'], 'Image')

        # Output exclusion in activity input
        comp = completed('rg hello', output='line 1: hello\nline 2: hello world')
        norm_comp = normalize(comp)
        self.assertNotIn('line 1: hello', str(norm_comp['activity']['input']))


if __name__ == '__main__':
    unittest.main()
