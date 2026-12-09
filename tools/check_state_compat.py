"""Compare synthetic durable state and GPU fence behavior across launcher trees."""
import argparse
import fcntl
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid


OLD = 'f95f2296-2197-4d47-8a8a-307d065bb5bd'
NEW = '08d84413-baab-4208-ad3c-b260e3220d76'
REQUEST = '73651cb9-de8b-4578-b2f9-89f5a2c08fb7'


def fresh_fixture(control, folder, phase, backend, route, previous, approved=False):
    identity = dict(base_sha256='a' * 64, pool_sha256='b' * 64, model='fixture',
                    control_revision=3, session_id=OLD, pin=None, provider_revision=0)
    request = dict(id=REQUEST, spec=dict(action='fresh', expected_revision=3, expected_session=OLD),
                   worker=folder.parent.name, workspace=control.workspace_identity(folder), identity=identity,
                   route=route, previous_launch=previous, process_group=None, expected_block=None, status='pending')
    native = NEW if approved else str(uuid.uuid5(uuid.NAMESPACE_OID, REQUEST))
    record = dict(request=request, native_id=native) if approved else None
    if backend == 'gemini':
        native = NEW if phase == 'bound' else None
    sid = native if phase == 'bound' else None
    fresh = dict(id=REQUEST, native_id=native, request=None if approved else request, route=route,
                 workspace=request['workspace'], previous_session_id=OLD, phase=phase)
    count = previous
    if phase != 'ready':
        count += 1
        fresh['launch'] = f'launch_{count:06d}'
    if backend == 'gemini':
        fresh.update(backend='gemini', route_key='c' * 64)
    state = dict(session_id=sid, request_id=REQUEST, revision=4, base_sha256=identity['base_sha256'],
                 pool_sha256=identity['pool_sha256'], provider_route=None, settings={})
    return dict(fresh_session=fresh, worker_control=state, token=sid, launches=count,
                providers={'revision': 1}), record


def write_journal(path, events, suffix=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(event) + '\n' for event in events) + suffix)


def control_records(control, folder):
    state, _ = fresh_fixture(control, folder, 'ready', 'other', 1, 0)
    request = state['fresh_session']['request']
    settings = dict(id=REQUEST, spec=dict(expected_revision=3, model='fixture',
                    provider_route=None, change_route=False, restart=True), created_at=1,
                    session_id=OLD, process_group=None, expected_block=None, workspace=request['workspace'],
                    base_sha256='a' * 64, pool_sha256='b' * 64, status='pending')
    results = {}
    for kind, record in [('fresh', request), ('settings', settings),
                         ('legacy-route', {**settings, 'spec': {**settings['spec'],
                                                              'provider_route': 1, 'change_route': True}})]:
        (folder / control.REQUEST).write_text(json.dumps(record))
        parsed = control.read_request(folder)
        if parsed is not None:
            results[f'control/request/{kind}'] = parsed
        for status, fields in [('applied', {'revision': 4}), ('rejected', {'reason': 'fixture'})]:
            receipt = dict(record, status=status, finished_at=2, **fields)
            (folder / control.RECEIPT).write_text(json.dumps(receipt))
            try:
                parsed = control.read_control_receipt(folder)
            except ValueError:
                continue
            if parsed is not None:
                results[f'control/receipt/{kind}/{status}'] = parsed
            if kind == 'fresh':
                (folder / control.fresh_receipt(REQUEST)).write_text(json.dumps(receipt))
                parsed = control.read_receipt(folder, REQUEST)
                if parsed is not None:
                    results[f'control/fresh-receipt/{status}'] = parsed
    return results


def recovery_class(recovery, folder, state, backend):
    reason = state.get('blocked_reason')
    if reason is None:
        return 'automatic'
    if reason in getattr(recovery, 'RECOVERY_HOLDS', ()):
        return 'held'
    retry = getattr(recovery.ResearchManager, '_retry_legacy_hold', None)
    if retry is None:
        # Older managers route unconfirmed fresh starts through _recover_refusal.
        return 'automatic' if reason == 'fresh_session_unconfirmed' else 'held'
    name = folder.parent.name
    candidate = dict(state)
    manager = SimpleNamespace(states={name: candidate}, run=folder.parent.parent,
                              worker=lambda _: {'kind': 'gemini' if backend == 'gemini' else 'claude'},
                              active_sessions={}, persist=lambda _: None, _publish_recovery_alert=lambda _: None)
    retry(manager, name)
    return 'automatic' if candidate.get('blocked_reason') is None else 'held'


