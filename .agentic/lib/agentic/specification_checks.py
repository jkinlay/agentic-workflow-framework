"""Bounded, offline and read-only specification mechanical checks.

Candidate text is data. This module grants no review, execution or acceptance
authority. No reference retrieval, repository discovery or example execution.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import unquote, urlsplit

try:
    from jsonschema import Draft202012Validator, FormatChecker
    from referencing import Registry, Resource
    TOOLING_AVAILABLE = True
except ImportError:
    TOOLING_AVAILABLE = False

from . import ValidationError
from .safeio import Tree, relative_parts

MAX_FILE = 1024 * 1024
MAX_TOTAL = 8 * MAX_FILE
MAX_DEPTH = 48
MAX_NODES = 20000
MAX_SCHEMAS = 32
MAX_SCHEMA_BYTES = 65536
HEADINGS = ('Profile', 'Problem', 'Scope', 'Design', 'Requirements', 'Tests',
            'Work items', 'Traceability', 'Glossary', 'Evidence', 'Decisions',
            'Schemas and examples', 'References', 'Delivery')
CHECKS = ('SC-INPUT', 'SC-FORMAT', 'SC-IDS', 'SC-TRACE', 'SC-WORK',
          'SC-GLOSSARY', 'SC-SCHEMAS', 'SC-DIGESTS', 'SC-LINKS', 'SC-EXTERNAL')
TRACE_CHECKS = {'SC-IDS', 'SC-TRACE', 'SC-WORK'}
# Fixed normative grammar vocabulary; sentence starts receive no exemption.
GRAMMAR = frozenset(('SHALL', 'SHOULD', 'MUST', 'MAY', 'NOT', 'AND', 'OR'))
ID_PATTERN = r'(?:REQ|TEST|WI|COMP)-[0-9]{3,}'
ANCHOR = re.compile(r'<a id="([A-Za-z][A-Za-z0-9_-]*)"></a>')


class InputLimit(ValueError):
    """A bounded evaluation cannot be represented as completed clean checks."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def bounded_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            key.encode('utf-8')
            if key in result:
                raise ValueError('duplicate JSON key')
            result[key] = value
        return result
    def nonfinite(_):
        raise ValueError('nonfinite JSON number')
    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=nonfinite)
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > MAX_DEPTH or count > MAX_NODES:
            raise ValueError('JSON complexity bound')
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, float):
            import math
            if not math.isfinite(item):
                raise ValueError('nonfinite JSON number')
        elif isinstance(item, str):
            item.encode('utf-8')  # Reject unpaired surrogates before reporting.
    return value


def safe_path(value, *, scope=False):
    if not isinstance(value, str) or unicodedata.normalize('NFKC', value) != value:
        raise ValueError('ambiguous path')
    if '~' in value or '%' in value or any(ord(c) > 127 for c in value):
        raise ValueError('path alias')
    if scope:
        # Only complete wildcard components, no negation or glob character classes.
        value = '/'.join('awf-wildcard' if part in ('*', '**') else part
                         for part in value.split('/'))
    relative_parts(value)


def fences(text):
    """Exact backtick fences only; return prose with fence lines removed."""
    blocks, prose, current, payload = {}, [], None, []
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip('\r\n')
        if stripped.startswith('~~~') or re.match(r'^\s+(```|~~~)', stripped):
            raise ValueError('ambiguous fence')
        if current is None:
            if stripped.startswith('```'):
                match = re.fullmatch(r'```(awf-spec-json|awf-schema-json|awf-example-json)(?: ([A-Za-z][A-Za-z0-9_-]*))?', stripped)
                if not match:
                    raise ValueError('unsupported fence')
                kind, name = match.groups()
                if (kind == 'awf-spec-json') != (name is None):
                    raise ValueError('invalid fence label')
                name = name or 'specification'
                if name in blocks:
                    raise ValueError('duplicate fence label')
                current = (kind, name)
                payload = []
            else:
                prose.append(line)
        elif stripped == '```':
            kind, name = current
            raw = ''.join(payload).encode('utf-8')
            if b'\r' in raw or not raw.endswith(b'\n'):
                raise ValueError('block bytes must be LF with terminal newline')
            blocks[name] = (kind, raw, bounded_json(raw))
            current = None
            prose.append('\n')
        elif stripped.startswith('```'):
            raise ValueError('nested fence')
        else:
            payload.append(line)
    if current is not None or sum(b[0] == 'awf-spec-json' for b in blocks.values()) != 1:
        raise ValueError('exactly one specification fence required')
    return blocks, ''.join(prose)


