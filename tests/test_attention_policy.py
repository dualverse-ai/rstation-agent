import pytest

from attention_policy import AttentionIncident, assess_attention


def assess(incident=None, **changes):
    facts = dict(worker='worker-a', now=100, sampled_at=100, needs_attention=True,
                 intentional_stop=False, review_after=20, max_sample_age=10)
    return assess_attention(incident, **{**facts, **changes})


def test_review_requires_fresh_samples_through_the_boundary():
    first = assess()
    assert first.incident == AttentionIncident('worker-a', 100, 100)
    assert not first.attention_due
    second = assess(first.incident, now=110, sampled_at=110)
    assert not second.attention_due
    before = assess(second.incident, now=125, sampled_at=119)
    assert not before.attention_due
    due = assess(before.incident, now=125, sampled_at=120)
    assert due.attention_due
    assert due.incident == AttentionIncident('worker-a', 100, 120)
    assert assess(due.incident, now=125, sampled_at=120) == due


def test_gap_and_identity_change_start_new_incidents():
    prior = AttentionIncident('worker-a', 60, 90)
    gap = assess(prior, now=101, sampled_at=101)
    other = assess(prior, worker='worker-b')
    assert gap.incident == AttentionIncident('worker-a', 101, 101)
    assert other.incident == AttentionIncident('worker-b', 100, 100)
    assert not gap.attention_due and not other.attention_due


def test_out_of_order_sample_cannot_rewind_incident_or_confirm_retry():
    prior = AttentionIncident('worker-a', 75, 99)
    result = assess(prior, sampled_at=98, needs_attention=False, retry_due_at=96)
    assert result.incident == prior
    assert not result.attention_due and result.retry == 'unknown'


@pytest.mark.parametrize('change', [dict(intentional_stop=True), dict(intentional_stop=None),
                                    dict(sampled_at=89), dict(sampled_at=101), dict(sampled_at=True),
                                    dict(sampled_at=float('inf')), dict(sampled_at=float('nan'))])
def test_intentional_or_unreliable_observation_clears_review_evidence(change):
    result = assess(AttentionIncident('worker-a', 70, 90), retry_due_at=95, **change)
    assert result.incident is None
    assert not result.attention_due and result.retry == 'unknown'


@pytest.mark.parametrize('status', [False, None])
def test_recovery_or_unknown_health_ends_attention_incident(status):
    prior = AttentionIncident('worker-a', 70, 90)
    assert assess(prior, needs_attention=status).incident is None


@pytest.mark.parametrize(('deadline', 'expected'), [
    (None, 'none'), (101, 'scheduled'), (100, 'overdue'), (99, 'overdue'),
    ('100', 'unknown'), (True, 'unknown'), (float('nan'), 'unknown'), (10**400, 'unknown'),
])
def test_retry_deadline_uses_observation_time_independently_of_attention(deadline, expected):
    result = assess(now=105, needs_attention=False, retry_due_at=deadline)
    assert result.retry == expected
    assert not result.attention_due


@pytest.mark.parametrize('change', [dict(now=float('nan')), dict(review_after=0),
                                    dict(max_sample_age=False)])
def test_invalid_policy_inputs_are_rejected(change):
    with pytest.raises(ValueError):
        assess(**change)