def state_checks(folder):
    import controller_guard
    import gemini_failover
    import recovery
    import worker_control as control
    from recovery import ResearchManager
    from station.workers.job_manager import CliJobManager

    results = control_records(control, folder)
    classes = {}

    def record_state(name, accepted, state):
        results[name] = accepted
        classes[name] = recovery_class(recovery, folder, state, backend)

    for backend in ('gemini', 'other'):
        for phase in ('ready', 'started', 'unconfirmed', 'bound'):
            for route in (1, 2):
                for previous in (0, 17):
                    state, _ = fresh_fixture(control, folder, phase, backend, route, previous)
                    record = control.fresh_state_record(folder, state)
                    if record is not None:
                        record_state(f'fresh/{backend}/{phase}/{route}/{previous}', record['native_id'], state)
        if backend == 'other':
            original = control.approved
            try:
                for phase in ('ready', 'started', 'unconfirmed', 'bound'):
                    state, approval = fresh_fixture(control, folder, phase, backend, 1, 0, approved=True)
                    control.approved = lambda _: approval
                    record = control.fresh_state_record(folder, state)
                    if record is not None:
                        record_state(f'fresh/legacy-approval/{phase}', record['native_id'], state)
            finally:
                control.approved = original

        cases = ('missing', 'init', 'partial', 'invalid', 'prior', 'conflict')
        if backend == 'gemini':
            cases += ('explicit-conflict',)
        for case in cases:
            state, _ = fresh_fixture(control, folder, 'started', backend, 1, 0)
            if control.fresh_state_record(folder, state) is None:
                continue
            fresh = state['fresh_session']
            sid = NEW if backend == 'gemini' else fresh['native_id']
            init = {'event': 'init', 'conversation_id': sid} if backend == 'gemini' else {
                'type': 'system', 'subtype': 'init', 'session_id': sid}
            prior = {**init, 'conversation_id' if backend == 'gemini' else 'session_id': OLD}
            events = {'init': [init], 'prior': [prior], 'conflict': [init, prior],
                      'explicit-conflict': [{'type': 'rstation.native_identity_conflict'}]}.get(case, [])
            suffix = json.dumps(init) if case == 'partial' else '{bad}\n' if case == 'invalid' else ''
            journal = folder / fresh['launch'] / 'transcript.jsonl'
            if case == 'missing':
                journal.unlink(missing_ok=True)
            else:
                write_journal(journal, events, suffix)
            control.recover_fresh_session(folder, state)
            record_state(f'recovery/{backend}/{case}', [fresh['phase'], state['token']], state)

    manager = SimpleNamespace(run=folder.parent.parent, states={folder.parent.name: {}})
    for case in ('unprotected', 'worker_control', 'pause', 'stop'):
        (folder / 'PAUSE').unlink(missing_ok=True)
        (manager.run / 'STOP').unlink(missing_ok=True)
        manager.states[folder.parent.name] = {'worker_control': {'revision': 1}} if case == 'worker_control' else {}
        if case == 'pause':
            (folder / 'PAUSE').touch()
        if case == 'stop':
            (manager.run / 'STOP').touch()
        results[f'recovery-protection/{case}'] = ResearchManager._session_recovery_protected(
            manager, folder.parent.name, SimpleNamespace(process=None))
    (manager.run / 'STOP').unlink(missing_ok=True)

    journal = folder / 'launch_000001/transcript.jsonl'
    for kind, events in {
        'gemini': [{'step_update': {'step_type': 'tool', 'step_index': 1, 'state': 'ACTIVE'}},
                   {'step_update': {'step_type': 'tool', 'step_index': 1, 'state': 'DONE'}}],
        'claude': [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'one'}]}},
                   {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'one'}]}}],
        'codex': [{'type': 'item.started', 'item': {'type': 'command_execution', 'id': 'one'}},
                  {'type': 'item.completed', 'item': {'id': 'one'}}],
    }.items():
        worker = dict(name=folder.parent.name, kind=kind)
        for case, entries, suffix in (
            ('empty', [], ''), ('running', events[:1], ''), ('complete', events, ''),
            ('malformed', events, 'bad\n'), ('partial', events[:1], json.dumps(events[1])[:-1]),
            ('missing', [], ''),
        ):
            if case == 'missing':
                journal.unlink()
            else:
                write_journal(journal, entries, suffix)
            results[f'journal/{kind}/{case}'] = [
                controller_guard.pending_tools(manager.run, worker, dict(launches=1, token=OLD)),
                list(CliJobManager._read_transcript_events(str(journal))),
            ]
    for terminal in (False, True):
        result = dict(event='result', result=dict(conversation_id=NEW, status='SUCCESS'))
        for case, suffix in (('complete', ''), ('corrupt-tail', '{bad'), ('empty-tail', '\n')):
            write_journal(journal, [result], suffix)
            native = gemini_failover.native_result(SimpleNamespace(transcript_path=journal), terminal=terminal)
            # A stricter terminal reader signals "no terminal result" on corruption.
            if native is not None:
                results[f'native-journal/{terminal}/{case}'] = native
    return results, classes