def anchors(text):
    return ANCHOR.findall(text)


def rendered_regions(text):
    """Mask inert Markdown regions; refuse syntax outside this bounded subset.

    Preserve whitespace and line boundaries so removing code/comments cannot
    manufacture a link, heading or anchor from adjacent rendered fragments.
    Block containers, other raw HTML and escapes need a fuller Markdown parser;
    they must fail closed rather than supply apparent targets or hide sources.
    """
    output, fence, inline, comment = [], None, None, False
    comment_block, boundary = False, True
    for line in text.splitlines(keepends=True):
        masked = ''.join('\n' if c == '\n' else ' ' for c in line)
        if fence is not None:
            if re.fullmatch(r' {0,3}' + re.escape(fence[0]) + '{' + str(fence[1])
                            + r',}[ \t]*(?:\r?\n)?', line):
                fence = None
            output.append(masked)
            boundary = True
            continue
        if not comment and inline is None:
            if re.match(r' {0,3}(?:>|[-+*][ \t]|[0-9]+[.)][ \t])', line):
                raise ValueError('unsupported Markdown container')
            if re.match(r'(?: {4}| {0,3}\t)', line):
                if not boundary:
                    raise ValueError('ambiguous indented continuation')
                output.append(masked)
                continue
            opening = re.match(r' {0,3}(`{3,}|~{3,})([^\r\n]*)', line)
            if opening:
                marker, info = opening.groups()
                if marker[0] == '`' and '`' in info:
                    raise ValueError('ambiguous fence info')
                fence = (marker[0], len(marker))
                output.append(masked)
                boundary = True
                continue
        visible, index = [], 0
        while index < len(line):
            if comment:
                end = line.find('-->', index)
                nested = line.find('<!--', index)
                if nested >= 0 and (end < 0 or nested < end):
                    raise ValueError('nested HTML comment')
                if end < 0:
                    visible.append(masked[index:])
                    break
                if comment_block and line[end + 3:].strip():
                    raise ValueError('ambiguous comment block ending')
                visible.append(masked[index:end + 3])
                index, comment = end + 3, False
            elif inline is not None:
                run = re.search(r'`+', line[index:])
                if run is None:
                    visible.append(masked[index:])
                    break
                end = index + run.end()
                visible.append(masked[index:end])
                if len(run[0]) == inline:
                    inline = None
                index = end
            elif line.startswith('<!--', index):
                comment_block = not line[:index].strip()
                visible.append(masked[index:index + 4])
                index, comment = index + 4, True
            elif line[index] == '`':
                run = re.match(r'`+', line[index:])[0]
                inline = len(run)
                visible.append(' ' * inline)
                index += inline
            else:
                if line[index] == '\\' and re.match(r'[!"#$%&\'()*+,\-./:;<=>?@\[\]\\^_`{|}~]', line[index + 1:index + 2]):
                    raise ValueError('unsupported Markdown escape')
                if line[index] == '<' and re.match(r'[A-Za-z/!?]', line[index + 1:index + 2]):
                    anchor = ANCHOR.match(line, index)
                    if anchor:
                        visible.append(anchor[0])
                        index = anchor.end()
                        continue
                    # Angle-bracket reference destinations remain supported.
                    if re.match(r'<[A-Za-z][A-Za-z0-9-]*(?:\s|/?>)', line[index:]):
                        raise ValueError('unsupported raw HTML')
                    if line[index + 1:index + 2] in ('/', '!', '?'):
                        raise ValueError('unsupported raw HTML')
                visible.append(line[index])
                index += 1
        rendered = ''.join(visible)
        if ANCHOR.search(rendered) and not re.fullmatch(
                r' {0,3}' + ANCHOR.pattern + r'[ \t]*(?:\r?\n)?', rendered):
            # Embedded HTML may be image alt text, a link title or another
            # non-rendering attribute. Only standalone declarations are safe.
            raise ValueError('embedded anchor needs Markdown context')
        output.append(rendered)
        boundary = not rendered.strip() or bool(re.match(r' {0,3}#{1,6}\s', rendered))
    if comment or inline is not None or fence is not None:
        raise ValueError('unterminated Markdown region')
    return ''.join(output)


