"""Check public Git paths and blobs without printing matched data."""

import argparse
from collections import Counter
from pathlib import Path
import re
import subprocess
import sys


RULES = {
    'deployment-only path': re.compile(
        rb'(?:^|/)(?:\.internal|agent_data|\.aws|\.codex|\.claude)(?:/|$)'
        rb'|(?:^|/)(?:\.env(?!\.example$)(?:\.[^/]+)?|providers\.env)$'
        rb'|^compat/(?!README\.md$)', re.I),
    'internal endpoint': re.compile(
        rb'(?i)\b(?:https?|ssh|sftp)://(?:[^\s/@]+@)?'
        rb'(?:[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|corp|lan|local)'
        rb'|(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){1,3})'
        rb'(?=[:/\s"\x27]|$)'),
    'concrete home path': re.compile(
        rb'(?i)/(?:home|users)/(?!example(?:/|\b)|user(?:/|\b)|alice(?:/|\b)|bob(?:/|\b))'
        rb'[a-z_][a-z0-9_.-]*/'),
    'private key block': re.compile(
        rb'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----\s+[A-Za-z0-9+/=\r\n]{24,}'),
}


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, stderr=subprocess.DEVNULL)


def denylist(root):
    try:
        lines = (root / '.internal/public-denylist.txt').read_bytes().splitlines()
    except FileNotFoundError:
        return None
    values = {line.strip() for line in lines if line.strip() and not line.lstrip().startswith(b'#')}
    if not values:
        return None
    return re.compile(rb'(?<![\w.-])(?:' + b'|'.join(map(re.escape, sorted(values))) +
                      rb')(?![\w.-])', re.I)


def check(root, staged):
    args = ('ls-files', '--stage', '-z') if staged else ('ls-tree', '-r', '-z', 'HEAD')
    local = denylist(root)
    counts = Counter()
    seen = {}
    for entry in git(root, *args).split(b'\0'):
        if not entry:
            continue
        metadata, path = entry.split(b'\t', 1)
        mode, second, third = metadata.split()
        if (staged and third != b'0') or mode == b'160000':
            counts['unscannable Git entry'] += 1
            continue
        oid = second if staged else third
        if oid not in seen:
            content = git(root, 'cat-file', 'blob', oid.decode('ascii'))
            if b'\0' in content:
                content = b'\0'.join(re.findall(rb'[\t\r\n -~]{4,}', content))
            hits = {name for name, rule in RULES.items()
                    if name != 'deployment-only path' and rule.search(content)}
            if local and local.search(content):
                hits.add('local denylist')
            seen[oid] = hits
        hits = set(seen[oid])
        if RULES['deployment-only path'].search(path):
            hits.add('deployment-only path')
        if RULES['concrete home path'].search(path):
            hits.add('concrete home path')
        if local and local.search(path):
            hits.add('local denylist')
        counts.update(hits)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--staged', action='store_true', help='Check the Git index instead of HEAD.')
    args = parser.parse_args()
    try:
        root = Path(git(None, 'rev-parse', '--show-toplevel').decode().rstrip('\n'))
        counts = check(root, args.staged)
    except (OSError, ValueError, subprocess.CalledProcessError):
        print('Public tree check failed to read Git data or the local denylist.', file=sys.stderr)
        return 2
    for category, count in sorted(counts.items()):
        print(f'{category}: {count} tracked entries', file=sys.stderr)
    return int(bool(counts))


if __name__ == '__main__':
    sys.exit(main())
