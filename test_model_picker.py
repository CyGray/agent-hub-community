import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent-harness"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import conversations


class ModelPickerCatalogTests(unittest.TestCase):
    def test_catalog_carries_advertised_reasoning_levels(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'models.json'
            path.write_text(json.dumps({'models': [{
                'slug': 'gpt-6.1-sol', 'display_name': 'GPT-6.1 Sol', 'visibility': 'list',
                'supported_reasoning_levels': [{'effort': 'low'}, {'effort': 'high'}, {'effort': 'max'}, None, {}],
            }]}))
            with mock.patch.object(conversations, 'MODEL_CACHE_PATH', path), \
                 mock.patch.object(conversations, '_models', None), \
                 mock.patch.object(conversations.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='')):
                model = conversations.model_options()['codex'][0]
            self.assertEqual(model['reasoning_efforts'], ['low', 'high', 'max'])

    def test_agent_catalog_exposes_real_graduations(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            (cache / 'catalog-test.json').write_text(json.dumps({'body': {'data': [
                {'id': 'deepseek/reasoner', 'reasoningEfforts': ['off', 'high', 'max']},
            ]}}))
            def run(command, **kwargs):
                text = 'deepseek/reasoner Reasoning model' if '--list-models' in command else 'gemini-flash-high\tGemini Flash (High)\ngemini-flash-low\tGemini Flash (Low)'
                return mock.Mock(returncode=0, stdout=text)
            with mock.patch.object(conversations, '_models', None), \
                 mock.patch.object(conversations, 'CMD_MODEL_CACHE_DIR', cache), \
                 mock.patch.object(conversations.harness, 'agent_executable', side_effect=lambda agent: agent), \
                 mock.patch.object(conversations.subprocess, 'run', side_effect=run):
                models = conversations.model_options()
            self.assertEqual(models['cmd'][0]['reasoning_efforts'], ['off', 'high', 'max'])
            self.assertEqual(models['claude'][0]['reasoning_efforts'], ['low', 'medium', 'high', 'xhigh', 'max'])
            self.assertEqual(models['agy'][0]['effort_models']['low'], 'gemini-flash-low')

    def test_terminal_launches_keep_agent_effort(self):
        import importlib.machinery
        import importlib.util
        import os
        source = os.environ.get('SAGENT_SOURCE', str(Path.home() / '.local/bin/sagent'))
        loader = importlib.machinery.SourceFileLoader('settings_sagent', source)
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        with mock.patch.object(module, 'executable', side_effect=lambda agent: '/bin/' + agent):
            for agent, effort in [('claude', 'xhigh'), ('cmd', 'off')]:
                command = module.agent_command(agent, 'test', 'native-id', 'safe', 'model', effort)
                self.assertEqual(command[command.index('--effort') + 1], effort)


if __name__ == '__main__':
    unittest.main()