def specification_strings(doc, prose):
    """Walk every canonical string value, without a schema/field allow-list."""
    def walk(value, path):
        if isinstance(value, str):
            yield path, value
        elif isinstance(value, dict):
            for key, child in value.items():
                escaped = key.translate(str.maketrans({'~': '~0', '/': '~1'}))
                yield from walk(child, path + '/' + escaped)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from walk(child, path + '/' + str(index))
    yield from walk(doc, '')
    yield 'prose', prose


def stated_digest_errors(strings, inventory):
    """Bind textual digest claims to inventoried, recomputed subject bytes.

    Only recomputed metadata hashes are exempt from free-text claims. Other
    hex runs must state a supported subject and convention; unsupported claims refuse.
    """
    errors = []
    hexadecimal = re.compile(r'(?<![0-9a-f])(?:0x)?[0-9a-f]{40,}(?![0-9a-f])', re.I)
    metadata = re.compile(r'/(?:digests/[0-9]+|external_versions/[0-9]+/evidence)/sha256')
    claim = re.compile(
        r'`?(block-lf|raw)`?\s+`?sha-?256`?\s+of\s+`?([^\s`]+)`?'
        r'\s+(?:is\s+|[:=]\s*)`?(?<![0-9a-f])(?:0x)?([0-9a-f]{64})(?![0-9a-f])`?', re.I)
    for location, value in strings:
        if metadata.fullmatch(location) and re.fullmatch(r'[0-9a-fA-F]{64}', value):
            continue
        matches = list(claim.finditer(value))
        for match in matches:
            convention, subject, stated = match.groups()
            if inventory.get((subject, convention.lower())) != stated.lower():
                errors.append(location + '/stated-digest')
        remainder = claim.sub('', value)
        if hexadecimal.search(remainder):
            errors.append(location + '/unstructured-digest')
    return errors


def counts(text, prose, doc):
    paragraphs = []
    paragraph = []
    for line in prose.splitlines() + ['']:
        if not line.strip() or line.startswith(('#', '|', '<a ')):
            if paragraph:
                paragraphs.append(len(' '.join(paragraph).split()))
                paragraph = []
        else:
            paragraph.append(line)
    return {'words': len(text.split()), 'longest_paragraph': max(paragraphs, default=0),
            **{key: len(doc[key]) for key in ('requirements', 'tests', 'work_items')},
            'deferrals': {word: len(re.findall(r'\b' + word + r'\b', text, re.I))
                          for word in ('approved', 'qualified', 'applicable', 'TBD')}}


