import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hub_mcp_help as help_module
import hub_mcp_tools as tools

SERVER_INFO = {'name': 'agent-hub', 'version': '1.1', 'protocol_versions': ['2025-11-25']}
IDENTITY = {'uid': 'uid-one', 'email': 'fixture-1d11d3d8f5@example.test', 'scopes': ['hub:read', 'hub:write']}


def definitions():
    return list(tools.TOOL_DEFINITIONS)


class RegistryTests(unittest.TestCase):
    def test_every_definition_has_category(self):
        missing = [tool['name'] for tool in definitions() if not tool.get('category')]
        self.assertEqual(missing, [])
        extra = set(tools.TOOL_CATEGORIES) - {tool['name'] for tool in definitions()}
        self.assertEqual(extra, set())

    def test_every_definition_has_a_handler(self):
        dispatched_names = set()
        if tools.hub_mcp_workflow is not None:
            dispatched_names |= set(tools.hub_mcp_workflow.TOOL_NAMES)
        if tools.hub_mcp_workspace is not None:
            dispatched_names |= set(tools.hub_mcp_workspace.TOOL_NAMES)
        missing = [
            tool['name'] for tool in definitions()
            if not callable(getattr(tools.Tools, tool['name'], None))
            and tool['name'] not in dispatched_names
        ]
        self.assertEqual(missing, [])

    def test_names_are_unique_and_schemas_are_objects(self):
        names = [tool['name'] for tool in definitions()]
        self.assertEqual(len(names), len(set(names)))
        for tool in definitions():
            schema = tool['inputSchema']
            self.assertEqual(schema['type'], 'object', tool['name'])
            self.assertIsInstance(schema['properties'], dict, tool['name'])
            self.assertFalse(schema['additionalProperties'], tool['name'])
            for required in schema['required']:
                self.assertIn(required, schema['properties'], tool['name'])
            self.assertIn('hub:read', tool['scopes'], tool['name'])

    def test_new_insight_and_help_tools_are_read_only(self):
        for name in ('help_tools', 'get_tool_reference', 'get_guide', 'get_examples', 'get_capabilities',
                     'get_hub_overview', 'get_project_overview', 'get_project_git_status', 'get_agent_tree',
                     'get_agent_output', 'get_agent_usage', 'list_worktrees', 'get_worktree_diff',
                     'get_host_health'):
            definition = tools.TOOLS_BY_NAME[name]
            self.assertTrue(definition['annotations']['readOnlyHint'], name)
            self.assertEqual(definition['scopes'], ['hub:read'], name)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.help = help_module.Help(definitions, server_info=SERVER_INFO)

    def test_catalog_is_derived_from_the_registry(self):
        catalog = self.help.help_tools({'limit': 100})
        self.assertEqual(catalog['total'], len(definitions()))
        entries = {entry['name']: entry for entry in catalog['tools']}
        self.assertEqual(set(entries), {tool['name'] for tool in definitions()})
        for tool in definitions():
            entry = entries[tool['name']]
            self.assertEqual(entry['description'], tool['description'], tool['name'])
            self.assertEqual(entry['required'], tool['inputSchema']['required'], tool['name'])
            self.assertEqual(entry['scopes'], tool['scopes'], tool['name'])
            self.assertEqual(entry['category'], tool['category'], tool['name'])
            self.assertEqual(set(entry['parameters']), set(tool['inputSchema']['properties']), tool['name'])
        categories = {tool['category'] for tool in definitions()}
        self.assertEqual(set(catalog['categories']), categories)

    def test_catalog_filters_and_pages(self):
        read_only = self.help.help_tools({'read_only': True, 'limit': 100})
        self.assertTrue(all(entry['read_only'] for entry in read_only['tools']))
        page = self.help.help_tools({'limit': 3, 'offset': 2})
        self.assertEqual(len(page['tools']), 3)
        self.assertEqual(page['tools'][0]['name'], self.help.help_tools({'limit': 100})['tools'][2]['name'])
        worktrees = self.help.help_tools({'category': 'worktree'})
        self.assertEqual({entry['name'] for entry in worktrees['tools']}, {'list_worktrees', 'get_worktree_diff'})

    def test_revision_changes_when_a_schema_changes(self):
        revision = self.help.catalog_revision()
        changed = [dict(tool) for tool in definitions()]
        changed[0] = dict(changed[0])
        changed[0]['description'] = changed[0]['description'] + ' (changed)'
        other = help_module.Help(lambda: changed, server_info=SERVER_INFO)
        self.assertNotEqual(revision, other.catalog_revision())
        self.assertEqual(revision, help_module.Help(definitions, server_info=SERVER_INFO).catalog_revision())

    def test_docs_validate_against_live_registry(self):
        validation = self.help.validate()
        self.assertEqual(validation['errors'], [])
        self.assertTrue(validation['ok'])
        self.assertGreaterEqual(validation['guides'], 6)
        self.assertGreaterEqual(validation['examples'], 5)
        self.assertEqual(validation['tools_documented'], validation['tools'])

    def test_tool_reference_matches_schema(self):
        reference = self.help.get_tool_reference({'name': 'get_worktree_diff'})
        definition = tools.TOOLS_BY_NAME['get_worktree_diff']
        self.assertEqual(reference['input_schema'], definition['inputSchema'])
        self.assertEqual(reference['required'], ['conversation_id'])
        self.assertEqual(reference['effects'], ['Read-only: does not change Hub or host state.'])
        self.assertIn('release-review', reference['guides'])
        self.assertTrue(reference['examples'])
        for example in reference['examples']:
            self.assertEqual(help_module.validate_arguments(definition['inputSchema'], example['arguments']), [])

    def test_tool_reference_without_name_returns_every_tool(self):
        reference = self.help.get_tool_reference({})
        self.assertEqual(set(reference['tools']), {tool['name'] for tool in definitions()})

    def test_tool_reference_unknown_tool(self):
        with self.assertRaises(ValueError):
            self.help.get_tool_reference({'name': 'nope'})

    def test_guides_and_examples_read(self):
        listing = self.help.get_guide({})
        self.assertTrue(listing['docs_valid'])
        names = {guide['name'] for guide in listing['guides']}
        self.assertIn('overview', names)
        overview = self.help.get_guide({'name': 'overview'})
        self.assertEqual(overview['catalog_revision'], self.help.catalog_revision())
        self.assertTrue(overview['source'].startswith('docs/mcp/guides/'))
        self.assertIn('help_tools', overview['content'])
        examples = self.help.get_examples({})
        self.assertIn('spawn-and-monitor', {item['name'] for item in examples['examples']})
        example = self.help.get_examples({'name': 'spawn-and-monitor'})
        self.assertTrue(example['valid'])
        self.assertTrue(example['calls'])

    def test_unknown_guide_and_example(self):
        with self.assertRaises(ValueError):
            self.help.get_guide({'name': 'nope'})
        with self.assertRaises(ValueError):
            self.help.get_examples({'name': 'nope'})

    def test_capabilities_reports_features(self):
        capabilities = self.help.get_capabilities({})
        self.assertEqual(capabilities['server']['version'], '1.1')
        self.assertEqual(capabilities['catalog']['tools'], len(definitions()))
        self.assertTrue(capabilities['documentation']['valid'])
        self.assertEqual(capabilities['documentation']['errors'], [])
        self.assertTrue(capabilities['features']['help'])
        self.assertIn('hub:read', capabilities['scopes'])
        self.assertTrue(capabilities['deferred'])

    def test_capabilities_reflects_disabled_host_tools(self):
        enabled = [tool for tool in definitions() if tool['name'] not in {'read_file', 'write_file', 'search_files'}]
        help_instance = help_module.Help(lambda: enabled, server_info=SERVER_INFO,
                                         full_definitions=definitions)
        capabilities = help_instance.get_capabilities({})
        self.assertFalse(capabilities['features']['file_access'])
        self.assertTrue(capabilities['documentation']['valid'],
                        capabilities['documentation']['errors'])
        self.assertNotIn('read_file', {entry['name'] for entry in help_instance.help_tools({'limit': 50})['tools']})


