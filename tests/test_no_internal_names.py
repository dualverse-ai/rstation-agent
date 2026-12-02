"""Keep deployment identifiers out of repository text files."""
import ipaddress
import os
from pathlib import Path
import re
import subprocess

from site_config import load_site_config


ROOT = Path(__file__).resolve().parents[1]
CACHES = {".git", ".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__",
          ".venv", "venv", "node_modules", ".cache"}
IPV4 = re.compile(r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\w]|\.[0-9])")
DOCUMENTATION = tuple(ipaddress.IPv4Network(network) for network in
                      ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))
HOME_PATH = re.compile(r"(?<![\w/.-])/(?:mnt/c/)?(?:home|root|users)/[^\s\"'`]+", re.I)
ACCOUNT = re.compile(r"(?<![a-z0-9])(?:rsr_[0-9a-f]+|z409y[e])", re.I)


def source_files():
    if (ROOT / ".git").exists():
        files = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        yield from (ROOT / os.fsdecode(name) for name in files.split(b"\0") if name)
        return
    for folder, directories, files in os.walk(ROOT):
        directories[:] = sorted(set(directories) - CACHES)
        for name in sorted(files):
            path = Path(folder) / name
            if path != ROOT / "site.local.json":
                yield path


def public_ipv4(line):
    for match in IPV4.finditer(line):
        try:
            address = ipaddress.IPv4Address(match[0])
        except ValueError:
            continue
        if address.is_global and not address.is_multicast and not address.is_reserved and not any(
            address in network for network in DOCUMENTATION
        ):
            return True
    return False


def provider_identifier_pattern(identifier):
    suffix = r"(?![\w-]|\.[\w.-])" if "." in identifier else r"(?![\w-])"
    return re.compile(r"(?<![\w-])" + re.escape(identifier) + suffix, re.I)


def test_no_internal_names():
    site = load_site_config()
    hosts = site.stream_relay_hosts | site.failed_claim_hosts
    local_hosts = [
        re.compile(r"(?<![\w.-])" + re.escape(host) + r"(?![\w-]|\.[\w.-])", re.I)
        for host in sorted(hosts)
    ]
    providers = [provider_identifier_pattern(name) for name in sorted(site.private_identifiers)]
    matches = []
    for path in source_files():
        if not path.is_file() or path.is_symlink():
            continue
        raw = path.read_bytes()
        if b"\0" in raw:
            continue
        for number, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            for category, found in (
                ("public IPv4 address", public_ipv4(line)),
                ("absolute home path", HOME_PATH.search(line)),
                ("account identifier", ACCOUNT.search(line)),
                ("local hostname", any(pattern.search(line) for pattern in local_hosts)),
                ("provider identifier", any(pattern.search(line) for pattern in providers)),
            ):
                if found:
                    matches.append(f"{path.relative_to(ROOT)}:{number}: {category}")
    assert not matches, "Internal identifiers found:\n" + "\n".join(matches)