def check_specification(root, spec):
    """Return (schema-bound report, exit 0/1/2); never mutate candidate files."""
    schema_root = Path(__file__).absolute().parents[2] / 'schemas'
    report = {'format': 'awf-spec-mechanical-1', 'status': 'UNVERIFIED',
        'execution_authority': False, 'policy_identity': 'CORE_CHECK_ONLY',
        'checker': {'id': 'awf-spec-check-1', 'sha256': '0' * 64,
                    'document_schema_sha256': '0' * 64, 'report_schema_sha256': '0' * 64},
        'inputs': [], 'checks': [], 'finding_seeds': [], 'counts': None, 'external_versions': []}
    results = {}
    inputs = {}
    incomplete = False

    def record(key, errors=(), *, unverified=False):
        status = 'UNVERIFIED' if unverified else ('FAIL' if errors else 'PASS')
        results[key] = {'id': key, 'status': status,
            'criterion': 'C-11' if key in TRACE_CHECKS else 'C-04',
            'locations': sorted(set(errors)),
            'message': ('required input unavailable or offline claim unverified' if unverified
                        else 'mechanical invariant failed' if errors else 'mechanical invariant satisfied')}

    def finish(code=None):
        for key in CHECKS:
            if key not in results:
                record(key, unverified=True)
        report['checks'] = [results[key] for key in CHECKS]
        report['inputs'] = [{'path': name, 'sha256': sha(raw), 'bytes': len(raw)}
                            for name, raw in sorted(inputs.items())]
        for row in report['checks']:
            if row['status'] != 'PASS':
                report['finding_seeds'].append({'id': 'MS-' + row['id'], 'check_id': row['id'],
                    'criterion': row['criterion'], 'severity': 'MAJOR', 'locations': row['locations'],
                    'evidence': row['id'] + ': ' + row['status'],
                    'closure': 'correct the input and rerun; retain unresolved offline evidence for the critic'})
        statuses = [row['status'] for row in report['checks']]
        report['status'] = 'UNVERIFIED' if 'UNVERIFIED' in statuses else ('FAIL' if 'FAIL' in statuses else 'PASS')
        return report, (code if code is not None else 2 if incomplete or 'UNVERIFIED' in statuses
                        else 1 if 'FAIL' in statuses else 0)

    try:
        if not TOOLING_AVAILABLE:
            raise ValueError('local schema tooling unavailable')
        # Explicit installed tooling inventory; never load schemas from the candidate.
        with Tree(schema_root, authenticate_root=False) as tool_tree:
            schema_bytes = tool_tree.read('specification-document.schema.json', MAX_FILE)
            output_bytes = tool_tree.read('specification-mechanical.schema.json', MAX_FILE)
        with Tree(Path(__file__).absolute().parent, authenticate_root=False) as code_tree:
            report['checker']['sha256'] = sha(code_tree.read('specification_checks.py', MAX_FILE))
        report['checker']['document_schema_sha256'] = sha(schema_bytes)
        report['checker']['report_schema_sha256'] = sha(output_bytes)
        document_schema = bounded_json(schema_bytes)
        Draft202012Validator.check_schema(document_schema)
        Draft202012Validator.check_schema(bounded_json(output_bytes))
        safe_path(spec)
        with Tree(root, authenticate_root=False) as tree:
            def read(name):
                safe_path(name)
                # Enumerate only the explicitly selected parent, never walk a repository.
                import os
                parts = name.split('/')
                for index in range(len(parts)):
                    parent, handle, leaf = tree.parent('/'.join(parts[:index + 1]))
                    if leaf not in os.listdir(parent if os.name == 'nt' else handle):
                        raise ValueError('noncanonical path spelling')
                raw = tree.read(name, MAX_FILE)
                if name in inputs and inputs[name] != raw:
                    raise ValueError('changed read')
                inputs[name] = raw
                if len(inputs) > 128 or sum(map(len, inputs.values())) > MAX_TOTAL:
                    raise ValueError('inventory bound')
                return raw

            raw = read(spec)
            text = raw.decode('utf-8')
            if text.startswith('\ufeff'):
                raise ValueError('BOM')
            blocks, prose = fences(text)
            doc = blocks['specification'][2]
            if not isinstance(doc, dict) or not Draft202012Validator(
                    document_schema, registry=Registry(), format_checker=FormatChecker()).is_valid(doc):
                record('SC-INPUT')
                record('SC-FORMAT', ['specification'])
                return finish(2)
            member_keys = [name.casefold() for name in doc['members']]
            if len(member_keys) != len(set(member_keys)) or spec not in doc['members']:
                raise ValueError('member alias or absent specification member')
            for name in doc['members']:
                read(name)
            for row in doc['work_items']:
                for path in row['scope']:
                    safe_path(path, scope=True)
            record('SC-INPUT')
            report['counts'] = counts(text, prose, doc)
            found_headings = re.findall(r'^## (.+)$', prose, re.M)
            heading_errors = [title for title in HEADINGS if found_headings.count(title) != 1]
            for title in HEADINGS:
                if not re.search(r'<a id="[A-Za-z][A-Za-z0-9_-]*"></a>\n## '
                                 + re.escape(title) + r'\n', prose):
                    heading_errors.append(title + '/anchor')
            record('SC-FORMAT', heading_errors)

            ids, groups, located = [], {}, []
            for key in ('requirements', 'components', 'tests', 'work_items', 'evidence', 'decisions'):
                groups[key] = {row['id']: row for row in doc[key]}
                ids.extend(row['id'] for row in doc[key])
                located.extend(doc[key])
            located.extend(doc['glossary'])
            duplicates = [value for value, count in Counter(ids).items() if count > 1]
            narrative_ids = re.findall(r'^\s*(?:[-*]\s+|\|\s*)?(' + ID_PATTERN + r')\s*(?::|\|| - )', prose, re.M)
            narrative_ids += re.findall(r'^#{1,6}\s+(' + ID_PATTERN + r')\b', prose, re.M)
            record('SC-IDS', duplicates + narrative_ids)

            trace_errors, seen, used = [], set(), {key: set() for key in groups}
            mapping = {'requirement': 'requirements', 'component': 'components',
                       'test': 'tests', 'work_item': 'work_items'}
            for index, row in enumerate(doc['traceability']):
                signature = tuple(row[key] for key in mapping)
                if signature in seen:
                    trace_errors.append(f'traceability/{index}')
                seen.add(signature)
                for field, group in mapping.items():
                    if row[field] not in groups[group]:
                        trace_errors.append(f'traceability/{index}/{field}')
                    used[group].add(row[field])
                requirement = groups['requirements'].get(row['requirement'])
                if requirement and requirement['component'] != row['component']:
                    trace_errors.append(f'traceability/{index}/component')
            for group in mapping.values():
                trace_errors.extend(sorted(set(groups[group]) - used[group]))
            record('SC-TRACE', trace_errors)

            work_errors, graph = [], {}
            for row in doc['work_items']:
                deps = row['dependencies']
                graph[row['id']] = deps
                if (len(set(deps)) != len(deps) or any(dep not in groups['work_items'] for dep in deps)
                        or (row['estimate'] == 'unknown') != (row['uncertainty'] is not None)
                        or len(set(row['scope'])) != len(row['scope'])):
                    work_errors.append(row['id'])
            def visit(node, active, done):
                if node in active:
                    return False
                if node in done:
                    return True
                if len(active) > MAX_DEPTH:
                    raise InputLimit('dependency depth limit')
                active = active | {node}
                if not all(visit(child, active, done) for child in graph.get(node, [])):
                    return False
                done.add(node)
                return True
            done = set()
            work_errors.extend(node for node in graph if not visit(node, set(), done))
            record('SC-WORK', work_errors)

            glossary_errors, vocabulary, used_terms = [], {}, set()
            for index, row in enumerate(doc['glossary']):
                for name in [row['term'], *row['aliases']]:
                    if name in vocabulary:
                        glossary_errors.append(name)
                    vocabulary[name] = index
            for row in doc['requirements']:
                statement = row['statement']
                explicit = re.findall(r'\[\[([^\[\]\n]+)\]\]', statement)
                for term in explicit:
                    if term not in vocabulary:
                        glossary_errors.append(row['id'] + '/term')
                    else:
                        used_terms.add(vocabulary[term])
                plain = re.sub(r'\[\[[^\[\]\n]+\]\]', '', statement)
                if '[[' in plain or ']]' in plain:
                    glossary_errors.append(row['id'] + '/syntax')
                plain = re.sub(r'\b' + ID_PATTERN + r'\b', '', plain)
                for token in re.findall(r'\b\w+\b', plain):
                    if not (token[0].isupper() or token.isupper()):
                        continue
                    if token in GRAMMAR:
                        continue
                    if token not in vocabulary:
                        glossary_errors.append(row['id'] + '/capital')
                    else:
                        used_terms.add(vocabulary[token])
                for term, index in vocabulary.items():
                    if re.search(r'(?<!\w)' + re.escape(term) + r'(?!\w)', statement):
                        used_terms.add(index)
            glossary_errors.extend(row['term'] for i, row in enumerate(doc['glossary']) if i not in used_terms)
            record('SC-GLOSSARY', glossary_errors)

            record('SC-SCHEMAS', schema_errors(doc, blocks))

            # Both text checks consume this one complete walk, including metadata,
            # nested optional objects, array strings and prose outside all fences.
            strings = list(specification_strings(doc, prose))
            digest_errors, subjects, digest_inventory = [], set(), {}
            for row in doc['digests']:
                subject = row['subject']
                if subject in subjects:
                    digest_errors.append(subject)
                subjects.add(subject)
                if subject.startswith('#'):
                    block = blocks.get(subject[1:])
                    # Only JSON schema/example payloads can be hashed, so a digest
                    # cannot contain its own declaration or another digest edge.
                    data = block[1] if block and block[0] != 'awf-spec-json' else None
                    valid = row['convention'] == 'block-lf'
                else:
                    safe_path(subject)
                    data = inputs.get(subject) if subject != spec else None
                    valid = row['convention'] == 'raw'
                if not valid or data is None or sha(data) != row['sha256']:
                    digest_errors.append(subject)
                else:
                    digest_inventory[(subject, row['convention'])] = sha(data)
            digest_errors.extend(stated_digest_errors(strings, digest_inventory))
            record('SC-DIGESTS', digest_errors)

            record('SC-LINKS', link_errors(strings, prose, located, inputs, spec, set(ids)))

            external_errors = []
            for index, row in enumerate(doc['external_versions']):
                evidence = row['evidence']
                observed = None
                if evidence:
                    safe_path(evidence['path'])
                    data = inputs.get(evidence['path'])
                    if data is not None:
                        observed = sha(data)
                    if observed != evidence['sha256'] or evidence['version'] != row['version']:
                        external_errors.append(f'external_versions/{index}/evidence')
                else:
                    external_errors.append(f'external_versions/{index}/evidence')
                report['external_versions'].append({'locator': row['locator'], 'version': row['version'],
                    'status': 'UNVERIFIED', 'supplied_evidence_sha256': observed})
            record('SC-EXTERNAL', external_errors, unverified=bool(doc['external_versions']))
            # Recheck every byte snapshot before producing a result, including failures.
            for name in sorted(inputs):
                read(name)
    except Exception:
        # Refuse unavailable/corrupt local tooling and unsafe or incomplete input
        # without echoing candidate bytes or exposing machine paths on stdout.
        record('SC-INPUT', unverified=True)
        incomplete = True
    return finish()


