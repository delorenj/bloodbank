#!/usr/bin/env python3
"""Offline, checked-in topology and command schema regression guard."""
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urldefrag

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = re.compile(r'(^|_)(secret|password|passwd|passphrase|passcode|credential|credentials|pairing_code|api_key|private_key|access_token|refresh_token|bearer_token)($|_)', re.I)


def tokens(subject):
    parts = subject.split('.')
    if not subject or any(not p or ('*' in p and p != '*') or ('>' in p and p != '>') or any(c.isspace() for c in p) for p in parts):
        raise ValueError('invalid subject filter')
    if '>' in parts and (parts[-1] != '>' or parts.count('>') != 1):
        raise ValueError('invalid subject filter')
    return parts


def overlaps(a, b):
    """NATS > consumes one or more tokens and may occur only at the end."""
    a, b = tokens(a), tokens(b)
    i = 0
    while i < len(a) and i < len(b):
        if a[i] == '>' or b[i] == '>':
            return True
        if a[i] != '*' and b[i] != '*' and a[i] != b[i]:
            return False
        i += 1
    return i == len(a) == len(b)


def topology(manifest, inboxes=()):
    streams = manifest.get('streams')
    if not isinstance(streams, list) or not streams:
        raise ValueError('missing stream list')
    protected = ['bloodbank.ephemeral.*.*.*.submit', '_INBOX.>']
    for prefix in inboxes:
        parts = tokens(prefix)
        if any(x in ('*', '>') for x in parts):
            raise ValueError('private inbox prefix must be literal')
        protected.append(prefix + '.>')
    subjects = []
    for stream in streams:
        if not isinstance(stream, dict) or not isinstance(stream.get('subjects'), list) or not stream['subjects']:
            raise ValueError('stream missing subjects')
        for subject in stream['subjects']:
            if not isinstance(subject, str):
                raise ValueError('invalid stream subject')
            tokens(subject)
            for namespace in protected:
                if overlaps(subject, namespace):
                    raise ValueError(f'stream {stream.get("name", "<unnamed>")} filter {subject} overlaps protected namespace {namespace}')
            subjects.append(subject)
    # Requiring exact existing filters preserves their full languages, not just samples.
    if not {'bloodbank.cmd.>', 'bloodbank.rpy.>'}.issubset(subjects):
        raise ValueError('required durable command/reply filters absent')


def properties(node, path='$'):
    if isinstance(node, dict):
        for name in node.get('properties', {}):
            if FORBIDDEN.search(name):
                yield path + '/properties/' + name
        for key, value in node.items():
            if key not in ('$comment', 'description', 'examples', 'default', 'const', 'enum'):
                yield from properties(value, path + '/' + key)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from properties(value, path + '/' + str(i))


def command_schema(doc):
    kind = doc.get('properties', {}).get('kind', {})
    return kind.get('const') == 'command' or 'command' in kind.get('enum', [])


def referenced_docs(doc, by_id):
    seen = set()

    def visit(node, base):
        if isinstance(node, dict):
            ref = node.get('$ref')
            if isinstance(ref, str):
                uri, fragment = urldefrag(urljoin(base, ref))
                if uri not in by_id:
                    raise ValueError('unresolved schema reference')
                key = (uri, fragment)
                if key not in seen:
                    seen.add(key)
                    target = by_id[uri]
                    if fragment:
                        if not fragment.startswith('/'):
                            raise ValueError('unsupported schema anchor')
                        for part in fragment[1:].split('/'):
                            target = target[part.replace('~1', '/').replace('~0', '~')]
                    yield target
                    yield from visit(target, uri)
            for value in node.values():
                yield from visit(value, base)
        elif isinstance(node, list):
            for value in node:
                yield from visit(value, base)

    yield from visit(doc, doc['$id'])


def schema_check(schema_dir):
    count = 0
    by_id = {}
    for path in schema_dir.rglob('*.json'):
        doc = json.loads(path.read_text())
        by_id[doc['$id']] = doc
    for path in sorted((schema_dir / 'bloodbank').rglob('*.json')):
        doc = json.loads(path.read_text())
        if not command_schema(doc):
            continue
        count += 1
        refs = list(referenced_docs(doc, by_id))
        if by_id.get('https://33god.dev/schemas/_common/cloudevent_base.v1.json') not in refs:
            raise ValueError(f'{path}: command must reference CloudEvent base')
        bad = list(properties(doc))
        for target in refs:
            bad.extend(properties(target))
        if bad:
            raise ValueError(f'{path}: prohibited command schema field at {bad[0]}')
    if not count:
        raise ValueError('no command schemas found')
    return count


def main():
    import os
    try:
        schema_dir = Path(os.environ.get('BLOODBANK_SCHEMAS_DIR', ROOT / 'schemas'))
        count = schema_check(schema_dir)
        manifest = json.loads((ROOT / 'compose/nats/streams.json').read_text())
        topology(manifest, manifest.get('private_inbox_prefixes', []))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        print(f'BB-87 guard failed: {exc}', file=sys.stderr)
        return 1
    print(f'BB-87 guard: {count} command schemas and all checked-in stream filters passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
