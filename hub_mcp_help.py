"""Self-describing help for the Agent Hub MCP connector.

The catalog is derived from the live tool registry on every request, so a tool
added to `TOOL_DEFINITIONS` appears here with the same name, description and
JSON schema that `tools/list` returns. Guides and workflow examples are
human-maintained Markdown under `docs/mcp/`; their tool lists and every
`mcp_call` block are validated against the registry, and a registry tool that
no guide mentions fails validation on purpose.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from pathlib import Path

DOCS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs', 'mcp')
GUIDE_DIR = 'guides'
EXAMPLE_DIR = 'examples'
STALE_DAYS = 90
MAX_GUIDES = 100
MAX_CONTENT = 60_000
MAX_REFERENCE_EXAMPLES = 5

GUIDE_FIELDS = ('title', 'summary', 'updated', 'tools', 'boundaries')
EXAMPLE_FIELDS = ('title', 'summary', 'updated', 'workflow', 'tools')

DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,60}$')
CALL_RE = re.compile(r'```mcp_call\n(.*?)```', re.DOTALL)
FRONT_MATTER_RE = re.compile(r'^---\n(.*?)\n---\n', re.DOTALL)

TYPE_CHECKS = {
    'string': (str,),
    'boolean': (bool,),
    'integer': (int,),
    'number': (int, float),
    'object': (dict,),
    'array': (list,),
}


class DocError(ValueError):
    pass


def _parse_doc(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding='utf-8')
    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise DocError('missing front matter')
    meta = {}
    for line in match.group(1).splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition(':')
        if not separator:
            raise DocError(f'invalid front matter line: {line.strip()[:60]}')
        meta[key.strip()] = value.strip()
    return meta, text[match.end():]


def _tool_list(value: str) -> list[str]:
    return [name.strip() for name in (value or '').split(',') if name.strip()]


def _calls(body: str) -> list[dict]:
    output = []
    for raw in CALL_RE.findall(body):
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise DocError(f'mcp_call block is not JSON: {error}')
        if not isinstance(value, dict) or not isinstance(value.get('tool'), str):
            raise DocError('mcp_call block needs a "tool" string')
        arguments = value.get('arguments', {})
        if not isinstance(arguments, dict):
            raise DocError('mcp_call arguments must be an object')
        output.append({'tool': value['tool'], 'arguments': arguments})
    return output


def validate_arguments(schema: dict, arguments: dict) -> list[str]:
    """Validate a call's arguments against a tool's JSON schema.

    Deliberately small: enough to catch a stale example after a schema change
    (renamed/added required argument, wrong type, unknown key) without
    embedding a general JSON Schema engine in the gateway.
    """
    errors = []
    properties = schema.get('properties') or {}
    for name in schema.get('required') or []:
        if name not in arguments:
            errors.append(f'missing required argument: {name}')
    if schema.get('additionalProperties') is False:
        for name in arguments:
            if name not in properties:
                errors.append(f'unknown argument: {name}')
    for name, value in arguments.items():
        prop = properties.get(name)
        if not isinstance(prop, dict):
            continue
        expected = prop.get('type')
        if expected == 'integer' and isinstance(value, bool):
            errors.append(f'{name} must be an integer')
            continue
        checks = TYPE_CHECKS.get(expected)
        if checks and not isinstance(value, checks):
            errors.append(f'{name} must be {expected}')
            continue
        options = prop.get('enum')
        if options is not None and value not in options:
            errors.append(f'{name} must be one of {options}')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 'minimum' in prop and value < prop['minimum']:
                errors.append(f'{name} must be at least {prop["minimum"]}')
            if 'maximum' in prop and value > prop['maximum']:
                errors.append(f'{name} must be at most {prop["maximum"]}')
    return errors


def _read_docs(directory: Path, kind: str) -> list[dict]:
    if not directory.is_dir():
        return []
    documents = []
    for path in sorted(directory.glob('*.md')):
        try:
            meta, body = _parse_doc(path)
        except (OSError, DocError) as error:
            documents.append({'name': path.stem, 'path': path, 'error': str(error), 'meta': {}, 'body': ''})
            continue
        documents.append({
            'name': path.stem,
            'kind': kind,
            'path': path,
            'meta': meta,
            'body': body,
            'tools': _tool_list(meta.get('tools', '')),
            'calls': [],
            'error': None,
        })
        try:
            documents[-1]['calls'] = _calls(body)
        except DocError as error:
            documents[-1]['error'] = str(error)
    return documents


def _bound(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + '\n[truncated]'


def _first_sentence(text: str) -> str:
    text = (text or '').strip()
    for separator in ('. ', '.\n'):
        index = text.find(separator)
        if index != -1:
            return text[:index + 1]
    return text


class Help:
    """The live catalog plus validated human-maintained documentation."""

    def __init__(self, definitions, docs_dir: str = DOCS_DIR, server_info: dict | None = None,
                 full_definitions=None):
        self._definitions = definitions
        self._full_definitions = full_definitions
        self.docs_dir = Path(docs_dir)
        self.server_info = dict(server_info or {})
        self._cache = {}
        self._cache_lock = None

    # -- catalog -------------------------------------------------------

    def definitions(self) -> list[dict]:
        return list(self._definitions() or [])

    def registry(self) -> list[dict]:
        """Every defined tool, including ones disabled for this deployment.

        Documentation is validated against this registry so a guide may
        describe `read_file` even when file access is switched off; the
        catalog shown by help_tools still reflects only callable tools.
        """
        source = self._full_definitions or self._definitions
        return list(source() or [])

    def catalog_revision(self) -> str:
        rows = [
            [tool['name'], tool.get('description', ''), tool.get('inputSchema'), tool.get('scopes', [])]
            for tool in sorted(self.definitions(), key=lambda item: item['name'])
        ]
        return hashlib.sha256(json.dumps(rows, sort_keys=True).encode('utf-8')).hexdigest()[:16]

    def _entry(self, tool: dict) -> dict:
        annotations = tool.get('annotations') or {}
        schema = tool.get('inputSchema') or {}
        parameters = {}
        for name, prop in (schema.get('properties') or {}).items():
            prop = prop if isinstance(prop, dict) else {}
            item = {'type': prop.get('type'), 'description': prop.get('description', '')}
            for key in ('enum', 'minimum', 'maximum'):
                if key in prop:
                    item[key] = prop[key]
            parameters[name] = item
        return {
            'name': tool['name'],
            'category': tool.get('category') or 'other',
            'summary': _first_sentence(tool.get('description', '')),
            'description': tool.get('description', ''),
            'read_only': bool(annotations.get('readOnlyHint')),
            'destructive': bool(annotations.get('destructiveHint')),
            'open_world': bool(annotations.get('openWorldHint')),
            'scopes': list(tool.get('scopes') or []),
            'required': list(schema.get('required') or []),
            'parameters': parameters,
        }

    def _docs(self, kind: str, directory: str) -> list[dict]:
        base = self.docs_dir / directory
        signature = []
        if base.is_dir():
            for path in sorted(base.glob('*.md')):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                signature.append((str(path), stat.st_mtime_ns, stat.st_size))
        key = (kind, tuple(signature))
        cached = self._cache.get(kind)
        if cached and cached[0] == key:
            return cached[1]
        documents = _read_docs(base, kind)
        self._cache[kind] = (key, documents)
        return documents

    def guides(self) -> list[dict]:
        return self._docs('guide', GUIDE_DIR)

    def examples(self) -> list[dict]:
        return self._docs('example', EXAMPLE_DIR)

    # -- validation ----------------------------------------------------

    def validate(self) -> dict:
        """Check every guide and example against the live registry."""
        errors = []
        definitions = {tool['name']: tool for tool in self.registry()}
        referenced = set()
        seen = set()
        today = datetime.date.today()
        freshness = []
        for kind, documents, fields in (
            ('guide', self.guides(), GUIDE_FIELDS),
            ('example', self.examples(), EXAMPLE_FIELDS),
        ):
            for document in documents:
                label = f'{kind} {document["name"]}'
                if not SLUG_RE.match(document['name']):
                    errors.append(f'{label}: filename must be a lowercase slug')
                if document['name'] in seen:
                    errors.append(f'{label}: duplicate name')
                seen.add(document['name'])
                if document['error']:
                    errors.append(f'{label}: {document["error"]}')
                    continue
                meta = document['meta']
                for field in fields:
                    if not meta.get(field):
                        errors.append(f'{label}: missing {field}')
                updated = meta.get('updated', '')
                if updated and not DATE_RE.match(updated):
                    errors.append(f'{label}: updated must be YYYY-MM-DD')
                elif updated:
                    try:
                        age = (today - datetime.date.fromisoformat(updated)).days
                        freshness.append((document['name'], age))
                    except ValueError:
                        errors.append(f'{label}: updated is not a real date')
                declared = set(document['tools'])
                for name in sorted(declared):
                    if name not in definitions:
                        errors.append(f'{label}: unknown tool {name}')
                used = set()
                for call in document['calls']:
                    name = call['tool']
                    used.add(name)
                    tool = definitions.get(name)
                    if tool is None:
                        errors.append(f'{label}: mcp_call uses unknown tool {name}')
                        continue
                    for problem in validate_arguments(tool.get('inputSchema') or {}, call['arguments']):
                        errors.append(f'{label}: {name}: {problem}')
                if kind == 'example':
                    if used and used != declared:
                        errors.append(
                            f'{label}: tools metadata {sorted(declared)} does not match calls {sorted(used)}')
                referenced |= declared | used
        missing = sorted(set(definitions) - referenced)
        if missing:
            errors.append('no guide or example mentions: ' + ', '.join(missing))
        stale = sorted(name for name, age in freshness if age > STALE_DAYS)
        return {
            'ok': not errors,
            'errors': errors[:50],
            'guides': len(self.guides()),
            'examples': len(self.examples()),
            'tools': len(definitions),
            'tools_documented': len(referenced & set(definitions)),
            'stale': stale,
            'docs_updated': max((meta['updated'] for meta in (d['meta'] for d in self.guides() + self.examples())
                                 if DATE_RE.match(meta.get('updated', ''))), default=''),
        }

    # -- tools ---------------------------------------------------------

    def help_tools(self, args: dict) -> dict:
        definitions = [self._entry(tool) for tool in self.definitions()]
        query = str(args.get('query') or '').strip().lower()
        category = str(args.get('category') or '').strip().lower()
        read_only = args.get('read_only')
        limit = max(1, min(int(args.get('limit') or 50), MAX_GUIDES))
        offset = max(0, int(args.get('offset') or 0))
        selected = []
        for entry in definitions:
            if category and entry['category'] != category:
                continue
            if read_only is True and not entry['read_only']:
                continue
            if read_only is False and entry['read_only']:
                continue
            if query and query not in (entry['name'] + ' ' + entry['description']).lower():
                continue
            selected.append(entry)
        categories = {}
        for entry in definitions:
            categories[entry['category']] = categories.get(entry['category'], 0) + 1
        page = selected[offset:offset + limit]
        return {
            'tools': page,
            'total': len(selected),
            'offset': offset,
            'limit': limit,
            'has_more': offset + len(page) < len(selected),
            'categories': dict(sorted(categories.items())),
            'catalog_revision': self.catalog_revision(),
            'hint': 'Call get_tool_reference for exact schema and effects, get_guide for workflows, get_examples for validated calls.',
        }

    def get_tool_reference(self, args: dict) -> dict:
        name = str(args.get('name') or '').strip()
        definitions = {tool['name']: tool for tool in self.definitions()}
        if not name:
            return {
                'tools': {tool['name']: self._entry(tool) for tool in definitions.values()},
                'catalog_revision': self.catalog_revision(),
            }
        tool = definitions.get(name)
        if tool is None:
            close = [candidate for candidate in definitions if name.lower() in candidate.lower()]
            raise ValueError(f'Unknown tool: {name}' + (f'; did you mean {close[:3]}?' if close else ''))
        entry = self._entry(tool)
        entry['input_schema'] = tool.get('inputSchema')
        effects = ['Read-only: does not change Hub or host state.'] if entry['read_only'] else [
            'Writes: can change Hub state' + (' or host files' if name in {'write_file', 'run_command'} else '') + '.']
        if entry['destructive']:
            effects.append('Destructive: can interrupt or remove work; confirm before calling.')
        if entry['open_world']:
            effects.append('Open world: may reach external hosts or the network.')
        entry['effects'] = effects
        entry['auth'] = {'scopes': entry['scopes']}
        entry['guides'] = [d['name'] for d in self.guides() if name in d['tools']]
        entry['examples'] = []
        for document in self.examples():
            for call in document['calls']:
                if call['tool'] == name and len(entry['examples']) < MAX_REFERENCE_EXAMPLES:
                    entry['examples'].append({
                        'example': document['name'],
                        'title': document['meta'].get('title', ''),
                        'arguments': call['arguments'],
                    })
        entry['catalog_revision'] = self.catalog_revision()
        return entry

    def get_guide(self, args: dict) -> dict:
        name = str(args.get('name') or '').strip()
        documents = self.guides()
        revision = self.catalog_revision()
        validation = self.validate()
        if not name:
            limit = max(1, min(int(args.get('limit') or 20), MAX_GUIDES))
            offset = max(0, int(args.get('offset') or 0))
            items = [
                {
                    'name': document['name'],
                    'title': document['meta'].get('title', ''),
                    'summary': document['meta'].get('summary', ''),
                    'updated': document['meta'].get('updated', ''),
                    'tools': document['tools'],
                    'source': f'docs/mcp/{GUIDE_DIR}/{document["name"]}.md',
                }
                for document in documents[offset:offset + limit]
            ]
            return {
                'guides': items,
                'total': len(documents),
                'offset': offset,
                'examples': len(self.examples()),
                'docs_valid': validation['ok'],
                'docs_errors': validation['errors'],
                'docs_updated': validation['docs_updated'],
                'catalog_revision': revision,
            }
        document = next((item for item in documents if item['name'] == name), None)
        if document is None:
            names = [item['name'] for item in documents]
            raise ValueError(f'Unknown guide: {name}; available: {", ".join(names)}')
        if document['error']:
            raise ValueError(f'Guide {name} is unreadable: {document["error"]}')
        return {
            'name': document['name'],
            'title': document['meta'].get('title', ''),
            'summary': document['meta'].get('summary', ''),
            'updated': document['meta'].get('updated', ''),
            'boundaries': document['meta'].get('boundaries', ''),
            'tools': document['tools'],
            'content': _bound(document['body'].strip(), MAX_CONTENT),
            'source': f'docs/mcp/{GUIDE_DIR}/{document["name"]}.md',
            'catalog_revision': revision,
            'stale': document['name'] in validation['stale'],
        }

    def get_examples(self, args: dict) -> dict:
        name = str(args.get('name') or args.get('workflow') or '').strip()
        documents = self.examples()
        validation = self.validate()
        revision = self.catalog_revision()
        if not name:
            limit = max(1, min(int(args.get('limit') or 20), MAX_GUIDES))
            offset = max(0, int(args.get('offset') or 0))
            items = [
                {
                    'name': document['name'],
                    'title': document['meta'].get('title', ''),
                    'summary': document['meta'].get('summary', ''),
                    'workflow': document['meta'].get('workflow', ''),
                    'updated': document['meta'].get('updated', ''),
                    'tools': document['tools'],
                    'calls': len(document['calls']),
                    'source': f'docs/mcp/{EXAMPLE_DIR}/{document["name"]}.md',
                }
                for document in documents[offset:offset + limit]
            ]
            return {
                'examples': items,
                'total': len(documents),
                'offset': offset,
                'docs_valid': validation['ok'],
                'docs_errors': validation['errors'],
                'catalog_revision': revision,
            }
        document = next((item for item in documents if item['name'] == name), None)
        if document is None:
            names = [item['name'] for item in documents]
            raise ValueError(f'Unknown example: {name}; available: {", ".join(names)}')
        if document['error']:
            raise ValueError(f'Example {name} is unreadable: {document["error"]}')
        definitions = {tool['name']: tool for tool in self.definitions()}
        problems = []
        for call in document['calls']:
            tool = definitions.get(call['tool'])
            if tool is None:
                problems.append(f'unknown tool {call["tool"]}')
                continue
            problems += [f'{call["tool"]}: {problem}' for problem in
                         validate_arguments(tool.get('inputSchema') or {}, call['arguments'])]
        return {
            'name': document['name'],
            'title': document['meta'].get('title', ''),
            'summary': document['meta'].get('summary', ''),
            'workflow': document['meta'].get('workflow', ''),
            'updated': document['meta'].get('updated', ''),
            'tools': document['tools'],
            'calls': document['calls'],
            'content': _bound(document['body'].strip(), MAX_CONTENT),
            'source': f'docs/mcp/{EXAMPLE_DIR}/{document["name"]}.md',
            'catalog_revision': revision,
            'valid': not problems,
            'problems': problems,
        }

    def get_capabilities(self, args: dict) -> dict:
        definitions = self.definitions()
        names = {tool['name'] for tool in definitions}
        validation = self.validate()
        categories = {}
        for tool in definitions:
            category = tool.get('category') or 'other'
            categories[category] = categories.get(category, 0) + 1
        return {
            'server': {
                'name': self.server_info.get('name', 'agent-hub'),
                'version': self.server_info.get('version', ''),
                'protocol_versions': list(self.server_info.get('protocol_versions') or []),
                'transport': 'streamable-http',
            },
            'catalog': {
                'tools': len(definitions),
                'revision': self.catalog_revision(),
                'categories': dict(sorted(categories.items())),
            },
            'features': {
                'help': True,
                'code_mode': bool(self.server_info.get('code_mode', False)),
                'guides': len(self.guides()),
                'examples': len(self.examples()),
                'conversations': 'list_conversations' in names,
                'orchestration': 'start_conversation' in names,
                'insights': 'get_hub_overview' in names,
                'file_access': 'read_file' in names,
                'shell_access': 'run_command' in names,
                'project_files': {'list_files', 'edit_file'} <= names,
                'codegraph': {'get_codegraph', 'get_codegraph_status'} <= names,
                'coding_workspaces': 'create_coding_workspace' in names,
            },
            'scopes': sorted({scope for tool in definitions for scope in tool.get('scopes') or []}),
            'documentation': {
                'valid': validation['ok'],
                'errors': validation['errors'],
                'updated': validation['docs_updated'],
                'stale': validation['stale'],
                'coverage': f'{validation["tools_documented"]}/{validation["tools"]} tools referenced',
            },
            'deferred': [
                'get_test_results: the Hub does not store structured test outcomes; read agent output instead.',
                'MCP resources and prompts: tools are the cross-client surface; resources may follow.',
                'Worktree deletion or cleanup: deliberately unavailable; list_worktrees is read-only.',
            ],
        }