def schema_errors(doc, blocks):
    errors, schemas, addresses = [], {}, {}
    inventories = [row['block'] for row in doc['schemas'] + doc['examples']]
    discovered = {name for name, block in blocks.items() if block[0] != 'awf-spec-json'}
    if len(set(inventories)) != len(inventories) or set(inventories) != discovered:
        errors.append('block-inventory')
    if len(doc['schemas']) > MAX_SCHEMAS:
        raise InputLimit('schema count limit')
    for row in doc['schemas']:
        block = blocks.get(row['block'])
        if block and len(block[1]) > MAX_SCHEMA_BYTES:
            raise InputLimit('schema bytes limit')
        if not block or block[0] != 'awf-schema-json':
            errors.append(row['block'])
            continue
        value = block[2]
        if (not isinstance(value, dict) or value.get('$id') != row['id'] or row['id'] in addresses
                or value.get('$schema') != 'https://json-schema.org/draft/2020-12/schema'):
            errors.append(row['block'])
            continue
        try:
            Draft202012Validator.check_schema(value)
        except Exception:
            errors.append(row['block'])
            continue
        schemas[row['block']] = value
        addresses[row['id']] = value
    # Traverse actual schema positions, never property-name maps or instance
    # data in const/default/examples. Those can legitimately contain "$ref".
    def children(value):
        if not isinstance(value, dict):
            return
        for key in ('not', 'if', 'then', 'else', 'items', 'contains',
                    'additionalProperties', 'propertyNames', 'unevaluatedItems',
                    'unevaluatedProperties', 'contentSchema'):
            if key in value:
                yield value[key]
        for key in ('properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas'):
            yield from value.get(key, {}).values()
        for key in ('allOf', 'anyOf', 'oneOf', 'prefixItems'):
            yield from value.get(key, [])

    # Reject reference cycles and nested base changes before invoking jsonschema.
    inspected = 0
    def inspect(value, owner, stack, depth=0):
        nonlocal inspected
        inspected += 1
        if depth > MAX_DEPTH or inspected > MAX_NODES:
            raise InputLimit('expanded schema evaluation bound')
        if id(value) in stack:
            raise ValueError('schema reference cycle/depth')
        active = stack | {id(value)}
        if isinstance(value, dict):
            if ('$dynamicRef' in value or '$recursiveRef' in value
                    or (('$id' in value or '$schema' in value) and value is not addresses[owner])):
                raise ValueError('unsupported schema reference')
            if 'format' in value and value['format'] not in FormatChecker.checkers:
                raise ValueError('unknown schema format')
            if '$ref' in value:
                ref = value['$ref']
                address, _, fragment = ref.partition('#')
                if address and address not in addresses:
                    raise ValueError('nonlocal schema reference')
                target = addresses[address or owner]
                if fragment and not fragment.startswith('/'):
                    raise ValueError('only JSON pointer fragments supported')
                for token in fragment[1:].split('/') if fragment else ():
                    pointer_key = re.sub(r'~[01]', lambda match: '/' if match[0] == '~1' else '~', unquote(token))
                    target = target[pointer_key]
                if not isinstance(target, (dict, bool)):
                    raise ValueError('reference target is not a schema')
                inspect(target, address or owner, active, depth + 1)
            for child in children(value):
                inspect(child, owner, active, depth + 1)
    try:
        for address, value in addresses.items():
            inspect(value, address, set())
        registry = Registry().with_resources((address, Resource.from_contents(value))
                                              for address, value in addresses.items())
        formats = FormatChecker()
        for row in doc['examples']:
            block, schema = blocks.get(row['block']), schemas.get(row['schema'])
            if (not block or block[0] != 'awf-example-json' or schema is None
                    or not Draft202012Validator(schema, registry=registry,
                                                format_checker=formats).is_valid(block[2])):
                errors.append(row['block'])
    except InputLimit:
        raise
    except Exception:
        errors.append('closed-schema-registry')
    return errors


