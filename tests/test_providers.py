"""Tests for providers.py: parsing, order, failover, the hourly retry, and no leaked keys."""
import pytest

import providers as p

FILE = """
# Gemini, cheapest first
GEMINI_PROVIDERS=ikun_uk,hapi,4router
GEMINI_ikun_uk_API_KEY=key-uk
GEMINI_ikun_uk_BASE_URL=https://uk.example/v1
GEMINI_hapi_API_KEY="key-hapi"
GEMINI_hapi_BASE_URL=https://hapi.example
GEMINI_hapi_HTTP_PROXY=http://proxy.example:8080
GEMINI_4router_API_KEY=key-4r
GEMINI_4router_BASE_URL=https://4router.example

CLAUDE_PROVIDERS=ikun_cc
CLAUDE_ikun_cc_API_KEY=key-cc
CLAUDE_ikun_cc_BASE_URL=https://cc.example
"""


def write(tmp_path, text=FILE):
    path = tmp_path / 'providers.env'
    path.write_text(text)
    return path


def test_reads_names_in_file_order(tmp_path):
    loaded = p.load(write(tmp_path))
    assert [provider.name for provider in loaded['gemini']] == ['ikun_uk', 'hapi', '4router']
    assert [provider.name for provider in loaded['claude']] == ['ikun_cc']
    assert 'codex' not in loaded
    assert loaded['gemini'][0].base_url == 'https://uk.example/v1'
    assert loaded['gemini'][1].api_key == 'key-hapi'  # quotes stripped
    assert loaded['gemini'][1].http_proxy == 'http://proxy.example:8080'


def test_launch_settings_name_the_family(tmp_path):
    gemini = p.load(write(tmp_path))['gemini']
    assert gemini[0].environment('gemini') == {
        'RSTATION_WORKER_GEMINI_API_KEY': 'key-uk',
        'RSTATION_WORKER_GEMINI_BASE_URL': 'https://uk.example/v1'}
    assert 'RSTATION_WORKER_GEMINI_HTTP_PROXY' in gemini[1].environment('gemini')


@pytest.mark.parametrize('text,missing', [
    ('GEMINI_PROVIDERS=hapi\nGEMINI_hapi_BASE_URL=https://h.example\n', 'API_KEY'),
    ('GEMINI_PROVIDERS=hapi\nGEMINI_hapi_API_KEY=k\n', 'BASE_URL'),
])
def test_missing_setting_names_the_provider_not_the_value(tmp_path, text, missing):
    with pytest.raises(ValueError) as error:
        p.load(write(tmp_path, text))
    assert 'hapi' in str(error.value) and missing in str(error.value)
    assert 'k' != str(error.value) and 'secret' not in str(error.value)


def test_rejects_a_bad_name_a_repeat_and_a_bad_address(tmp_path):
    for text, expected in (
            ('GEMINI_PROVIDERS=bad name\nGEMINI_bad name_API_KEY=k\n', 'name'),
            ('GEMINI_PROVIDERS=hapi,hapi\nGEMINI_hapi_API_KEY=k\nGEMINI_hapi_BASE_URL=https://h.example\n', 'twice'),
            ('GEMINI_PROVIDERS=hapi\nGEMINI_hapi_API_KEY=k\nGEMINI_hapi_BASE_URL=ftp://h.example\n', 'http')):
        with pytest.raises(ValueError) as error:
            p.load(write(tmp_path, text))
        assert expected in str(error.value)


def test_missing_file_says_where_it_should_be(tmp_path):
    with pytest.raises(ValueError) as error:
        p.load(tmp_path / 'providers.env')
    assert 'providers.env' in str(error.value)


