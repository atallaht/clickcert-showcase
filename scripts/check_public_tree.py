#!/usr/bin/env python3
"""Reject private-content artifacts in every reachable Git tree or a staged snapshot."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
VENDOR = 'static/vendor/pdfjs/6.4.299/'
MANIFEST = VENDOR + 'manifest.json'
IMAGES = {
    'static/email-logo.png', 'docs/images/dashboard.png', 'docs/images/analytics.png',
    'docs/images/practice.png', 'docs/images/mock-exam.png',
}
PRIVATE_DIRS = {'banks', 'fixtures', 'sources', 'data', 'backups', 'qa'}
TEXT_TYPES = {'.py', '.md', '.ini', '.txt', '.yml', '.yaml', '.html', '.css', '.js', '.svg'}
SENSITIVE = {
    'production item or release marker': rb'\b(?:LCSW-\d{3,}|UNAUDITED-gen\d+)\b',
    'private content operations': (rb'/opt/data/' rb'projects/|\blcsw-study-bank\b|'
                                   rb'\b(?:gen_questions|run_batches)\.py\b|\bglm-\d+\.\d+[-a-z]+:cloud\b'),
    'bank export structure': rb'(?s)\A\s*\{(?=.*"bank_version"\s*:)(?=.*"items"\s*:\s*\[)',
    'private or signing key': rb'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----',
    'provider credential': rb'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{35,}|(?:sk|rk)_live_[A-Za-z0-9]{16,}|re_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{18,})\b',
    'production tracking embed': rb'<script\b[^>]*\bsrc=[\'\"]https://analytics\.clickcert\.org/',
    'Git LFS pointer': rb'\Aversion https://git-lfs\.github\.com/spec/',
}


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT,
                                   env={**os.environ, 'GIT_NO_REPLACE_OBJECTS': '1'})


def problems(trees):
    scanned = {}
    for tree in trees:
        entries = {}
        for row in git('ls-tree', '-r', '-z', tree).split(b'\0'):
            if not row:
                continue
            meta, name = row.split(b'\t', 1)
            mode, kind, oid = meta.decode().split()
            entries[name.decode()] = mode, kind, oid
        manifest = entries.get(MANIFEST)
        declared = {}
        if manifest and manifest[1] == 'blob':
            try:
                declared = json.loads(git('cat-file', 'blob', manifest[2]))['files']
                if not isinstance(declared, dict) or set(declared) != {
                        name.removeprefix(VENDOR) for name in entries
                        if name.startswith(VENDOR) and name != MANIFEST}:
                    yield MANIFEST, 'vendor files do not match the manifest inventory'
                    declared = {}
            except (ValueError, KeyError, TypeError):
                yield MANIFEST, 'invalid vendor manifest'
        elif any(name.startswith(VENDOR) for name in entries):
            yield MANIFEST, 'vendor manifest missing'
        for name, (mode, kind, oid) in entries.items():
            path = PurePosixPath(name)
            if mode not in ('100644', '100755') or kind != 'blob':
                yield name, 'links and submodules are not allowed'
                continue
            if (any(part.lower() in PRIVATE_DIRS for part in path.parts[:-1])
                    or path.name.lower().startswith('.env')):
                yield name, 'private data path'
                continue
            if name == MANIFEST:
                continue
            if name.startswith(VENDOR):
                if sha256(git('cat-file', 'blob', oid)).hexdigest() != declared.get(name.removeprefix(VENDOR)):
                    yield name, 'vendor checksum mismatch'
                continue
            if name in IMAGES:
                if not git('cat-file', 'blob', oid).startswith(b'\x89PNG\r\n\x1a\n'):
                    yield name, 'invalid PNG signature'
                continue
            if path.suffix.lower() not in TEXT_TYPES and name not in {'.gitignore', 'LICENSE', 'NOTICE'}:
                yield name, 'unapproved asset type (including exports, databases, PDFs and archives)'
                continue
            if oid not in scanned:
                body = git('cat-file', 'blob', oid)
                if b'\x00' in body:
                    scanned[oid] = ['binary payload in text file']
                else:
                    try:
                        body.decode('utf-8')
                        scanned[oid] = [label for label, pat in SENSITIVE.items() if re.search(pat, body)]
                    except UnicodeDecodeError:
                        scanned[oid] = ['non-UTF-8 payload in text file']
            for label in scanned[oid]:
                yield name, label


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--staged', action='store_true', help='also inspect the current index; useful before the first commit')
    args = parser.parse_args()
    if git('rev-parse', '--is-shallow-repository').strip() != b'false':
        sys.exit('Refusing a shallow repository; fetch complete history first.')
    for ref in git('for-each-ref', '--format=%(refname)').decode().splitlines():
        if ref.startswith('refs/replace/') or subprocess.run(
                ['git', 'rev-parse', '--quiet', '--verify', f'{ref}^{{commit}}'],
                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, 'GIT_NO_REPLACE_OBJECTS': '1'}).returncode:
            sys.exit('Refusing a replacement ref or a ref that does not point to a commit.')
    trees = set(git('log', '--all', '--format=%T').decode().splitlines())
    if args.staged:
        trees.add(git('write-tree').decode().strip())
    if not trees:
        sys.exit('No trees to verify. Use --staged before the first commit.')
    failures = sorted(set(problems(sorted(trees))))
    if failures:
        for name, label in failures:
            # Never echo file contents or matched strings, even for a failure.
            print(f'{name!r}: {label}', file=sys.stderr)
        return 1
    print(f'Public-content policy passed on {len(trees)} distinct Git tree(s).')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