def link_errors(strings, prose, located, inputs, spec, ids):
    errors = []
    try:
        rendered_prose = rendered_regions(prose)
        # Classify each walked string separately: delimiters in one field cannot
        # suppress another field. Digest checking still consumes the raw walk.
        link_text = '\n'.join(rendered_regions(value) for _, value in strings)
        member_anchors = {spec: anchors(rendered_prose)}
    except (ValueError, UnicodeError):
        return ['unclassified-rendered-region']
    member_sources = {}
    for name, raw in inputs.items():
        if name != spec and Path(name).suffix.lower() in ('.md', '.markdown'):
            try:
                rendered = rendered_regions(raw.decode('utf-8'))
                member_anchors[name] = anchors(rendered)
                member_sources[name] = rendered
            except (ValueError, UnicodeError):
                errors.append(name + '/unclassified-rendered-region')
    declared = member_anchors[spec]
    errors.extend(name for name, count in Counter(declared).items() if count != 1)
    errors.extend(row['anchor'] for row in located if row['anchor'] not in declared)
    if len({row['anchor'] for row in located}) != len(located):
        errors.append('row-anchor-alias')
    errors.extend(link_source_errors(link_text, member_anchors, inputs, spec, ids))
    # Every inventoried Markdown member is a source, even when no link points to
    # it. Reference definitions stay document-local; only targets share inventory.
    for name, rendered in member_sources.items():
        errors.extend(name + '/' + error for error in
                      link_source_errors(rendered, member_anchors, inputs, name, ids))
    return errors