def fence_check(issuer, bundle, folder):
    run = folder.parent.parent
    lockfiles = [folder / f'gpu-slot-{i}.lock' for i in range(2)]
    (run / 'run.json').write_text(json.dumps(dict(
        workers=[dict(name=folder.parent.name, gpus=[0])], gpu_per_agent=2)))
    python = bundle / '.venv/bin/python'
    if not python.is_file():
        python = Path(sys.executable)
    started = time.monotonic()
    try:
        with issuer.gpu_fence(bundle, python, run, {}, started + 3):
            for path in lockfiles:
                with path.open('a+') as slot:
                    try:
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    return 'slot was not fenced'
        return 'slots fenced'
    except (OSError, ValueError) as exc:
        return f'{exc} ({time.monotonic() - started:.2f}s)'


def isolated(tree, operation, *arguments):
    code = ('from pathlib import Path; import runpy, sys; '
            'tree = Path(sys.argv.pop(1)); sys.path[:0] = [str(tree / "src"), str(tree)]; '
            'runpy.run_path(sys.argv.pop(1), run_name="__main__")')
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(tree),
                             str(Path(__file__).resolve()), operation, *map(str, arguments)],
                            cwd=tree, env={'PATH': os.defpath}, capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError(f'{operation} subprocess for {tree.name} exited with status {result.returncode}')
    return json.loads(result.stdout)


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('_state', '_fence'):
        if sys.argv[1] == '_state':
            result = state_checks(Path(sys.argv[2]))
        else:
            issuer = importlib.import_module('controller_upgrade')
            result = fence_check(issuer, Path(sys.argv[2]), Path(sys.argv[3]))
        print(json.dumps(result, sort_keys=True))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('target', type=Path)
    args = parser.parse_args()
    source, target = args.source.resolve(), args.target.resolve()
    try:
        with tempfile.TemporaryDirectory(prefix='state-compat-') as temporary:
            folder = Path(temporary) / 'fixture-run/fixture-worker/.runtime'
            folder.mkdir(parents=True)
            before, source_classes = isolated(source, '_state', folder)
            after, target_classes = isolated(target, '_state', folder)
            fences = {label: isolated(target, '_fence', bundle, folder)
                      for label, bundle in [('target', target), ('rollback', source)]}
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f'FAIL: compatibility probe unavailable ({type(exc).__name__}).', file=sys.stderr)
        return 1
    mismatches = {name for name, expected in before.items() if name not in after or after[name] != expected}
    regressions = {name for name, expected in source_classes.items()
                   if expected == 'automatic' and target_classes.get(name) == 'held'}
    for label, outcome in fences.items():
        print(f'GPU fence {label}: {outcome}')
    for name in sorted(mismatches):
        print(f'FAIL: {name} rejected or changed')
    for name in sorted(regressions):
        print(f'FAIL: {name} recovery class changed from automatic to held')
    failed_checks = mismatches | regressions
    failed = bool(failed_checks or any(value != 'slots fenced' for value in fences.values()))
    print(f'{"FAIL" if failed else "PASS"}: {len(before) - len(failed_checks)}/{len(before)} source checks matched.')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
