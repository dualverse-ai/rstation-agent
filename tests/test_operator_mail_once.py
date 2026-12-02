from datetime import datetime
import json
import os
import sys
from types import SimpleNamespace

import pytest

import live_cli
from common import save
from live_cli import LiveCLI
from messages import Messages


def launch(workspace, sid=None, kind='gemini'):
    return LiveCLI(SimpleNamespace(workspace=str(workspace), kind=kind, conversation=sid,
                                   model='test', prompt='Continue.'))


def send_mail(cli):
    pending = cli.messages.pending(native_session=cli.native_session)
    assert len(pending) == 1
    cli.send_pending(pending)
    assert b'operator instruction' in cli.output
    return pending[0]['id']


def gemini_receipt(cli, sid, step=1558):
    cli.stream_event({'event': 'step_update', 'step_update': {
        'step_type': 'user_input', 'state': 'DONE', 'step_index': step,
        'conversation_id': sid}})


def receive_in_old_session(workspace):
    cli = launch(workspace, 'S')
    cli.messages.add('operator instruction')
    send_mail(cli)
    gemini_receipt(cli, 'S')
    row, = cli.messages.list()
    assert row['status'] == 'received'
    return row


def receipt_times(row):
    return row['first_received_at'], row['received_at']


def test_reload_before_result_settles_mail_once(tmp_path):
    save(tmp_path / '.runtime/state.json', {'launches': 116})
    original = receive_in_old_session(tmp_path)
    save(tmp_path / '.runtime/state.json', {'launches': 117})
    resumed = launch(tmp_path, 'S')
    assert resumed.messages.pending(native_session='S') == []
    row, = resumed.messages.list()
    assert row['status'] == 'delivered'
    assert row['delivered_at']
    assert row['received_sid'] == 'S'
    assert receipt_times(row) == receipt_times(original)


def test_reload_resends_unacknowledged_mail_once(tmp_path):
    cli = launch(tmp_path, 'S')
    number = cli.messages.add('operator instruction')
    assert send_mail(cli) == number
    assert cli.messages.list()[0]['status'] == 'sent'
    resumed = launch(tmp_path, 'S')
    assert send_mail(resumed) == number
    assert resumed.messages.pending(native_session='S') == []
    gemini_receipt(resumed, 'S')
    resumed.finish()
    assert resumed.messages.list()[0]['status'] == 'delivered'


def test_fresh_session_receives_previous_sessions_mail_once(tmp_path):
    original = receive_in_old_session(tmp_path)
    fresh = launch(tmp_path)
    assert send_mail(fresh) == original['id']
    gemini_receipt(fresh, 'S2', step=1)
    row, = fresh.messages.list()
    assert row['received_sid'] == 'S'
    assert [receipt['sid'] for receipt in row['receipts']] == ['S2']
    assert receipt_times(row) == receipt_times(original)
    resumed = launch(tmp_path, 'S2')
    assert resumed.messages.pending(native_session='S2') == []
    assert resumed.messages.list()[0]['status'] == 'delivered'


def test_legacy_receipt_requeues(tmp_path):
    cli = launch(tmp_path, 'S')
    number = cli.messages.add('operator instruction')
    cli.messages.mark([number], 'received')
    original, = cli.messages.list()
    assert 'received_sid' not in original
    resumed = launch(tmp_path, 'S')
    assert resumed.messages.list()[0]['status'] == 'queued'
    assert send_mail(resumed) == number
    gemini_receipt(resumed, 'S')
    assert receipt_times(resumed.messages.list()[0]) == receipt_times(original)


