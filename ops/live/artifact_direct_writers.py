"""Static, credential-independent check of tracked direct artifact writers."""
from __future__ import annotations

import ast
import fnmatch
import os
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
                if not buckets:
                    raise CheckError('empty bucket in exceptions table')
                # The document does not specify a machine-readable prefix: do not widen it.
                if 'one folder' in parts:
                    buckets.clear()
            else:
                buckets = {'daily-reports'}
            result.append((writer.group(1), buckets))
    return result


def bucket_of(value):
    if not isinstance(value, str):
        return None
    for token in re.split(r'[/\\]', value):
        if token in BUCKETS:
            return token
    return None


# These take one argument. Unlisted flags are treated as switches; --key=value is atomic.
VALUE_OPTIONS = {'--attr', '--content-type', '--cache-control', '--metadata', '--storage-class',
                 '--exclude', '--include', '--region', '--profile', '--endpoint-url', '--acl',
                 '--header', '-H', '--request', '-X', '--upload-file', '-T', '--data', '-d',
                 '--bucket', '--key', '--body', '--copy-source', '--expires', '--recursive-limit'}


def operands(args):
    result = []
    i = 0
    while i < len(args):
        word = args[i]
        if word in VALUE_OPTIONS:
            i += 2
        elif word.startswith('-'):
            i += 1
        else:
            result.append(word)
            i += 1
    return result


def command_writes(words, line):
    found = []
    for i, word in enumerate(words):
        if not isinstance(word, str):
            continue
        exe = word.rsplit('/', 1)[-1]
        args = words[i + 1:]
        if exe == 'mc' and args and args[0] in ('cp', 'pipe', 'mirror'):
            op = args[0]
            vals = operands(args[1:])
            dest = (vals[0] if op == 'pipe' else vals[-1]) if vals else None
            if bucket := bucket_of(dest):
                found.append((line, 'mc ' + op, bucket))
        elif exe == 'aws' and len(args) > 1 and args[0] in ('s3', 's3api'):
            service, op = args[:2]
            rest = args[2:]
            dest = None
            if service == 's3' and op in ('cp', 'sync', 'mv'):
                vals = operands(rest)
                dest = vals[-1] if vals else None
            elif service == 's3api' and op in ('put-object', 'copy-object', 'upload-part', 'create-multipart-upload', 'complete-multipart-upload'):
                for j, arg in enumerate(rest):
                    if arg == '--bucket' and j + 1 < len(rest):
                        dest = rest[j + 1]
                    elif arg.startswith('--bucket='):
                        dest = arg.split('=', 1)[1]
            if bucket := bucket_of(dest):
                found.append((line, f'aws {service} {op}', bucket))
        elif exe == 'curl':
            put = any(x in ('-T', '--upload-file') or x.startswith('--upload-file=') for x in args)
            put |= any(x in ('-X', '--request') and j + 1 < len(args) and args[j + 1].upper() == 'PUT' for j, x in enumerate(args))
            put |= any(x.upper() in ('-XPUT', '--REQUEST=PUT') for x in args)
            if put:
                for arg in operands(args):
                    if arg.startswith(('https://', 'http://')) and (bucket := bucket_of(arg)):
                        found.append((line, 'curl PUT', bucket))
    return found


def python_writes(text):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', SyntaxWarning)
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return []
    bindings = {}
    def value(node, depth=0):
        if depth > 12:
            return '{?}'
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return bindings.get(node.id, '{?}')
        if isinstance(node, ast.JoinedStr):
            return ''.join(value(n.value if isinstance(n, ast.FormattedValue) else n, depth + 1) for n in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return value(node.left, depth + 1) + value(node.right, depth + 1)
        if isinstance(node, ast.BoolOp):
            parts = [value(n, depth + 1) for n in node.values]
            return next((v for v in parts if bucket_of(v)), '{?}')
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ('rstrip', 'strip'):
            return value(node.func.value, depth + 1).rstrip('/')
        return '{?}'
    # Small fixed point supports literal defaults, concatenation and f-strings without executing source.
    for _ in range(4):
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                v = value(node.value)
                for target in targets:
                    if isinstance(target, ast.Name) and (bucket_of(v) or target.id not in bindings):
                        bindings[target.id] = v
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        op = node.func.attr
        if op in PY_OPS:
            dest = next((value(k.value) for k in node.keywords if k.arg in ('Bucket', 'bucket', 'BucketName')), None)
            if dest is None and op in ('upload_file', 'upload_fileobj') and len(node.args) > 1:
                dest = value(node.args[1])
            if dest is None and op in ('put_object', 'copy_object') and node.args:
                dest = value(node.args[0])
            owner = node.func.value
            if dest is None and isinstance(owner, ast.Call) and isinstance(owner.func, ast.Attribute) and owner.func.attr == 'Bucket' and owner.args:
                dest = value(owner.args[0])
            if bucket := bucket_of(dest):
                found.append((node.lineno, op, bucket))
        if op in ('run', 'call', 'check_call', 'check_output', 'Popen') and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
            words = [value(n) for n in node.args[0].elts]
            # Existing code uses a function to select the mc executable.
            first = node.args[0].elts[0] if node.args[0].elts else None
            if isinstance(first, ast.Call) and isinstance(first.func, ast.Name) and first.func.id == '_mc':
                words[0] = 'mc'
            found.extend(command_writes(words, node.lineno))
    return found


def shell_writes(text):
    found = []
    assignments = {}
    for number, line in enumerate(text.replace('\\\n', ' ').splitlines(), 1):
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=';&|')
            lex.whitespace_split = True
            lex.commenters = '#'
            words = list(lex)
        except ValueError:
            continue
        for word in words:
            m = re.fullmatch(r'([A-Za-z_][A-Za-z_0-9]*)=(.*)', word)
            if m:
                expanded = re.sub(r'\$\{([A-Za-z_][A-Za-z_0-9]*)(?::-[^}]*)?\}|\$([A-Za-z_][A-Za-z_0-9]*)',
                                  lambda match: assignments.get(match.group(1) or match.group(2), '{?}'), m.group(2))
                if bucket_of(expanded):
                    assignments[m.group(1)] = expanded
        def expand(word):
            return re.sub(r'\$\{([A-Za-z_][A-Za-z_0-9]*)\}|\$([A-Za-z_][A-Za-z_0-9]*)',
                          lambda m: assignments.get(m.group(1) or m.group(2), '{?}'), word)
        chunk = []
        for word in words + [';']:
            if word and all(c in ';&|' for c in word):
                found.extend(command_writes([expand(w) for w in chunk], number))
                chunk = []
            else:
                chunk.append(word)
    return found


