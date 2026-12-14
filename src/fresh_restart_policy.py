"""Prepare an explicit fresh conversation request and verify its outcome."""

from collections.abc import Mapping
from dataclasses import dataclass
import re
from uuid import UUID

from attention_policy import positive_time


@dataclass(frozen=True)
class RestartSafety:
    """Facts from one current snapshot of the intended worker and workspace."""

    owner_verified: bool
    controller_managed: bool  # The current controller exclusively manages this worker.
    process_absent: bool  # Verified wrapper, native process and group absence.
    idle: bool  # No pending tools, active jobs or session handoff.
    unrestricted: bool  # No restriction, refusal or other recovery hold.
    paused: bool
    stopped: bool


def valid_session_id(value):
    return isinstance(value, str) and re.fullmatch(r'[!-~]{1,200}', value) is not None


def fresh_restart_arguments(status: Mapping, *, request_id, safety: RestartSafety):
    """Return keyword arguments for worker_control.queue_fresh for this worker.

    Use the existing controller and operator approval flow. Gather these facts
    together under the caller's synchronization and recheck before approval.
    """
    checks = (
        (safety.owner_verified is True, 'Worker or workspace ownership is unverified.'),
        (safety.controller_managed is True, 'Worker lifecycle is not exclusively controller-managed.'),
        (safety.stopped is False, 'Worker is stopped or stop status is unknown.'),
        (safety.paused is False, 'Worker is paused or pause status is unknown.'),
        (safety.unrestricted is True, 'Resolve the existing restriction or recovery hold.'),
        (safety.process_absent is True, 'Process absence is unverified.'),
        (safety.idle is True, 'Concurrent work or a pending handoff may exist.'),
    )
    for allowed, reason in checks:
        if not allowed:
            raise ValueError(reason)
    if 'request' not in status or status['request'] is not None:
        raise ValueError('Worker control request status is unknown or a request is pending.')
    if 'fresh_session' in status:
        fresh = status['fresh_session']
        if not isinstance(fresh, Mapping) or fresh.get('phase') != 'bound':
            raise ValueError('The previous fresh session has not been confirmed.')

    revision, session_id = status.get('revision'), status.get('session_id')
    if type(revision) is not int or not 0 <= revision <= 2**63 - 2 or not valid_session_id(session_id):
        raise ValueError('Supply the current revision and saved session from worker status.')
    try:
        canonical = isinstance(request_id, str) and str(UUID(request_id)) == request_id
    except ValueError:
        canonical = False
    if not canonical:
        raise ValueError('Supply a canonical request UUID.')
    return dict(expected_revision=revision, expected_session=session_id, request_id=request_id)


@dataclass(frozen=True)
class BoundResponse:
    """A real model response attributed to a confirmed fresh launch."""

    request_id: str
    worker: str
    workspace: Mapping
    launch: int
    session_id: str
    at: float


def follow_up_fresh_restart(proposal: Mapping, *, requested_at, now, receipt_timeout, response_timeout,
                            receipt=None, response: BoundResponse | None = None):
    """Check one attempt using the queue_fresh proposal and its controller receipt.

    Pass response evidence captured from the bound launch itself. A timeout is
    a review outcome. Keep the proposal and request time to check again later.
    """
    if (not all(positive_time(value) for value in (now, requested_at, receipt_timeout, response_timeout))
            or requested_at > now):
        raise ValueError('Supply valid request and observation times and positive timeouts.')
    spec = proposal['spec']
    if proposal['status'] != 'pending' or spec['action'] != 'fresh':
        raise ValueError('Supply the original pending fresh proposal.')

    if isinstance(receipt, Mapping) and all(
            key in receipt and receipt[key] == value for key, value in proposal.items() if key != 'status'):
        finished_at = receipt.get('finished_at')
        if positive_time(finished_at) and requested_at <= finished_at <= now:
            status = receipt.get('status')
            if status == 'rejected':
                return 'rejected'
            revision = receipt.get('revision')
            if (status == 'applied' and type(revision) is int
                    and revision == spec['expected_revision'] + 1):
                if (response is not None and response.request_id == proposal['id']
                        and response.worker == proposal['worker'] and response.workspace == proposal['workspace']
                        and type(response.launch) is int and response.launch > proposal['previous_launch']
                        and valid_session_id(response.session_id)
                        and response.session_id != spec['expected_session']
                        and positive_time(response.at) and finished_at < response.at <= now):
                    return 'recovered'
                return 'response_timeout' if now - finished_at >= response_timeout else 'awaiting_response'

    return 'receipt_timeout' if now - requested_at >= receipt_timeout else 'awaiting_receipt'