def link_source_errors(link_text, member_anchors, inputs, source, ids):
    """Apply the same rendered link/identifier grammar to one source document."""
    errors = []
    errors.extend(value for value in re.findall(r'\b' + ID_PATTERN + r'\b', link_text) if value not in ids)
    # Reject unsupported link syntaxes rather than silently counting them clean.
    references = {}
    def label_key(label):
        return ' '.join(label.split()).casefold()
    definition = re.compile(r'^ {0,3}\[([^\]\n]+)\]:[ \t]*(.*)$', re.M)
    for match in definition.finditer(link_text):
        label, value = match.groups()
        key = label_key(label)
        target = re.fullmatch(r'(?:<([^<>\n]+)>|([^\s<>]+))(?:[ \t]+(?:"[^"\n]*"|\'[^\'\n]*\'|\([^()\n]*\)))?[ \t]*', value)
        if key in references:
            errors.append('duplicate-reference-definition')
        elif not target:
            errors.append('malformed-reference-definition')
        else:
            references[key] = target[1] or target[2]
    targets = re.findall(r'!?\[[^\]\n]*\]\(([^)\n]*)\)', link_text)
    if link_text.count('](') != len(targets):
        errors.append('malformed-inline-link')
    uses = definition.sub('', link_text)
    uses = re.sub(r'!?\[[^\]\n]*\]\([^)\n]*\)', '', uses)
    uses = re.sub(r'\[\[[^\]\n]*\]\]', '', uses)  # Structured glossary terms.
    for match in re.finditer(r'!?\[([^\]\n]+)\](?:\[([^\]\n]*)\])?', uses):
        label = label_key(match[2] or match[1])
        if label not in references:
            errors.append('unresolved-reference-link')
        else:
            targets.append(references[label])
    targets.extend(references.values())
    if re.search(r'<(?:a|img)\b[^>]*(?:href|src)=', link_text, re.I):
        errors.append('unsupported-html-link')
    for target in targets:
        try:
            parsed = urlsplit(target)
            if parsed.scheme in ('https', 'http', 'urn'):
                continue  # Upstream existence is outside internal-link checking.
            if parsed.scheme or parsed.netloc or parsed.query or unquote(target) != target:
                raise ValueError('ambiguous internal link')
            path, _, fragment = target.partition('#')
            if path:
                safe_path(path)
                # Link paths are relative to the source document's parent.
                parent = source.rpartition('/')[0]
                path = parent + '/' + path if parent else path
            else:
                path = source
            if path not in inputs:
                raise ValueError('unlisted member')
            if fragment and member_anchors.get(path, []).count(fragment) != 1:
                raise ValueError('missing or ambiguous anchor')
        except (ValueError, ValidationError, UnicodeError):
            errors.append('internal-link')
    return errors
