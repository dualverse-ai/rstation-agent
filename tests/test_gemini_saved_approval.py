import hashlib
import json
import os
import sqlite3
from contextlib import nullcontext
from types import SimpleNamespace
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from gemini_failover import begin, guard, latest_launch
import gemini_saved_approval as approval
from test_gemini_rotation import Manager


def test_issuer_is_standalone_and_unprivileged_issuance_denied(tmp_path):
    if os.geteuid() == 0:
        pytest.skip('Requires an unprivileged test runner.')
    script = tmp_path / 'issuer.py'
    script.write_bytes(Path(approval.__file__).read_bytes())
    result = subprocess.run([sys.executable, '-I', str(script)], input=b'{}',
                            capture_output=True)
    assert result.returncode != 0
    assert b'issuance failed' in result.stderr


def test_issuer_atomic_immutable_binding(tmp_path, monkeypatch):
    record = dict(operation='recover_saved_gemini_turn', sid='11111111-2222-4333-8444-555555555555',
                  launch=4, event_count=9, journal_sha256='b' * 64, input_step=3, prior_reply_step=1,
                  prior_tool_steps=[2], workspace=dict(path='/work/researcher', device=1, inode=2))
    fd = os.open(tmp_path, os.O_DIRECTORY)
    monkeypatch.setattr(approval, 'approval_directory', lambda directory: nullcontext(fd))
    monkeypatch.setattr(approval, 'os', SimpleNamespace(
        **{key: getattr(os, key) for key in ('open', 'fdopen', 'link', 'fchmod', 'fsync', 'unlink',
                                            'fsencode', 'O_WRONLY', 'O_CREAT', 'O_EXCL', 'O_NOFOLLOW')},
        geteuid=lambda: 0, fstat=lambda fd: SimpleNamespace(st_uid=0, st_mode=os.fstat(fd).st_mode)))
    try:
        name = approval.issue(record)
        assert approval.issue(record) == name
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o444
        with pytest.raises(ValueError, match='different'):
            approval.issue({**record, 'launch': 5})
        with pytest.raises(ValueError, match='metadata'):
            approval.issue({**record, 'workspace': {**record['workspace'], 'path': '/work/../etc'}})
        with pytest.raises(ValueError, match='Duplicate'):
            approval.decode_record(b'{"operation":1,"operation":2}')
        assert json.loads((tmp_path / name).read_text()) == record
        assert list(tmp_path.iterdir()) == [tmp_path / name]
    finally:
        os.close(fd)


@pytest.mark.parametrize('condition', ('approved', 'missing', 'forged_mode', 'forged_link',
                                       'digest', 'workspace', 'session', 'launch',
                                       'active', 'tool', 'refusal', 'store_missing'))
def test_recover_one_approved_launch(tmp_path, monkeypatch, condition, detached_job):
    m = Manager()
    m.run = tmp_path
    state = m.states['w']
    sid = '11111111-2222-4333-8444-555555555555'
    state.pop('worker_control')
    state.update(token=sid, launches=4, status='blocked', blocked_reason='gemini_unclassified_failure')
    begin(state, m.routes, 0, 'carbon')
    rotation = state['gemini_rotation']
    rotation['session'] = sid
    if condition == 'active':
        m.active_sessions['w'] = object()
    path = latest_launch(m, 'w').transcript_path
    path.parent.mkdir(parents=True)
    work = tmp_path / 'w'
    if condition == 'approved':
        process, registration = detached_job(path.parent.parent)
        original_registration = registration.read_bytes()
    store = work / '.home/.gemini/antigravity-cli/conversations' / (sid + '.db')
    if condition != 'store_missing':
        store.parent.mkdir(parents=True)
        with sqlite3.connect(store) as db:
            db.execute('CREATE TABLE evidence (id INTEGER)')

    def step(kind, index, state='DONE', **extra):
        return dict(event='step_update', step_update=dict(conversation_id=sid, step_type=kind,
                                                          step_index=index, state=state, **extra))

    events = [
        dict(event='init', conversation_id=sid),
        step('agent_response', 1, text_delta='Earlier answer. '),
        step('tool', 2, 'ACTIVE'), step('tool', 2),
        step('user_input', 3),
        step('agent_response', 4, 'ERROR'),
        step('error_message', 5),
        step('agent_response', 6, text_delta='New answer.'),
        dict(event='result', result=dict(conversation_id=sid, status='SUCCESS',
                                         response='Earlier answer. New answer.')),
    ]
    if condition == 'tool':
        events.pop(3)
    if condition == 'refusal':
        events[-1]['result']['stop_reason'] = 'refusal'
    raw = ''.join(json.dumps(event) + '\n' for event in events).encode()
    path.write_bytes(raw)
    record = dict(operation='recover_saved_gemini_turn', sid=sid, launch=4, event_count=len(events),
                  journal_sha256=hashlib.sha256(raw).hexdigest(), input_step=3, prior_reply_step=1,
                  prior_tool_steps=[2], workspace=dict(path=str(work), device=work.stat().st_dev,
                                                        inode=work.stat().st_ino))
    if condition == 'digest':
        record['journal_sha256'] = 'a' * 64
    if condition == 'session':
        record['sid'] = 'another-session'
    if condition == 'launch':
        record['launch'] += 1
    if condition == 'workspace':
        record['workspace']['inode'] += 1
    directory = tmp_path / 'approvals'
    directory.mkdir()
    filename = directory / (hashlib.sha256(os.fsencode(work)).hexdigest() + '.json')
    if condition != 'missing':
        filename.write_text(json.dumps(record))
        filename.chmod(0o644 if condition == 'forged_mode' else 0o444)
    if condition == 'forged_link':
        target = directory / 'target'
        filename.rename(target)
        filename.symlink_to(target)
    # Exercise file ownership and no-follow checks through the actual reader.
    # The tempfile hierarchy cannot itself meet the root-only ancestor policy.
    fd = os.open(directory, os.O_DIRECTORY)
    monkeypatch.setattr(approval, 'approval_directory', lambda directory: nullcontext(fd))
    if os.geteuid() != 0 and condition not in ('forged_link', 'forged_mode'):
        def trusted_test_file(fd):
            return SimpleNamespace(st_uid=0, st_mode=os.fstat(fd).st_mode)
        monkeypatch.setattr(approval, 'os', SimpleNamespace(
            fdopen=os.fdopen, open=os.open, fstat=trusted_test_file, fsencode=os.fsencode,
            path=os.path))
    try:
        assert guard(m, 'w') == (condition == 'approved')
        assert path.read_bytes() == raw
        if condition == 'approved':
            assert process.poll() is None and registration.read_bytes() == original_registration
            assert state['token'] == sid and state['launches'] == 4
            assert rotation['saved_recovery_launch'] == 4
            state.update(status='blocked', blocked_reason='gemini_unclassified_failure')
            assert not guard(m, 'w')
    finally:
        os.close(fd)