def test_starts_cheapest_and_moves_on_after_a_failure(tmp_path):
    gemini = p.load(write(tmp_path))['gemini']
    state, now = {}, 1000.0
    assert [provider.name for provider in p.ordered(gemini, state, now)] == ['ikun_uk', 'hapi', '4router']
    p.failed(gemini, state, 'ikun_uk', now)
    assert state['route_current'] == 'hapi'
    assert [provider.name for provider in p.ordered(gemini, state, now + 60)] == ['hapi', '4router', 'ikun_uk']


def test_tries_the_cheapest_again_after_an_hour(tmp_path):
    gemini = p.load(write(tmp_path))['gemini']
    state, now = {}, 1000.0
    p.failed(gemini, state, 'ikun_uk', now)
    assert p.ordered(gemini, state, now + p.RETRY_FIRST_SECONDS - 1)[0].name == 'hapi'
    assert p.ordered(gemini, state, now + p.RETRY_FIRST_SECONDS)[0].name == 'ikun_uk'


def test_success_stays_put_without_cancelling_the_hour(tmp_path):
    """A working provider is not a reason to go straight back to one that just failed."""
    gemini = p.load(write(tmp_path))['gemini']
    state = {}
    p.failed(gemini, state, 'ikun_uk', 1000.0)
    p.succeeded(state, 'hapi', 1001.0)
    assert p.ordered(gemini, state, 1002.0)[0].name == 'hapi'
    assert p.ordered(gemini, state, 1000.0 + p.RETRY_FIRST_SECONDS)[0].name == 'ikun_uk'


def test_a_removed_provider_is_forgotten(tmp_path):
    state = {'route_current': '4router', 'route_failed_at': 1000.0}
    remaining = p.load(write(tmp_path, """
GEMINI_PROVIDERS=ikun_uk,hapi
GEMINI_ikun_uk_API_KEY=k1
GEMINI_ikun_uk_BASE_URL=https://uk.example
GEMINI_hapi_API_KEY=k2
GEMINI_hapi_BASE_URL=https://hapi.example
"""))['gemini']
    assert [provider.name for provider in p.ordered(remaining, state, 1001.0)] == ['ikun_uk', 'hapi']
    assert 'route_current' not in state


def test_failure_of_an_unknown_provider_changes_nothing(tmp_path):
    gemini = p.load(write(tmp_path))['gemini']
    state = {}
    p.failed(gemini, state, 'gone', 1000.0)
    assert state == {}


def test_printing_a_provider_never_shows_its_key_or_proxy_credentials(tmp_path):
    secret, proxy = 'sk-SYNTHETIC-SECRET-123', 'http://user:PROXYPASS@proxy.example:8080'
    path = write(tmp_path, f"""GEMINI_PROVIDERS=hapi
GEMINI_hapi_API_KEY={secret}
GEMINI_hapi_BASE_URL=https://hapi.example
GEMINI_hapi_HTTP_PROXY={proxy}
GEMINI_hapi_HTTPS_PROXY={proxy}
""")
    loaded = p.load(path)
    for shown in (repr(loaded), str(loaded), repr(loaded['gemini'][0]), f"{loaded['gemini']}"):
        assert secret not in shown and 'PROXYPASS' not in shown
    assert 'hapi' in repr(loaded['gemini'][0])


def test_refresh_lists_names_in_order_and_no_keys(tmp_path):
    report = p.refresh(write(tmp_path))
    assert '1. ikun_uk' in report and '2. hapi' in report and '3. 4router' in report
    assert 'next launch' in report
    for secret in ('key-uk', 'key-hapi', 'key-4r', 'key-cc'):
        assert secret not in report


def roster(tmp_path, main_text=FILE):
    """<data>/providers.env plus an empty roster folder, as on a host."""
    data = tmp_path / 'agent_data'
    run = data / 'math_rlvr'
    (run / 'claude_1').mkdir(parents=True)
    (run / 'claude_2').mkdir()
    (data / 'providers.env').write_text(main_text)
    return run


