"""Documentation integration checks for AGENTS.md and docs/mcp/.

Validates the repository's documentation front matter and mcp_call blocks
offline, and — when the deployed checkout is present — the live MCP help
catalog against the real tool registry.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from tools.deploy_metadata import DEFAULT_DEPLOY_ROOT, probe_capabilities  # noqa: E402

FRONT_MATTER_RE = re.compile(r'^---\n(.*?)\n---\n', re.DOTALL)
CALL_RE = re.compile(r'```mcp_call\n(.*?)```', re.DOTALL)
SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,60}$')
GUIDE_FIELDS = ('title', 'summary', 'updated', 'tools', 'boundaries')
EXAMPLE_FIELDS = ('title', 'summary', 'updated', 'workflow', 'tools')


def parse_doc(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding='utf-8')
    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise AssertionError(f'{path.name}: missing front matter')
    meta = {}
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(':')
        if not separator:
            raise AssertionError(f'{path.name}: invalid front matter line {line!r}')
        meta[key.strip()] = value.strip()
    return meta, text[match.end():]


def documents(directory: Path) -> list[Path]:
    return sorted(directory.glob('*.md')) if directory.is_dir() else []


class AgentsContractTests(unittest.TestCase):
    def test_agents_md_exists_and_links_the_contract_docs(self):
        text = (ROOT / 'AGENTS.md').read_text(encoding='utf-8')
        for reference in ('docs/mcp/README.md', 'docs/deployment-metadata.md'):
            self.assertIn(reference, text)
        self.assertIn('hub_mcp_tools.TOOL_DEFINITIONS', text)
        self.assertIn('tools/deploy_metadata.py', text)

    def test_readme_documents_layout_and_commands(self):
        text = (ROOT / 'docs/mcp/README.md').read_text(encoding='utf-8')
        self.assertIn('guides/', text)
        self.assertIn('examples/', text)
        self.assertIn('```mcp_call', text)
        self.assertIn('test_hub_mcp_help', text)
        self.assertIn('docs/deployment-metadata.md', text)


class DocStructureTests(unittest.TestCase):
    def test_guides_have_required_front_matter(self):
        for path in documents(ROOT / 'docs/mcp/guides'):
            with self.subTest(guide=path.name):
                meta, body = parse_doc(path)
                self.assertRegex(path.stem, SLUG_RE.pattern)
                for field in GUIDE_FIELDS:
                    self.assertTrue(meta.get(field), f'{path.name}: missing {field}')
                self.assertRegex(meta['updated'], r'^\d{4}-\d{2}-\d{2}$')
                dt.date.fromisoformat(meta['updated'])
                self.assertTrue(body.strip())

    def test_examples_have_required_front_matter_and_matching_calls(self):
        for path in documents(ROOT / 'docs/mcp/examples'):
            with self.subTest(example=path.name):
                meta, body = parse_doc(path)
                self.assertRegex(path.stem, SLUG_RE.pattern)
                for field in EXAMPLE_FIELDS:
                    self.assertTrue(meta.get(field), f'{path.name}: missing {field}')
                dt.date.fromisoformat(meta['updated'])
                declared = {name.strip() for name in meta['tools'].split(',') if name.strip()}
                used = set()
                for raw in CALL_RE.findall(body):
                    value = json.loads(raw)
                    self.assertIsInstance(value, dict)
                    self.assertIsInstance(value.get('tool'), str)
                    self.assertIsInstance(value.get('arguments', {}), dict)
                    used.add(value['tool'])
                self.assertTrue(used, f'{path.name}: no mcp_call blocks')
                self.assertEqual(declared, used, f'{path.name}: tools metadata does not match calls')


class LiveCatalogTests(unittest.TestCase):
    """Validate the deployed catalog when this host has a deployment."""

    def setUp(self):
        if not (Path(DEFAULT_DEPLOY_ROOT) / 'hub_mcp_tools.py').is_file():
            self.skipTest('no deployed gateway on this host')
        self.capabilities = probe_capabilities(Path(DEFAULT_DEPLOY_ROOT))

    def test_deployed_registry_is_available(self):
        self.assertTrue(self.capabilities.get('available'), self.capabilities.get('reason'))
        self.assertGreater(self.capabilities['catalog']['tools'], 0)
        self.assertTrue(self.capabilities['catalog']['revision'])

    def test_deployed_documentation_validates_and_covers_every_tool(self):
        documentation = self.capabilities['documentation']
        self.assertTrue(documentation['valid'], documentation['errors'])
        self.assertEqual(documentation['errors'], [])
        covered, total = documentation['coverage'].split()[0].split('/')
        self.assertEqual(covered, total, documentation['coverage'])
        self.assertRegex(documentation['updated'], r'^\d{4}-\d{2}-\d{2}$')


if __name__ == '__main__':
    unittest.main()
