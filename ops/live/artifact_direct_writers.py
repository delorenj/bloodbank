"""Tracked direct artifact writers: static, credential-independent companion to the credential inventory."""
from __future__ import annotations

import ast
import fnmatch
import re
import shlex
import subprocess
import warnings
from pathlib import Path

BUCKETS = frozenset({'projects', 'share', 'artifact-private', 'video', 'daily-reports'})
PY_OPS = {'put_object', 'upload_file', 'upload_fileobj', 'copy_object', 'upload_part',
          'create_multipart_upload', 'complete_multipart_upload'}


class CheckError(Exception):
    pass


def exceptions(path: Path):
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeError) as exc:
        raise CheckError(f'cannot read exceptions source {path}: {exc}') from exc
    sections = {}
    for title in ('Allowed', 'Still to move through the door'):
        match = re.search(r'^## ' + re.escape(title) + r'\s*\n(.*?)(?=^## |\Z)', text, re.M | re.S)
        if not match:
            raise CheckError(f'exceptions source missing section: {title}')
        sections[title] = match.group(1)
    result = []
    for title, section in sections.items():
        lines = [line.strip() for line in section.splitlines() if line.strip().startswith('|')]
        headers = ['Writer', 'Bucket', 'Owner', 'Why', 'Until'] if title == 'Allowed' else ['Writer', 'Owner', 'What it writes']
        def cells(line):
            return [c.strip() for c in line.strip('|').split('|')]
        if len(lines) < 3 or cells(lines[0]) != headers or len(cells(lines[1])) != len(headers) or not all(re.fullmatch(r':?-{3,}:?', x) for x in cells(lines[1])):
            raise CheckError(f'invalid exceptions table: {title}')
        for line in lines[2:]:
            row = cells(line)
            if len(row) != len(headers) or not all(row):
                raise CheckError(f'invalid exceptions row: {title}')
            writer = re.fullmatch(r'`([^`]+)`', row[0])
            if not writer or writer.group(1).startswith('/') or '..' in writer.group(1).split('/'):
                raise CheckError(f'invalid writer path in exceptions: {title}')
            if title == 'Allowed':
                parts = [part.strip() for part in row[1].split(',')]
                buckets = set()
                for part in parts:
                    m = re.fullmatch(r'(?:R2 )?`([a-z0-9-]+)`', part)
                    if m:
                        buckets.add(m.group(1))
                    elif part != 'one folder':
                        raise CheckError('invalid bucket in exceptions table')
                # A prose-only prefix restriction cannot be checked from the table alone.
                # Never widen it to an entire bucket.
                if 'one folder' in parts:
                    buckets.clear()
            else:
                buckets = {'daily-reports'}
            result.append((writer.group(1), buckets))
    return result


def bucket_of(value):
    if not isinstance(value, str):
        return None
    # Exact bucket or a path component in an mc alias, s3 URI, or endpoint URL.
    for token in re.split(r'[/\\]', value):
        if token in BUCKETS:
            return token
    return None


def python_writes(text):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            tree = ast.parse(text)
    except SyntaxError:
        return []
    constants = {}
    # Resolve simple literal assignments; conflicting assignments stay unresolved.
    values = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                for target in targets:
                    if isinstance(target, ast.Name):
                        values.setdefault(target.id, set()).add(node.value.value)
    constants = {k: next(iter(v)) for k, v in values.items() if len(v) == 1}
    def value(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        return None
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr not in PY_OPS:
            continue
        op = node.func.attr
        dest = next((value(k.value) for k in node.keywords if k.arg in ('Bucket', 'bucket', 'BucketName')), None)
        if dest is None and op in ('upload_file', 'upload_fileobj') and len(node.args) > 1:
            dest = value(node.args[1])
        if dest is None and op in ('put_object', 'copy_object') and node.args:
            dest = value(node.args[0])
        bucket = bucket_of(dest)
        if bucket:
            found.append((node.lineno, op, bucket))
    return found


def shell_writes(text):
    found = []
    text = text.replace('\\\n', ' ')
    for number, line in enumerate(text.splitlines(), 1):
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        for i, word in enumerate(words):
            if word.rsplit('/', 1)[-1] == 'mc' and i + 2 < len(words) and words[i + 1] in ('cp', 'pipe', 'mirror'):
                op = 'mc ' + words[i + 1]
                # cp and mirror write the last operand; pipe writes its first operand.
                operands = [x for x in words[i + 2:] if not x.startswith('-') and x not in (';', '&&', '||')]
                dest = (operands[0] if op == 'mc pipe' else operands[-1]) if operands else ''
                bucket = bucket_of(dest)
                if bucket:
                    found.append((number, op, bucket))
            if word.rsplit('/', 1)[-1] == 'aws' and i + 3 < len(words) and words[i + 1] in ('s3', 's3api'):
                service, op = words[i + 1:i + 3]
                args = words[i + 3:]
                dest = None
                if service == 's3' and op in ('cp', 'sync', 'mv'):
                    operands = [x for x in args if not x.startswith('-')]
                    dest = operands[-1] if operands else None
                elif service == 's3api' and op in ('put-object', 'copy-object', 'upload-part', 'create-multipart-upload', 'complete-multipart-upload'):
                    for j, arg in enumerate(args):
                        if arg == '--bucket' and j + 1 < len(args):
                            dest = args[j + 1]
                        elif arg.startswith('--bucket='):
                            dest = arg.split('=', 1)[1]
                bucket = bucket_of(dest)
                if bucket:
                    found.append((number, f'aws {service} {op}', bucket))
    return found


def scan(repo: Path, source: Path, repo_prefix='33GOD/bloodbank'):
    allowed = exceptions(source)
    try:
        paths = subprocess.run(['git', '-C', str(repo), 'ls-files', '-z'], check=True, capture_output=True).stdout.split(b'\0')
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CheckError(f'cannot enumerate tracked files: {exc}') from exc
    violations = []
    for raw in paths:
        if not raw:
            continue
        rel = raw.decode('utf-8', 'surrogateescape')
        path = repo / rel
        if path.is_symlink():
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise CheckError(f'cannot read tracked file {rel}: {exc}') from exc
        if b'\0' in data:
            continue
        text = data.decode('utf-8', 'replace')
        if path.suffix == '.py':
            writes = python_writes(text)
        elif path.suffix in ('.sh', '.bash', '.zsh') or text.startswith(('#!/bin/sh', '#!/bin/bash', '#!/usr/bin/env bash', '#!/usr/bin/env sh')):
            writes = shell_writes(text)
        else:
            continue
        canonical = f'{repo_prefix}/{rel}'
        for line, operation, bucket in writes:
            if not any(fnmatch.fnmatchcase(canonical, pattern) and bucket in buckets for pattern, buckets in allowed):
                violations.append({'path': rel, 'line': line, 'operation': operation, 'bucket': bucket})
    return violations
