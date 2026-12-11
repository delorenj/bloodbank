#!/usr/bin/env python3
"""Offline schema and stream guards. Never print input-derived strings."""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin

ROOT = Path(__file__).resolve().parent.parent
COMMON = 'https://33god.dev/schemas/_common/'
# Static discovery uses the exact same ECMA-compatible pattern as instance
# validation; a second handwritten vocabulary would silently drift.


class GuardError(Exception):
    pass


def tokens(subject):
    if not isinstance(subject, str):
        raise GuardError('invalid subject filter')
    parts = subject.split('.')
    if not subject or any(not p or ('*' in p and p != '*') or ('>' in p and p != '>') or any(c.isspace() for c in p) for p in parts):
        raise GuardError('invalid subject filter')
    if '>' in parts and (parts[-1] != '>' or parts.count('>') != 1):
        raise GuardError('invalid subject filter')
    return parts


def overlaps(a, b):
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
    if not isinstance(manifest, dict):
        raise GuardError('invalid topology document')
    streams = manifest.get('streams')
    if not isinstance(streams, list) or not streams or not isinstance(inboxes, list):
        raise GuardError('invalid stream or private inbox list')
    protected = ['bloodbank.ephemeral.*.*.*.submit', '_INBOX.>']
    for prefix in inboxes:
        if any(x in ('*', '>') for x in tokens(prefix)):
            raise GuardError('private inbox prefix must be literal')
        protected.append(prefix + '.>')
    subjects = []
    for si, stream in enumerate(streams):
        if not isinstance(stream, dict) or not isinstance(stream.get('subjects'), list) or not stream['subjects']:
            raise GuardError(f'stream index {si}: missing subjects')
        for fi, subject in enumerate(stream['subjects']):
            tokens(subject)
            if any(overlaps(subject, namespace) for namespace in protected):
                raise GuardError(f'stream index {si}, filter index {fi}: protected namespace overlap')
            subjects.append(subject)
    if not {'bloodbank.cmd.>', 'bloodbank.rpy.>'}.issubset(subjects):
        raise GuardError('required durable command/reply filters absent')


def closed_parameters(node):
    # Registration deliberately uses a small, auditable subset. New forms need
    # explicit review here instead of silently treating an open object as closed.
    if not isinstance(node, dict) or any(k in node for k in ('$ref', '$dynamicRef', 'allOf', 'anyOf', 'oneOf', 'if', 'then', 'else', 'patternProperties', 'unevaluatedProperties')):
        return False
    typ = node.get('type')
    if typ == 'object':
        props = node.get('properties')
        return node.get('additionalProperties') is False and isinstance(props, dict) and all(closed_parameters(child) for child in props.values())
    if typ == 'array':
        return closed_parameters(node.get('items'))
    return typ in ('string', 'integer', 'number', 'boolean', 'null')