class DriftDetectionTests(unittest.TestCase):
    def make_help(self, root: Path):
        return help_module.Help(definitions, docs_dir=str(root), server_info=SERVER_INFO)

    def test_unknown_tool_reference_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'guides').mkdir()
            (root / 'guides' / 'bad.md').write_text(
                '---\ntitle: Bad\nsummary: Bad guide\nupdated: 2026-10-31\n'
                'tools: ghost_tool\nboundaries: none\n---\n\nBody.\n', encoding='utf-8')
            validation = self.make_help(root).validate()
            self.assertFalse(validation['ok'])
            self.assertTrue(any('unknown tool ghost_tool' in error for error in validation['errors']))

    def test_stale_or_malformed_arguments_are_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'examples').mkdir()
            (root / 'examples' / 'bad.md').write_text(
                '---\ntitle: Bad\nsummary: Bad example\nupdated: 2026-10-31\nworkflow: bad\n'
                'tools: get_worktree_diff, list_projects\n---\n\n'
                '```mcp_call\n{"tool": "get_worktree_diff", "arguments": {"conversation_id": "x", "bogus": 5}}\n```\n\n'
                '```mcp_call\n{"tool": "list_projects", "arguments": {}}\n```\n', encoding='utf-8')
            validation = self.make_help(root).validate()
            self.assertFalse(validation['ok'])
            joined = '\n'.join(validation['errors'])
            self.assertIn('get_worktree_diff: unknown argument: bogus', joined)

    def test_missing_required_argument_is_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'examples').mkdir()
            (root / 'examples' / 'bad.md').write_text(
                '---\ntitle: Bad\nsummary: Bad example\nupdated: 2026-10-31\nworkflow: bad\n'
                'tools: get_project_git_status\n---\n\n'
                '```mcp_call\n{"tool": "get_project_git_status", "arguments": {}}\n```\n', encoding='utf-8')
            validation = self.make_help(root).validate()
            self.assertTrue(any('missing required argument: project_id' in error for error in validation['errors']))

    def test_example_tools_must_match_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'examples').mkdir()
            (root / 'examples' / 'bad.md').write_text(
                '---\ntitle: Bad\nsummary: Bad example\nupdated: 2026-10-31\nworkflow: bad\n'
                'tools: list_projects, get_capabilities\n---\n\n'
                '```mcp_call\n{"tool": "list_projects", "arguments": {}}\n```\n', encoding='utf-8')
            validation = self.make_help(root).validate()
            self.assertTrue(any('does not match calls' in error for error in validation['errors']))

    def test_stale_docs_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'guides').mkdir()
            (root / 'guides' / 'old.md').write_text(
                '---\ntitle: Old\nsummary: Old guide\nupdated: 2020-01-01\n'
                'tools: ' + ', '.join(tool['name'] for tool in definitions()) + '\nboundaries: none\n---\n\nBody.\n',
                encoding='utf-8')
            validation = self.make_help(root).validate()
            self.assertIn('old', validation['stale'])