SHARED = FILE + """
CLAUDE_PROVIDERS=cc_a,cc_b,cc_c
CLAUDE_cc_a_API_KEY=ka
CLAUDE_cc_a_BASE_URL=https://a.example
CLAUDE_cc_b_API_KEY=kb
CLAUDE_cc_b_BASE_URL=https://b.example
CLAUDE_cc_c_API_KEY=kc
CLAUDE_cc_c_BASE_URL=https://c.example
"""


def names(listed):
    return [provider.name for provider in listed]


def test_worker_without_override_uses_the_main_order(tmp_path):
    run = roster(tmp_path, SHARED)
    assert names(p.for_worker(run, 'claude_1', 'claude')) == ['cc_a', 'cc_b', 'cc_c']


def test_one_roster_with_two_different_worker_orders(tmp_path):
    """H6 Math: claude_1 uses three routes, claude_2 two, under one roster."""
    run = roster(tmp_path, SHARED)
    (run / 'claude_2' / 'providers.env').write_text('CLAUDE_PROVIDERS=cc_b,cc_a\n')
    assert names(p.for_worker(run, 'claude_1', 'claude')) == ['cc_a', 'cc_b', 'cc_c']
    assert names(p.for_worker(run, 'claude_2', 'claude')) == ['cc_b', 'cc_a']


def test_roster_override_applies_to_every_worker_and_worker_override_wins(tmp_path):
    run = roster(tmp_path, SHARED)
    (run / 'providers.env').write_text('CLAUDE_PROVIDERS=cc_c\n')
    (run / 'claude_2' / 'providers.env').write_text('CLAUDE_PROVIDERS=cc_b\n')
    assert names(p.for_worker(run, 'claude_1', 'claude')) == ['cc_c']
    assert names(p.for_worker(run, 'claude_2', 'claude')) == ['cc_b']


def test_override_can_use_a_provider_defined_but_not_in_the_default_order(tmp_path):
    run = roster(tmp_path, SHARED + 'CLAUDE_cc_x_API_KEY=kx\nCLAUDE_cc_x_BASE_URL=https://x.example\n')
    (run / 'claude_2' / 'providers.env').write_text('CLAUDE_PROVIDERS=cc_x,cc_a\n')
    assert names(p.for_worker(run, 'claude_2', 'claude')) == ['cc_x', 'cc_a']


def test_override_for_another_family_leaves_this_family_alone(tmp_path):
    run = roster(tmp_path, SHARED)
    (run / 'providers.env').write_text('GEMINI_PROVIDERS=hapi\n')
    assert names(p.for_worker(run, 'claude_1', 'claude')) == ['cc_a', 'cc_b', 'cc_c']
    assert names(p.for_worker(run, 'claude_1', 'gemini')) == ['hapi']


def test_override_naming_an_undefined_provider_names_it(tmp_path):
    run = roster(tmp_path, SHARED)
    (run / 'claude_2' / 'providers.env').write_text('CLAUDE_PROVIDERS=cc_gone\n')
    with pytest.raises(ValueError) as error:
        p.for_worker(run, 'claude_2', 'claude')
    assert 'cc_gone' in str(error.value) and 'API_KEY' in str(error.value)


def test_keys_in_an_override_file_are_ignored(tmp_path):
    """Overrides carry order only; a key there never reaches a launch."""
    run = roster(tmp_path, SHARED)
    (run / 'claude_2' / 'providers.env').write_text(
        'CLAUDE_PROVIDERS=cc_a\nCLAUDE_cc_a_API_KEY=WRONG\nCLAUDE_cc_a_BASE_URL=https://wrong.example\n')
    provider = p.for_worker(run, 'claude_2', 'claude')[0]
    assert provider.api_key == 'ka' and provider.base_url == 'https://a.example'


def test_main_help_shows_providers_and_where_the_file_lives():
    import subprocess, sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    top = subprocess.run([sys.executable, str(root / 'main.py'), '--help'], capture_output=True, text=True).stdout
    assert 'providers' in top and 'providers.env' in top
