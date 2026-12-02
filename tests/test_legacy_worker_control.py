import copy
import time
import uuid

import pytest

import controller_guard
from common import read, save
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