class ArgumentValidationTests(unittest.TestCase):
    def test_types_required_unknown_enum_and_bounds(self):
        schema = {
            'type': 'object',
            'properties': {
                'name': {'type': 'string', 'enum': ['a', 'b']},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 5},
                'flag': {'type': 'boolean'},
            },
            'required': ['name'],
            'additionalProperties': False,
        }
        self.assertEqual(help_module.validate_arguments(schema, {'name': 'a', 'limit': 3, 'flag': True}), [])
        problems = help_module.validate_arguments(schema, {'name': 'c', 'limit': 9, 'flag': 1, 'extra': 1})
        self.assertIn('name must be one of [\'a\', \'b\']', problems)
        self.assertIn('limit must be at most 5', problems)
        self.assertIn('flag must be boolean', problems)
        self.assertIn('unknown argument: extra', problems)
        self.assertIn('missing required argument: name', help_module.validate_arguments(schema, {}))
        self.assertIn('limit must be an integer', help_module.validate_arguments(
            {'type': 'object', 'properties': {'limit': {'type': 'integer'}}}, {'limit': True}))

    def test_real_examples_validate(self):
        help_instance = help_module.Help(definitions, server_info=SERVER_INFO)
        for document in help_instance.examples():
            for call in document['calls']:
                schema = tools.TOOLS_BY_NAME[call['tool']]['inputSchema']
                self.assertEqual(help_module.validate_arguments(schema, call['arguments']), [],
                                 f'{document["name"]} {call["tool"]}')


class ToolCallRoutingTests(unittest.TestCase):
    def test_help_handlers_route_through_tools(self):
        class FakeHub:
            def request(self, method, path, payload=None):
                raise AssertionError('help tools must not call the Hub')

        instance = tools.Tools(FakeHub(), server_info=SERVER_INFO)
        catalog = tools.call_tool(instance, 'help_tools', {'limit': 5}, IDENTITY)
        self.assertEqual(catalog['total'], len(instance.definitions()))
        capabilities = tools.call_tool(instance, 'get_capabilities', {}, IDENTITY)
        self.assertTrue(capabilities['features']['help'])
        guide = tools.call_tool(instance, 'get_guide', {'name': 'overview'}, IDENTITY)
        self.assertIn('Agent Hub', guide['title'] + guide['content'])
        reference = tools.call_tool(instance, 'get_tool_reference', {'name': 'help_tools'}, IDENTITY)
        self.assertEqual(reference['name'], 'help_tools')


if __name__ == '__main__':
    unittest.main()