class Schemas:
    def __init__(self, root):
        self.by_id = {}
        self.entries = []
        for index, path in enumerate(sorted(root.rglob('*.json'))):
            try:
                doc = json.loads(path.read_text())
                ident = doc['$id']
                if not isinstance(ident, str) or not ident or ident in self.by_id:
                    raise ValueError()
            except (OSError, ValueError, KeyError, TypeError):
                raise GuardError(f'schema index {index}: invalid JSON or schema identity') from None
            self.by_id[ident] = doc
            if path.is_relative_to(root / 'bloodbank'):
                self.entries.append((index, doc))

    def resolve(self, ref, base):
        if not isinstance(ref, str) or re.search(r'%(?![0-9a-fA-F]{2})', ref):
            raise GuardError('invalid schema reference')
        uri, fragment = urldefrag(urljoin(base, ref))
        if uri not in self.by_id:
            raise GuardError('unresolved schema reference')
        node = self.by_id[uri]
        fragment = unquote(fragment)
        if fragment:
            if not fragment.startswith('/'):
                raise GuardError('unsupported schema anchor')
            for part in fragment[1:].split('/'):
                if re.search(r'~(?![01])', part):
                    raise GuardError('invalid schema pointer')
                part = part.replace('~1', '/').replace('~0', '~')
                if isinstance(node, list) and part.isdigit() and (part == '0' or not part.startswith('0')) and int(part) < len(node):
                    node = node[int(part)]
                elif isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    raise GuardError('unresolved schema pointer')
        if not isinstance(node, (dict, bool)):
            raise GuardError('reference does not point to schema')
        return node, uri

    def walk(self, node, base, seen=None):
        seen = set() if seen is None else seen
        if isinstance(node, dict):
            if '$dynamicRef' in node or '$recursiveRef' in node or ('$id' in node and node['$id'] != base):
                raise GuardError('unsupported schema reference scope')
            yield node
            if '$ref' in node:
                ref = node['$ref']
                target, uri = self.resolve(ref, base)
                key = (uri, ref)
                if key not in seen:
                    seen.add(key)
                    yield from self.walk(target, uri, seen)
            for key, value in node.items():
                if key not in ('$ref', '$id', '$schema', '$comment', 'description', 'title', 'examples', 'default', 'const', 'enum'):
                    yield from self.walk(value, base, seen)
        elif isinstance(node, list):
            for value in node:
                yield from self.walk(value, base, seen)

    def kind_values(self, node, base, seen):
        universe = {'command', 'event', 'reply'}
        if not isinstance(node, dict): return universe
        allowed = set(universe)
        if isinstance(node.get('const'), str): allowed &= {node['const']}
        if isinstance(node.get('enum'), list): allowed &= {x for x in node['enum'] if isinstance(x, str)}
        if '$ref' in node:
            target, uri = self.resolve(node['$ref'], base)
            key = (uri, node['$ref'])
            if key not in seen: allowed &= self.kind_values(target, uri, seen | {key})
        for child in node.get('allOf', []): allowed &= self.kind_values(child, base, seen)
        for key in ('anyOf', 'oneOf'):
            if key in node:
                choices = set()
                for child in node[key]: choices |= self.kind_values(child, base, seen)
                allowed &= choices
        return allowed

    def declared_kinds(self, node, base, seen=None):
        # Conservative allowed-kind analysis: intersections for allOf, unions
        # for alternatives. Unknown conditions never remove a possible command.
        universe = {'command', 'event', 'reply'}
        seen = set() if seen is None else seen
        if not isinstance(node, dict):
            return universe
        allowed = set(universe)
        kind = node.get('properties', {}).get('kind', {})
        allowed &= self.kind_values(kind, base, set())
        if '$ref' in node:
            target, uri = self.resolve(node['$ref'], base)
            key = (uri, node['$ref'])
            if key not in seen:
                allowed &= self.declared_kinds(target, uri, seen | {key})
        for child in node.get('allOf', []):
            allowed &= self.declared_kinds(child, base, seen)
        for key in ('anyOf', 'oneOf'):
            if key in node:
                alternatives = set()
                for child in node[key]: alternatives |= self.declared_kinds(child, base, seen)
                allowed &= alternatives
        return allowed

    def required_ref(self, node, base, wanted, seen=None):
        # Only refs on an unconditional conjunction count; not anyOf/if/definitions.
        seen = set() if seen is None else seen
        if not isinstance(node, dict): return False
        if '$ref' in node:
            target, uri = self.resolve(node['$ref'], base)
            full = urljoin(base, node['$ref'])
            if full == wanted: return True
            key = (uri, node['$ref'])
            if key not in seen and self.required_ref(target, uri, wanted, seen | {key}): return True
        return any(self.required_ref(child, base, wanted, seen) for child in node.get('allOf', []))

    def check(self):
        count = 0
        guard = self.by_id[COMMON + 'command-secret-guard.v1.json']
        forbidden = re.compile(guard['$defs']['node']['allOf'][0]['then']['propertyNames']['not']['pattern'])
        profile_doc = self.by_id[COMMON + 'ephemeral-profile-guard.v1.json']
        components = self.by_id[COMMON + 'ephemeral-command.v1.json']
        # Permit exactly the two declarations at their reviewed component paths;
        # do not exempt sibling forbidden properties on those objects.
        sanctioned_ref = profile_doc['properties']['data']['properties']
        sanctioned_handle = components['$defs']['secret_ref']['properties']
        for index, doc in self.entries:
            try:
                base = doc['$id']
                nodes = list(self.walk(doc, base))
                kinds = self.declared_kinds(doc, base)
                # Missing or ambiguous declarations fail closed, not skipped.
                if not kinds or 'command' in kinds:
                    count += 1
                    ordinary = self.required_ref(doc, base, COMMON + 'cloudevent_base.v1.json')
                    profile = self.required_ref(doc, base, COMMON + 'ephemeral-profile-guard.v1.json')
                    if ordinary == profile:
                        raise GuardError('command needs exactly one unconditional approved base')
                    if profile:
                        # Deliberately prescriptive registration form, no guessing through
                        # alternatives: operation parameters must be closed here.
                        params = doc['properties']['data']['properties']['scope']['properties']['parameters']
                        if not isinstance(params, dict) or params.get('type') != 'object' or not closed_parameters(params):
                            raise GuardError('profile parameters must be explicitly closed')
                    for node in nodes:
                        props = node.get('properties', {})
                        if not isinstance(props, dict):
                            raise GuardError('invalid properties declaration')
                        for key in props:
                            if forbidden.search(key):
                                sanctioned = profile and ((props is sanctioned_ref and key == 'secret_ref') or (props is sanctioned_handle and key == 'secret_handle'))
                                if not sanctioned:
                                    raise GuardError('prohibited property declaration')
            except (GuardError, KeyError, TypeError, RecursionError) as exc:
                reason = str(exc) if isinstance(exc, GuardError) else 'invalid schema structure'
                raise GuardError(f'schema index {index}: {reason}') from None
        if not count:
            raise GuardError('no command schemas found')
        return count


def schema_check(root):
    return Schemas(root).check()


def main():
    try:
        root = Path(os.environ.get('BLOODBANK_SCHEMAS_DIR', ROOT / 'schemas'))
        count = schema_check(root)
        manifest_path = Path(os.environ.get('BLOODBANK_STREAMS_FILE', ROOT / 'compose/nats/streams.json'))
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict):
            raise GuardError('invalid topology document')
        topology(manifest, manifest.get('private_inbox_prefixes', []))
    except (GuardError, OSError, ValueError, TypeError, KeyError, RecursionError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, GuardError) else 'invalid input or unavailable file'
        print(f'BB-87 guard failed: {reason}', file=sys.stderr)
        return 1
    print(f'BB-87 guard: {count} command schemas and all checked-in stream filters passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