def git(repo, *args):
    try:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
        return subprocess.run(['git', '-c', 'core.fsmonitor=false', '-C', str(repo), *args], check=True, capture_output=True, env=env).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CheckError(f'cannot inspect git repository {repo}: {exc}') from exc


def common_dir(repo):
    return Path(os.fsdecode(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip())).resolve()


def discover(home, registry, selected):
    home = home.resolve()
    selected = selected.resolve()
    code = home / 'code'
    docker = home / 'docker'
    try:
        selected.relative_to(home)
    except ValueError as exc:
        raise CheckError('selected repository is outside --home; cannot determine canonical identity') from exc
    selected_top = Path(os.fsdecode(git(selected, 'rev-parse', '--show-toplevel').strip())).resolve()
    if selected_top != selected:
        raise CheckError('--repo must be a git worktree root')
    selected_common = common_dir(selected)
    repos = []
    for root in registry['roots']:
        base = home / root
        if not base.is_dir() or base.is_symlink():
            continue
        for directory, dirs, files in os.walk(base, followlinks=False):
            current = Path(directory)
            marker = current / '.git'
            if '.git' in dirs or ('.git' in files and marker.stat().st_size > 0):
                repos.append(current)
            dirs[:] = [d for d in dirs if d not in registry['skip_dirs'] and d != '.git'
                       and not (current / d).is_symlink()
                       and str(current / d) not in {str(home / p) for p in registry['skip_paths']}]
    repos.append(selected)
    # Map a selected worktree only through its actual git common directory, never by name.
    selected_canonical = selected
    if selected_common.name == '.git' and selected_common.parent != selected:
        selected_canonical = selected_common.parent
    def identity(path):
        try:
            return path.relative_to(code).as_posix()
        except ValueError:
            try:
                return '~/' + path.relative_to(home).as_posix() if path == docker or docker in path.parents else None
            except ValueError:
                return None
    selected_prefix = identity(selected_canonical)
    if selected_prefix is None:
        raise CheckError('selected repository has no canonical identity under --home/code or --home/docker')
    by_identity = {}
    blocked = []
    for repo in sorted(set(repos)):
        canonical = selected_canonical if repo == selected else repo
        prefix = identity(canonical)
        if prefix is None:
            # Tracked roots elsewhere may not receive code-relative exceptions.
            prefix = '~/' + repo.relative_to(home).as_posix()
        if repo != selected:
            try:
                same = common_dir(repo) == selected_common
            except CheckError:
                blocked.append(prefix)
                continue
            if same:
                continue
        by_identity[prefix] = repo
    by_identity[selected_prefix] = selected
    return sorted(by_identity.items()), blocked


def scan(repo: Path, source: Path, home: Path, registry: dict):
    allowed = exceptions(source)
    violations = []
    repos, blocked = discover(home, registry, repo)
    for prefix in blocked:
        violations.append({'path': prefix, 'line': 0, 'operation': 'unavailable git repository', 'bucket': ''})
    for prefix, root in repos:
        try:
            paths = git(root, 'ls-files', '-z').split(b'\0')
        except CheckError:
            violations.append({'path': prefix, 'line': 0, 'operation': 'unavailable git repository', 'bucket': ''})
            continue
        for raw in paths:
            if not raw:
                continue
            rel = os.fsdecode(raw)
            path = root / rel
            if path.is_symlink() or path.is_dir() or not path.exists():
                continue
            if path.suffix not in ('.py', '.sh', '.bash', '.zsh') and path.suffix:
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise CheckError(f'cannot read tracked file {prefix}/{rel}: {exc}') from exc
            if b'\0' in data:
                continue
            if not any(token in data for token in (b'mc', b'aws', b'curl', b'put_object', b'upload_file',
                                                    b'copy_object', b'upload_part', b'multipart_upload')):
                continue
            text = data.decode('utf-8', 'replace')
            if path.suffix == '.py':
                writes = python_writes(text)
            elif path.suffix in ('.sh', '.bash', '.zsh') or text.startswith(('#!/bin/sh', '#!/bin/bash', '#!/usr/bin/env bash', '#!/usr/bin/env sh')):
                writes = shell_writes(text)
            else:
                continue
            canonical = f'{prefix}/{rel}'
            for line, operation, bucket in writes:
                if not any(fnmatch.fnmatchcase(canonical, pattern) and bucket in buckets for pattern, buckets in allowed):
                    violations.append({'path': canonical, 'line': line, 'operation': operation, 'bucket': bucket})
    return violations
