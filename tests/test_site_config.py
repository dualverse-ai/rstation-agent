import json
import subprocess
import sys

import pytest

import fleet_collect
import fleet_dashboard
import site_config
from test_no_internal_names import provider_identifier_pattern


@pytest.fixture
def site_file(monkeypatch, tmp_path):
    path = tmp_path / "site.local.json"
    monkeypatch.setattr(site_config, "SITE_FILE", path)
    site_config.load_site_config.cache_clear()
    yield path
    site_config.load_site_config.cache_clear()


def test_private_identifiers_parse(site_file):
    identifiers = ["provider-relay.example", "example_gemini_key"]
    site_file.write_text(json.dumps({"private_identifiers": identifiers}), encoding="utf-8")
    assert site_config.load_site_config().private_identifiers == frozenset(identifiers)


@pytest.mark.parametrize("value", ["a", [None], [""], [" "], [chr(233)]])
def test_invalid_private_identifiers_use_defaults(site_file, value):
    site_file.write_text(
        json.dumps({"private_identifiers": value, "stream_relay_hosts": ["relay-a.example"]}),
        encoding="utf-8",
    )
    assert site_config.load_site_config() == site_config.SiteConfig()


def test_provider_domain_matches_subdomain():
    pattern = provider_identifier_pattern("provider-relay.example")
    assert pattern.search("https://api.PROVIDER-RELAY.EXAMPLE/path")
    assert not pattern.search("https://provider-relay.example.invalid/path")


def test_provider_key_matches_only_at_boundaries():
    pattern = provider_identifier_pattern("example_gemini_key")
    assert pattern.search("set EXAMPLE_GEMINI_KEY.")
    assert not pattern.search("unrelated_example_gemini_key")


@pytest.mark.parametrize("value", [None, "profile.env", {}, [42], [""], [" "], ["bad\0path"]])
def test_invalid_profile_env_paths_use_defaults(site_file, value):
    site_file.write_text(json.dumps({
        "profile_env_paths": value,
        "stream_relay_hosts": ["relay-a.example"],
    }))
    assert site_config.load_site_config() == site_config.SiteConfig()


def test_default_profile_env_paths(site_file, monkeypatch, tmp_path):
    site_file.write_text("{}")
    assert site_config.load_site_config().profile_env_paths is None
    monkeypatch.setattr(fleet_collect, "read_profile_environment", tuple)
    assert fleet_collect.profile_environment(tmp_path) == (
        tmp_path / ".env", tmp_path / ".internal/provider.env",
    )


def test_profile_env_paths_resolve_and_merge_in_order(site_file, monkeypatch, tmp_path):
    root = tmp_path / "install"
    home = tmp_path / "collector-home"
    root.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (root / "first.env").write_text("CODEX_API_KEY=first\nCLAUDE_API_KEY=first\n")
    (home / "second.env").write_text("CLAUDE_API_KEY=second\nGEMINI_API_KEY=second\n")
    last = tmp_path / "last.env"
    last.write_text("GEMINI_API_KEY=last\n")
    site_file.write_text(json.dumps({
        "profile_env_paths": ["first.env", "~/second.env", str(last)],
    }))
    paths = site_config.load_site_config().profile_env_paths
    assert paths == ("first.env", "~/second.env", str(last))
    assert fleet_collect.profile_environment(root, paths) == {
        "CODEX_API_KEY": "first", "CLAUDE_API_KEY": "second", "GEMINI_API_KEY": "last",
    }
    assert fleet_collect.profile_environment(root, ()) == {}


def test_remote_collector_rejects_invalid_profile_paths(tmp_path):
    script = fleet_dashboard.SOURCE / "fleet_collect.py"
    result = subprocess.run(
        [sys.executable, "-", "--host", "worker-a", "--profile-env-paths", "[42]", str(tmp_path)],
        input=script.read_bytes(), capture_output=True, check=False,
    )
    assert result.returncode == 2
    assert b"expected a JSON array of nonempty paths" in result.stderr


def test_dashboard_passes_profile_paths_to_remote_collector(site_file, monkeypatch, tmp_path):
    root = tmp_path / "install root"
    run = root / "agent_data" / "test-run"
    runtime = run / "test-worker" / ".runtime"
    runtime.mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({
        "workers": [{"name": "test-worker", "kind": "gemini"}],
    }))
    env = {
        "RSTATION_WORKER_GEMINI_API_KEY": "FIXTURE_KEY",
        "RSTATION_WORKER_GEMINI_BASE_URL": "https://relay.example",
    }
    pool = fleet_collect.configured_pool(env, "gemini")
    (runtime / "state.json").write_text(json.dumps({
        "route_index": 0,
        "providers": {"pool_sha256": fleet_collect.pool_fingerprint(pool)},
    }))
    home = tmp_path / "collector-home"
    home.mkdir()
    filename = "profile's file.env"
    (home / filename).write_text("".join(f"{key}={value}\n" for key, value in env.items()))
    site_file.write_text(json.dumps({"profile_env_paths": [".env", f"~/{filename}"]}))
    run_local = subprocess.run

    def run_via_local_shell(args, **kwargs):
        assert args[0] == "ssh"
        assert args[-2] == "worker-a"
        return run_local(["/bin/sh", "-c", args[-1]], **kwargs, cwd=tmp_path)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(fleet_dashboard.subprocess, "run", run_via_local_shell)
    script = (fleet_dashboard.SOURCE / "fleet_collect.py").read_bytes()
    without_profile = fleet_dashboard.collect_host("worker-a", [str(root)], script)
    assert without_profile["workers"][0]["provider_key_id"] is None

    store = fleet_dashboard.Store(tmp_path / "dashboard.db")
    fleet_dashboard.Collector(store, {"hosts": {"worker-a": [str(root)]}}).tick()
    worker, = store.view()["workers"]
    assert worker["provider_key_id"] == fleet_collect.key_metadata(
        env["RSTATION_WORKER_GEMINI_API_KEY"], env["RSTATION_WORKER_GEMINI_BASE_URL"],
        "gemini", 0, "fixture",
    )["id"]
    assert worker["provider_key_source"] == "matching saved route fingerprint"
