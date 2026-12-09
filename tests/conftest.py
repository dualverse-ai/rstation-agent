import subprocess
import sys
from contextlib import ExitStack

import pytest

from common import pid_token, save


@pytest.fixture
def detached_job():
    with ExitStack() as cleanup:
        def register(runtime, *, helper=False):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                       start_new_session=True)
            cleanup.callback(process.wait, timeout=5)
            cleanup.callback(lambda: process.kill() if process.poll() is None else None)
            registration = runtime / 'gpu-jobs' / 'independent.json'
            pid_key, token_key = ('helper_pid', 'helper_token') if helper else ('pid', 'token')
            save(registration, {pid_key: process.pid, token_key: pid_token(process.pid)})
            return process, registration

        yield register


def write_mock_providers(path, environment):
    from recovery import routes

    lines = []
    for family in ('gemini', 'claude', 'codex'):
        prefix = 'RSTATION_WORKER_' + family.upper() + '_'
        if not all(environment.get(prefix + field) for field in ('API_KEY', 'BASE_URL')):
            continue
        pool = routes(family, environment)
        names = ['primary', 'backup', *(f'backup{i}' for i in range(2, len(pool)))]
        lines.append(f'{family.upper()}_PROVIDERS=' + ','.join(names[:len(pool)]))
        for name, route in zip(names, pool):
            lines.extend(f'{family.upper()}_{name}_{field.upper()}={value}'
                         for field, value in route.items()
                         if field in {'api_key', 'base_url', 'http_proxy', 'https_proxy'} and value)
    path.write_text('\n'.join(lines) + '\n')


@pytest.fixture(autouse=True)
def mock_provider_file(tmp_path, monkeypatch, request):
    """Materialize legacy fixture inputs before launching the real manager."""
    if request.module.__name__ in {'test_providers_live', 'test_providers',
                                   'test_native_messages', 'test_provider_relay',
                                   'test_provider_editor', 'test_native_auth'}:
        return
    from recovery import ResearchManager
    from providers import path_for

    initialize = ResearchManager.__init__
    initialized = set()

    def with_provider_file(self, run, config, environment, *args, **kwargs):
        path = path_for(run)
        if path not in initialized and (not path.exists() or not path.is_relative_to(tmp_path)):
            write_mock_providers(path, environment)
        initialized.add(path)
        initialize(self, run, config, environment, *args, **kwargs)

    monkeypatch.setattr(ResearchManager, '__init__', with_provider_file)
    # Scheduler fixtures use pipe-based fake natives and inspect upstream
    # launch settings. The native and relay suites exercise HTTP separately.
    monkeypatch.setattr(ResearchManager, '_relay_environment',
                        lambda self, name, work, session, family, model, pool, selected, config, env: env)