def test_live_loop_excludes_queued_mail_received_by_current_sid(tmp_path, monkeypatch):
    script = tmp_path / 'native.py'
    script.write_text(
        'import json, sys\n'
        'for line in sys.stdin:\n'
        '    content = json.loads(line)["message"]["content"]\n'
        '    print(json.dumps({"event": "test_input", "content": content}), flush=True)\n'
        '    if "valid live mail" in content:\n'
        '        break\n'
    )
    seen = []
    cli = launch(tmp_path)
    cli.args.command = [sys.executable, str(script), '--model', 'test', '-p', 'Continue.']

    def capture(event):
        if event.get('event') == 'test_input':
            seen.append(event['content'])
            if seen == ['Continue.']:
                cli.messages.add('operator instruction')
                number = cli.messages.list()[0]['id']
                cli.messages.mark([number], 'received', native_session='S')
                cli.messages.recover(native_session='S2')
                cli.messages.add('valid live mail')
                cli.stream_event({'event': 'init', 'conversation_id': 'S'})

    monkeypatch.setattr(live_cli, 'emit', capture)
    assert cli.run_native() == 1
    assert len(seen) == 2
    assert 'valid live mail' in seen[1]
    assert 'operator instruction' not in seen[1]
    assert cli.messages.list()[0]['status'] == 'queued'


def test_repeat_receipt_and_two_reloads_leave_original_receipt(tmp_path):
    original = receive_in_old_session(tmp_path)
    cli = launch(tmp_path, 'S2')
    send_mail(cli)
    gemini_receipt(cli, 'S2')
    cli.messages.mark([original['id']], 'received', native_session='unrelated')
    cli.messages.mark([original['id']], 'queued')
    assert cli.messages.list()[0]['status'] == 'received'
    row, = cli.messages.list()
    assert row['received_sid'] == 'S'
    assert [receipt['sid'] for receipt in row['receipts']] == ['S2']
    once = launch(tmp_path, 'S2')
    twice = launch(tmp_path, 'S2')
    assert twice.messages.list() == once.messages.list()
    row, = twice.messages.list()
    assert row['status'] == 'delivered'
    assert receipt_times(row) == receipt_times(original)
    assert twice.messages.pending(native_session='S2') == []


def test_approved_fresh_request_transfers_only_previous_sessions_receipt(tmp_path, monkeypatch):
    import worker_control

    original = receive_in_old_session(tmp_path)
    messages = Messages(tmp_path)
    other_id = messages.add('unrelated old-session mail')
    messages.mark([other_id], 'received', native_session='other')
    save(tmp_path / '.runtime/state.json', {'fresh_session': {
        'previous_session_id': 'S', 'native_id': 'S2'}})
    monkeypatch.setattr(worker_control, 'fresh_state_record',
                        lambda folder, state: {'request': {'id': 'fresh-request'}, 'native_id': 'S2'})
    monkeypatch.setattr(worker_control, 'validate_fresh_wrapper', lambda *args: None)
    monkeypatch.setenv('RSTATION_FRESH_START', 'fresh-request')
    cli = launch(tmp_path, kind='claude')
    script = tmp_path / 'native.py'
    script.write_text(
        'import json, sys\n'
        'item = json.loads(sys.stdin.readline())["message"]["content"]\n'
        'assert "operator instruction" in item and "unrelated" not in item\n'
        'print(json.dumps({"type": "user", "session_id": "S2", "message": {"content": item}}))\n'
    )
    cli.args.command = [sys.executable, str(script), '--model', 'test', 'Continue.',
                        '--session-id', 'S2']
    assert cli.run_native() == 1
    row, unrelated = cli.messages.list()
    assert row['status'] == 'received' and row['received_sid'] == 'S'
    assert [receipt['sid'] for receipt in row['receipts']] == ['S2']
    assert receipt_times(row) == receipt_times(original)
    assert unrelated['status'] == 'received' and unrelated['received_sid'] == 'other'
    resumed = launch(tmp_path, 'S2', kind='claude')
    assert resumed.messages.list()[0]['status'] == 'delivered'
    assert resumed.messages.pending(conversation='fresh-request', native_session='S2') == []

LEGACY_RECEIVED_AT = '2026-12-02T00:00:15+00:00'
LEGACY_STAMP = datetime.fromisoformat(LEGACY_RECEIVED_AT).timestamp()


