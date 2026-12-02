"""Load optional site.local.json beside the launcher or dashboard.

stream_relay_hosts and failed_claim_hosts are lists of DNS hostnames.
private_identifiers lists provider endpoint domains and key or group names for the publication guard.
retained_paths maps launcher_root and output to paths used by make_retained.
profile_env_paths is an ordered list of files. The collector expands ~ on its host
and resolves relative paths against its installation root. When omitted, it reads
.env and .internal/provider.env in that order. Other omitted fields default to
empty. An unreadable or invalid file uses all defaults.
"""
from dataclasses import dataclass, field
from functools import lru_cache
import json
import logging
from pathlib import Path
import re

from fleet_collect import validate_profile_env_paths


SITE_FILE = Path(__file__).resolve().with_name("site.local.json")
LOG = logging.getLogger(__name__)
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


@dataclass(frozen=True)
class SiteConfig:
    stream_relay_hosts: frozenset[str] = frozenset()
    failed_claim_hosts: frozenset[str] = frozenset()
    retained_paths: dict[str, str] = field(default_factory=dict)
    private_identifiers: frozenset[str] = frozenset()
    profile_env_paths: tuple[str, ...] | None = None


def _hosts(values):
    if not isinstance(values, list):
        raise ValueError
    hosts = set()
    for value in values:
        if not isinstance(value, str) or not value.isascii():
            raise ValueError
        host = value.lower()
        if len(host) > 253 or not all(LABEL.fullmatch(label) for label in host.split(".")):
            raise ValueError
        hosts.add(host)
    return frozenset(hosts)


def _private_identifiers(values):
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip() or not value.isascii()
        for value in values
    ):
        raise ValueError
    return frozenset(values)


@lru_cache(maxsize=1)
def load_site_config():
    """Read the site file once per process and warn once if defaults are used."""
    try:
        values = json.loads(SITE_FILE.read_text(encoding="utf-8"))
        if not isinstance(values, dict):
            raise ValueError
        paths = values.get("retained_paths", {})
        if not isinstance(paths, dict) or any(
            key not in {"launcher_root", "output"}
            or not isinstance(value, str) or not value.strip() or "\0" in value
            for key, value in paths.items()
        ):
            raise ValueError
        return SiteConfig(
            _hosts(values.get("stream_relay_hosts", [])),
            _hosts(values.get("failed_claim_hosts", [])),
            paths,
            _private_identifiers(values.get("private_identifiers", [])),
            validate_profile_env_paths(values["profile_env_paths"])
            if "profile_env_paths" in values else None,
        )
    except FileNotFoundError:
        LOG.warning("site.local.json is absent. Using default site settings.")
    except (OSError, ValueError, RecursionError):
        LOG.warning("site.local.json is unreadable or malformed. Using default site settings.")
    return SiteConfig()
