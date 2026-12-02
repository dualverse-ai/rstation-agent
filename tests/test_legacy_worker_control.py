import copy
import json
import time
import uuid

import pytest

import controller_guard
from common import read, save
import main
import providers
import worker_control as control
from test_recovery_ladder import NAME, OLD, slot


def old_request(manager, work, *, model=None, change_route=False, restart=False):
    folder = work / '.runtime'
    return dict(
        id=str(uuid.uuid4()),
        spec=dict(expected_revision=0, model=model, provider_route=2 if change_route else None,
                  change_route=change_route, restart=restart),
        status='pending', created_at=time.time(), session_id=OLD, process_group=None,
        expected_block=None, workspace=control.workspace_identity(folder),
        base_sha256=control.fingerprint(control.base_settings(manager.config, NAME)),
        pool_sha256='b' * 64,
    )


@pytest.mark.parametrize('change_route', [False, True])
@pytest.mark.parametrize('status', ['applied', 'rejected'])
def test_historical_receipt_is_readable_and_archived(slot, change_route, status):
    manager, _, _, work = slot
    folder = work / '.runtime'
    state = manager.states[NAME]
    state.pop('blocked_reason', None)
    manager.persist(NAME)
    request = old_request(manager, work, model='fixture-model', change_route=change_route)
    result = dict(request, status=status, finished_at=time.time())
    if status == 'applied':
        result.update(revision=1)
    else:
        result.update(reason='fixture')
    save(folder / control.RECEIPT, result)
    assert control.read_control_receipt(folder) == result
    control.queue_request(manager.run, NAME, expected_revision=0, model='another-model')
    archive, = folder.glob('worker-control-legacy-receipt-*.json')
    assert read(archive) == result


@pytest.mark.parametrize('model,restart', [('fixture-model', False), (None, True), (None, False)])
def test_pending_legacy_settings_keep_supported_intent(slot, monkeypatch, model, restart):
    manager, _, _, work = slot
    folder = work / '.runtime'
    state = manager.states[NAME]
    state.pop('blocked_reason', None)
    manager.persist(NAME)
    request = old_request(manager, work, model=model, change_route=True, restart=restart)
    previous = dict(old_request(manager, work), status='rejected', reason='old', finished_at=time.time())
    save(folder / control.RECEIPT, previous)
    save(folder / control.REQUEST, request)
    assert control.read_request(folder, strict=True) == request
    attempts = []
    monkeypatch.setattr(controller_guard, 'reclaim_idle_clis',
                        lambda *_, **kwargs: attempts.append('idle checkpoint') or True)
    before = copy.deepcopy(state)
    assert bool(control.checkpoint_requested(work)) == bool(model or restart)
    control._process_requests(manager)
    assert not (folder / control.REQUEST).exists()
    receipt = control.read_control_receipt(folder)
    assert receipt['id'] == request['id']
    archive, = folder.glob('worker-control-legacy-receipt-*.json')
    assert read(archive) == previous
    if model or restart:
        assert attempts == ['idle checkpoint']
        assert receipt['status'] == 'applied'
        applied = manager.states[NAME]['worker_control']
        assert applied['settings'] == ({'model': model} if model else {})
        assert 'provider_route' not in applied and 'pool_sha256' not in applied
        assert manager.states[NAME]['token'] == OLD
    else:
        assert not attempts and manager.states[NAME] == before
        assert receipt['status'] == 'rejected'
        assert 'superseded by providers.env' in receipt['reason']


@pytest.mark.parametrize('retry', ['new', 'explicit-id', 'implicit-id'])
def test_cli_restart_writes_legacy_checkpoint_envelope(slot, monkeypatch, capsys, retry):
    manager, _, _, work = slot
    folder = work / '.runtime'
    state = manager.states[NAME]
    state.pop('blocked_reason', None)
    state['providers'] = {'revision': 0, 'pool_sha256': 'b' * 64}
    manager.persist(NAME)
    registry = manager.run / '.provider-control/providers.json'
    staged = {'revision': 1, 'workers': {NAME: {'revision': 1, 'before_revision': 0}}}
    save(registry, staged)
    provider_file = providers.path_for(manager.run)
    provider_file.write_text(
        'GEMINI_PROVIDERS=second,first\n'
        'GEMINI_first_API_KEY=fixture-first\nGEMINI_first_BASE_URL=http://127.0.0.1:1\n'
        'GEMINI_second_API_KEY=fixture-second\nGEMINI_second_BASE_URL=http://127.0.0.1:2\n'
        'GEMINI_second_HTTPS_PROXY=http://127.0.0.1:3\n'
    )
    legacy_shape = old_request(manager, work, restart=True)
    if retry != 'new':
        pending = dict(legacy_shape)
        pending.pop('pool_sha256')
        save(folder / control.REQUEST, pending)

    monkeypatch.setenv('RSTATION_AGENT_DATA', str(manager.run.parent))
    args = ['worker', manager.run.name, NAME, 'restart', '--expect-revision', '0']
    if retry == 'explicit-id':
        args.extend(['--request-id', legacy_shape['id']])

    def restart():
        main.main(args)
        return json.loads(capsys.readouterr().out)

    request = restart()
    # The archived wrapper requires this exact envelope, including the digest.
    assert request.keys() == legacy_shape.keys()
    assert request['spec'] == legacy_shape['spec']
    assert request['session_id'] == OLD
    expected_pool = [
        dict(api_key='fixture-second', base_url='http://127.0.0.1:2',
             http_proxy='', https_proxy='http://127.0.0.1:3'),
        dict(api_key='fixture-first', base_url='http://127.0.0.1:1',
             http_proxy='', https_proxy=''),
    ]
    assert request['pool_sha256'] == control.fingerprint(expected_pool)
    assert request['pool_sha256'] != state['providers']['pool_sha256']
    if retry != 'new':
        assert request == {**pending, 'pool_sha256': request['pool_sha256']}
    assert control.read_request(folder, strict=True) == request

    # A new order affects routing independently of the pending restart.
    provider_file.write_text(provider_file.read_text().replace('second,first', 'first,second'))
    assert restart() == request
    control.process_requests(manager)
    receipt = control.read_control_receipt(folder)
    assert receipt == dict(request, status='applied', revision=1, finished_at=receipt['finished_at'])
    assert restart() == receipt
    assert not (folder / control.REQUEST).exists()
    assert manager.states[NAME]['token'] == OLD
    assert 'pool_sha256' not in manager.states[NAME]['worker_control']
    assert read(registry) == staged


def test_restart_uses_legacy_digest_if_named_file_is_missing(slot):
    manager, _, _, work = slot
    state = manager.states[NAME]
    state.pop('blocked_reason', None)
    state['providers'] = {'pool_sha256': 'b' * 64}
    manager.persist(NAME)
    providers.path_for(manager.run).unlink()
    request = control.queue_request(manager.run, NAME, expected_revision=0, restart=True)
    assert request['pool_sha256'] == state['providers']['pool_sha256']
    assert request['session_id'] == OLD
    assert control.read_request(work / '.runtime', strict=True) == request