def legacy_message_37(workspace, *, transcript=True, launch_sid='S'):
    runtime = workspace / '.runtime'
    save(runtime / 'operator_messages.json', {'next': 38, 'messages': [{
        'id': 37, 'text': 'operator instruction', 'status': 'received',
        'received_at': LEGACY_RECEIVED_AT}]})
    save(runtime / 'state.json', {'token': 'S', 'launches': 117,
                                  'started': LEGACY_STAMP + 30 if transcript else LEGACY_STAMP - 10})
    if transcript:
        for number, start, sid in [(116, LEGACY_STAMP - 10, launch_sid),
                                   (117, LEGACY_STAMP + 30, 'S')]:
            folder = runtime / f'launch_{number:06d}'
            folder.mkdir()
            (folder / 'prompt.txt').write_text('Continue.')
            os.utime(folder / 'prompt.txt', (start, start))
            (folder / 'transcript.jsonl').write_text(json.dumps({
                'step_update': {'conversation_id': sid, 'step_type': 'user_input',
                                'state': 'DONE', 'step_index': 1558}}) + '\n')
    return runtime


@pytest.mark.parametrize('transcript', [True, False])
def test_message_37_legacy_receipt_settles_on_resume(tmp_path, transcript):
    legacy_message_37(tmp_path, transcript=transcript)
    resumed = launch(tmp_path, 'S')
    row, = resumed.messages.list()
    assert row['id'] == 37 and row['status'] == 'delivered'
    assert row['received_sid'] == 'S'
    assert receipt_times(row) == (LEGACY_RECEIVED_AT, LEGACY_RECEIVED_AT)
    assert resumed.messages.pending(native_session='S') == []


def test_message_37_fresh_after_same_sid_resume_records_new_receipt(tmp_path):
    legacy_message_37(tmp_path)
    assert launch(tmp_path, 'S').messages.list()[0]['status'] == 'delivered'
    fresh = launch(tmp_path)
    assert send_mail(fresh) == 37
    gemini_receipt(fresh, 'S2', step=1)
    fresh.messages.mark([37], 'received', native_session='S2')
    row, = fresh.messages.list()
    assert row['received_sid'] == 'S'
    assert receipt_times(row) == (LEGACY_RECEIVED_AT, LEGACY_RECEIVED_AT)
    receipt, = row['receipts']
    assert receipt['sid'] == 'S2' and receipt['at'] != LEGACY_RECEIVED_AT
    resumed = launch(tmp_path, 'S2')
    assert resumed.messages.list()[0]['status'] == 'delivered'
    assert resumed.messages.pending(native_session='S2') == []
    assert resumed.messages.list()[0]['receipts'] == [receipt]


@pytest.mark.parametrize('change', ['recovery', 'fresh', 'adoption', 'other_launch_sid', 'inactive'])
def test_message_37_ambiguous_evidence_requeues_once(tmp_path, change):
    runtime = legacy_message_37(tmp_path, launch_sid='other' if change == 'other_launch_sid' else 'S')
    changed = LEGACY_STAMP + 1
    if change == 'recovery':
        save(runtime / 'session-recovery/1796169616-launch-000116/recovery.json', {'at': changed})
    elif change == 'fresh':
        save(runtime / 'state.json', {'token': 'S', 'launches': 117, 'fresh_session': {
            'native_id': 'S', 'phase': 'bound', 'bound_at': changed}})
    elif change == 'adoption':
        history = runtime / 'session-adoption-history/request.json'
        save(history, {'request': {'created_at': LEGACY_STAMP - 20}, 'previous_state': {'token': 'other'}})
        os.utime(history, (changed, changed))
    elif change == 'inactive':
        prompt_file = runtime / 'launch_000116/prompt.txt'
        os.utime(prompt_file, (changed, changed))
    resumed = launch(tmp_path, 'S')
    row, = resumed.messages.list()
    assert row['status'] == 'queued' and 'received_sid' not in row
    assert send_mail(resumed) == 37
    assert resumed.messages.pending(native_session='S') == []
    gemini_receipt(resumed, 'S', step=1646)
    resumed.finish()
    row, = resumed.messages.list()
    assert row['status'] == 'delivered'
    assert receipt_times(row) == (LEGACY_RECEIVED_AT, LEGACY_RECEIVED_AT)
    assert len(row['receipts']) == 1 and row['receipts'][0]['sid'] == 'S'
    assert row['receipts'][0]['at'] != LEGACY_RECEIVED_AT
