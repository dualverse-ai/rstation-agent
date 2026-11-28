"""A driver's inherited stdout/stderr is one counter with multiple holders."""
import pytest

import fleet_collect as collect


@pytest.fixture
def holders(monkeypatch):
    table = {
        10: {'parent': 1, 'token': '100'},
        11: {'parent': 10, 'token': '101'},
        12: {'parent': 10, 'token': '102'},
        13: {'parent': 1, 'token': '103'},
    }
    live = {pid: info['token'] for pid, info in table.items()}
    monkeypatch.setattr(collect, 'alive', lambda pid, token: live.get(pid) == token)

    def select(pids, *, declared=False, step=750):
        sample = collect.training_progress(f'run_p20 step {step} loss 3.1 1200 ms\n'.encode())
        candidates = {pid: sample for pid in pids}
        sources = {'declared': candidates if declared else {}, 'fds': candidates if not declared else {}}
        return collect.select_job_writer(sources, 10, table)

    return table, live, select


def test_shared_driver_log_advances_with_stable_holder_identity(holders):
    table, live, select = holders
    first, identity = select([10, 11, 12])
    second, next_identity = select([12, 10, 11], step=751)
    assert (first['step'], second['step']) == (750, 751)
    assert identity == next_identity == [[[10, '100'], [11, '101'], [12, '102']]]

    # A process exit or replacement starts a different observation interval.
    assert select([10, 11])[1] != identity
    assert select([10])[1] != identity
    table[12]['token'] = live[12] = '200'
    assert select([10, 11, 12])[1] != identity


def test_unique_descendant_and_orphan_wrapper_have_distinct_identities(holders):
    _, _, select = holders
    assert select([10, 11])[1] == [11, '101']
    assert select([10])[1] == [10, '100']


@pytest.mark.parametrize('pids,declared', [([11, 12], False), ([10, 11, 13], False), ([10, 11, 12], True)])
def test_ambiguous_sources_are_rejected(holders, pids, declared):
    _, _, select = holders
    assert select(pids, declared=declared) is None


def test_dead_member_and_inconsistent_counters_are_rejected(holders):
    table, live, select = holders
    del live[12]
    assert select([10, 11, 12]) is None
    live[12] = table[12]['token']
    sources = {'declared': {}, 'fds': {10: {'step': 750}, 11: {'step': 750}, 12: {'step': 751}}}
    assert collect.select_job_writer(sources, 10, table) is None
    sources['fds'][12] = None
    assert collect.select_job_writer(sources, 10, table) is None
