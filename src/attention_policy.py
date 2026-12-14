"""Review decisions from caller-supplied worker observations."""

from dataclasses import dataclass
import math
from typing import Literal


def positive_time(value):
    """Accept finite positive timestamps and durations, including integer seconds."""
    if type(value) not in (float, int) or value <= 0:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class AttentionIncident:
    worker: str
    first_sample_at: float
    last_sample_at: float


@dataclass(frozen=True)
class AttentionDecision:
    incident: AttentionIncident | None = None
    attention_due: bool = False
    retry: Literal['unknown', 'none', 'scheduled', 'overdue'] = 'unknown'


def assess_attention(incident, *, worker, now, sampled_at, needs_attention,
                     intentional_stop, review_after, max_sample_age, retry_due_at=None):
    """Return review evidence and the incident to retain for the next sample.

    Use a stable worker identity scoped to its installation. The caller supplies
    the health decision and the controller's retry deadline, including any grace
    period. The deadline applies when a retry is scheduled and no launch is active.
    """
    if not all(positive_time(value) for value in (now, review_after, max_sample_age)):
        raise ValueError('Supply a valid current time and positive review and sample intervals.')
    if not isinstance(worker, str) or not worker.strip():
        raise ValueError('Supply a worker identity.')
    if (intentional_stop is not False or not positive_time(sampled_at)
            or not 0 <= now - sampled_at <= max_sample_age):
        return AttentionDecision()

    if incident is not None and incident.worker == worker:
        if sampled_at < incident.last_sample_at:
            return AttentionDecision(incident)
        first_sample_at = (incident.first_sample_at
                           if sampled_at - incident.last_sample_at <= max_sample_age else sampled_at)
    else:
        first_sample_at = sampled_at

    if needs_attention is True:
        incident = AttentionIncident(worker, first_sample_at, sampled_at)
    else:
        incident = None

    if retry_due_at is None:
        retry = 'none'
    elif positive_time(retry_due_at):
        retry = 'overdue' if sampled_at >= retry_due_at else 'scheduled'
    else:
        retry = 'unknown'
    return AttentionDecision(incident, incident is not None and sampled_at - first_sample_at >= review_after,
                             retry)
