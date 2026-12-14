from dataclasses import replace
from uuid import UUID

import pytest

from fresh_restart_policy import BoundResponse, RestartSafety, follow_up_fresh_restart, fresh_restart_arguments


REQUEST_ID = str(UUID(int=1))
SAFETY = RestartSafety(owner_verified=True, controller_managed=True, process_absent=True,
                       idle=True, unrestricted=True, paused=False, stopped=False)
STATUS = dict(worker='worker-a', revision=3, session_id='old-session', request=None)


def test_request_arguments_match_public_queue_api_and_preserve_input():
    status = dict(STATUS, fresh_session={'phase': 'bound'}, model='test-model', provider_route='primary')
    original = status.copy()
    assert fresh_restart_arguments(status, request_id=REQUEST_ID, safety=SAFETY) == {
        'expected_revision': 3, 'expected_session': 'old-session', 'request_id': REQUEST_ID,
    }
    assert status == original


@pytest.mark.parametrize(('change', 'reason'), [
    (dict(owner_verified=False), 'ownership'),
    (dict(controller_managed=False), 'controller-managed'),
    (dict(stopped=True), 'stopped'),
    (dict(paused=True), 'paused'),
    (dict(paused=None), 'paused'),
    (dict(unrestricted=False), 'restriction'),
    (dict(process_absent=False), 'Process absence'),
    (dict(process_absent=1), 'Process absence'),
    (dict(idle=False), 'Concurrent work'),
])
def test_restart_is_held_when_safety_is_unverified(change, reason):
    with pytest.raises(ValueError, match=reason):
        fresh_restart_arguments(STATUS, request_id=REQUEST_ID, safety=replace(SAFETY, **change))


@pytest.mark.parametrize('change', [dict(request={'id': REQUEST_ID}), dict(fresh_session=None),
                                    dict(fresh_session={'phase': 'unconfirmed'}),
                                    dict(revision=True), dict(revision=2**63 - 1),
                                    dict(session_id=None), dict(session_id='invalid session')])
def test_restart_rejects_competing_requests_or_invalid_saved_state(change):
    with pytest.raises(ValueError):
        fresh_restart_arguments({**STATUS, **change}, request_id=REQUEST_ID, safety=SAFETY)


def test_request_requires_explicit_uuid_and_known_pending_request_status():
    with pytest.raises(ValueError, match='UUID'):
        fresh_restart_arguments(STATUS, request_id='invalid', safety=SAFETY)
    with pytest.raises(ValueError, match='request status is unknown'):
        fresh_restart_arguments(dict(worker='worker-a', revision=3, session_id='old-session'),
                                request_id=REQUEST_ID, safety=SAFETY)


@pytest.fixture
def attempt(tmp_path):
    proposal = dict(id=REQUEST_ID, worker=STATUS['worker'], status='pending', previous_launch=5,
                    workspace=dict(path=str(tmp_path), device=1, inode=2), route='primary',
                    spec=dict(action='fresh', expected_revision=3, expected_session='old-session'),
                    identity=dict(base_sha256='a' * 64, model='test-model', control_revision=3,
                                  session_id='old-session'), process_group=None, expected_block=None)
    receipt = dict(proposal, status='applied', finished_at=110, revision=4)
    response = BoundResponse(REQUEST_ID, proposal['worker'], proposal['workspace'], 6, 'new-session', 115)
    return proposal, receipt, response


def follow(proposal, **changes):
    times = dict(now=115, requested_at=100, receipt_timeout=30, response_timeout=20)
    return follow_up_fresh_restart(proposal, **{**times, **changes})


def test_follow_up_uses_separate_deadlines_and_late_proof(attempt):
    proposal, receipt, response = attempt
    assert follow(proposal, now=129, response=response) == 'awaiting_receipt'
    assert follow(proposal, now=130, response=response) == 'receipt_timeout'
    late_receipt = dict(receipt, finished_at=125)
    assert follow(proposal, now=144, receipt=late_receipt) == 'awaiting_response'
    assert follow(proposal, now=145, receipt=late_receipt) == 'response_timeout'
    assert follow(proposal, receipt=receipt, response=response) == 'recovered'
    assert follow(proposal, now=145, receipt=late_receipt, response=replace(response, at=144)) == 'recovered'


def test_follow_up_reports_only_correlated_rejections(attempt):
    proposal, receipt, response = attempt
    rejected = dict(receipt, status='rejected')
    assert follow(proposal, receipt=rejected, response=response) == 'rejected'
    assert follow(proposal, receipt=dict(rejected, worker='worker-b')) == 'awaiting_receipt'
    assert follow(proposal, receipt={'status': 'rejected', 'finished_at': 110}) == 'awaiting_receipt'


@pytest.mark.parametrize('change', [dict(id=str(UUID(int=2))), dict(workspace={'inode': 3}),
                                    dict(route='backup'), dict(previous_launch=4), dict(status=None),
                                    dict(finished_at=99), dict(finished_at=116), dict(revision=3)])
def test_unrelated_or_unverified_receipt_cannot_confirm_application(attempt, change):
    proposal, receipt, response = attempt
    assert follow(proposal, receipt={**receipt, **change}, response=response) == 'awaiting_receipt'


@pytest.mark.parametrize('change', [dict(request_id=str(UUID(int=2))), dict(worker='worker-b'),
                                    dict(workspace={'inode': 3}), dict(launch=5), dict(launch=True),
                                    dict(session_id='old-session'), dict(session_id=''), dict(at=110),
                                    dict(at=116), dict(at=float('inf'))])
def test_unrelated_response_cannot_confirm_recovery(attempt, change):
    proposal, receipt, response = attempt
    assert follow(proposal, receipt=receipt, response=replace(response, **change)) == 'awaiting_response'
