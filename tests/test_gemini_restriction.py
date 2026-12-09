import copy
import importlib.util
import json
import sys
from types import SimpleNamespace

import pytest

from antigravity import RESTRICTION_HOLD, completed_turn
from common import save, read
import live_cli
from messages import Messages
from recovery import ResearchManager
from station.workers.job_manager import CliJobManager


INSTALLED = importlib.util.find_spec("gemini_failover") is not None
NOTICE = (
    "\n\u26a0 This service has been disabled in this account for violation of Terms of Service. "
    "Please submit an appeal to continue using this product.\n\n"
    "Submit Appeal: https://antigravity.google.com/appeal\n\n"
)
OLD_NOTICE = "Request is blocked due to the account restrictions for Prohibited Use Policy (PUP) violations."
SID = "fixture-session"


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("RSTATION_AGENT_DATA", str(tmp_path))
    monkeypatch.delenv("RSTATION_FRESH_START", raising=False)


def step(kind, index, state="DONE", **fields):
    return {"step_update": dict(step_type=kind, step_index=index, state=state,
                                conversation_id=SID, **fields)}


def result(body, **fields):
    return {"event": "result", "result": dict({"status": "SUCCESS", "response": body,
                                                "conversation_id": SID}, **fields)}


def events_for(shape, body):
    if shape == "result":
        return [result(body)]
    if shape == "done":
        return [step("agent_response", 10, text_delta=body)]
    if shape == "single":
        return [step("agent_response", 10, text_delta=body), result(body)]
    pieces = [body[:2], body[2:9], body[9:47], body[47:99], body[99:]]
    events = [step("agent_response", 10, "ACTIVE", text_delta=part) for part in pieces[:-1]]
    if shape == "active-result":
        return events + [step("agent_response", 10, "ACTIVE", text_delta=pieces[-1]), result(body)]
    return events + [step("agent_response", 10, text_delta=pieces[-1]), result(body)]


@pytest.fixture
def replay(tmp_path, monkeypatch):
    run = tmp_path / "run"
    work = run / "worker"
    runtime = work / ".runtime"
    runtime.mkdir(parents=True)
    transcript = runtime / "transcript.jsonl"
    transcript.touch()
    manager = ResearchManager.__new__(ResearchManager)
    CliJobManager.__init__(manager)
    manager.run = run
    manager.config = {"workers": [{"name": "worker", "kind": "gemini", "model": "fixture"}],
                      "idle_seconds": 1}
    manager.probe = False
    manager.pending_tools = {}
    manager.log_offsets = {}
    manager.provider_relays = {}
    manager.states = {"worker": dict(
        token=SID, pid=12345, status="running", spawn=1, resumes=3, launches=2,
        route_count=2, route_index=0, route_offset=0, next=0,
        last_response=10, last_response_excerpt="earlier real progress", last_success=9,
        api_retries=4, retry_streak=3, session_failure_streak=2,
        launch_route_id="primary", launch_route_pool="fixture",
        route_current="primary", route_order=["primary", "backup"],
        gemini_outage={"session": SID, "launch": 1, "started_at": 1},
        started=1),
        "sibling": dict(token="other", pid=23456, status="running", last_response=11)}
    if INSTALLED:
        import gemini_failover
        from provider_relay import ProviderRelay
        from providers import Provider
        routes = [Provider("primary", "dummy", "http://127.0.0.1:1")]
        gemini_failover.begin(manager.states["worker"], routes, 0, "fixture")
        manager.states["worker"]["gemini_rotation"].update(failures=3, tried=["primary"])
        relay = ProviderRelay(run, "worker", "gemini", manager.config, "fixture", pool=routes)
        relay.record_route("primary")
        manager.provider_relays["worker"] = relay
        (run.parent / ".route-success").mkdir()
        monkeypatch.setattr(manager, "_publish_recovery_alert", lambda name: None)
        monkeypatch.setattr(manager, "_recovery_routes", lambda *args: "fixture")
    monkeypatch.setattr(manager, "log", lambda *args: None)
    monkeypatch.setattr(manager, "worker", lambda name: {"kind": "gemini", "model": "fixture"})
    monkeypatch.setattr(manager, "_terminate_cli_job_process",
                        lambda *a, **k: pytest.fail("Unexpected termination"))
    monkeypatch.setattr(manager, "provider_pool", lambda *a: pytest.fail("Unexpected provider selection"))
    monkeypatch.setattr("os.killpg", lambda *a: pytest.fail("Unexpected process signal"))
    monkeypatch.setattr("controller_guard.reclaim_idle_clis",
                        lambda *a: pytest.fail("Unexpected watchdog reclaim"))
    save(run / "run.json", manager.config)
    save(runtime / "state.json", manager.states["worker"])
    session = SimpleNamespace(backend="gemini", transcript_path=str(transcript),
                              stderr_path=str(runtime / "stderr.txt"), session_id="launch_000002",
                              process=SimpleNamespace(poll=lambda: None, pid=12345, returncode=None),
                              transcript_idle_timeout_triggered=False,
                              transcript_idle_timeout_reason=None,
                              last_transcript_size=0, last_transcript_growth_timestamp=1,
                              transcript_handle=None, stderr_handle=None)
    manager.active_sessions["worker"] = session
    cli = live_cli.LiveCLI(SimpleNamespace(workspace=str(work), kind="gemini", model="fixture",
                                           prompt="fixture", conversation=SID))
    message = Messages(work).add("Synthetic owner instruction")
    number = message["id"] if isinstance(message, dict) else message
    cli.send("Synthetic owner instruction", number)
    cli.output.clear()
    emitted = []

    def emit(event):
        emitted.append(copy.deepcopy(event))
        with transcript.open("a") as stream:
            stream.write(json.dumps(event) + "\n")

    monkeypatch.setattr(live_cli, "emit", emit)

    def feed(event):
        cli.stream_event(event)
        manager._before_cli_job_poll()

    feed(step("user_input", 1))
    return SimpleNamespace(manager=manager, state=manager.states["worker"], cli=cli, feed=feed,
                           session=session, transcript=transcript, emit=emit, emitted=emitted,
                           work=work, runtime=runtime)


@pytest.mark.parametrize("shape", ["single", "chunks", "done", "result", "active-result"])
@pytest.mark.parametrize("body", [NOTICE, NOTICE.replace("\u26a0", "\u26a0\ufe0f"), OLD_NOTICE])
def test_restriction_hold_end_to_end(replay, shape, body):
    r = replay
    before = copy.deepcopy(r.state)
    sibling = copy.deepcopy(r.manager.states["sibling"])
    queue = Messages(r.work).list()
    assert queue[0]["status"] == "received"
    receipt = copy.deepcopy(queue)
    # A registered independent job and an outstanding native tool remain intact.
    registration = r.runtime / "gpu-jobs" / "fixture.json"
    save(registration, {"pid": 99, "token": "fixture"})
    r.feed(step("tool", 5, "ACTIVE"))
    for event in events_for(shape, body):
        r.feed(event)
        assert r.state["last_response"] == before["last_response"]
        assert r.state["api_retries"] == before["api_retries"]
    assert r.cli.restriction_held
    assert r.state["blocked_reason"] == RESTRICTION_HOLD
    assert r.state["status"] == "blocked"
    assert r.state["pid"] == before["pid"]
    assert not any(e.get("type") == "rstation.turn_succeeded" for e in r.emitted)
    assert Messages(r.work).list() == receipt
    assert r.manager.pending_tools["worker"] == {5}
    held = copy.deepcopy(r.state)
    # Duplicate native result and legacy wrapper success marker cannot clear hold.
    r.feed(result(body))
    r.emit({"type": "rstation.turn_succeeded"})
    r.manager._before_cli_job_poll()
    for key in ("last_response", "last_success", "last_response_excerpt", "retry_streak",
                "session_failure_streak", "route_count", "route_order", "route_current",
                "gemini_outage", "gemini_rotation", "api_retries"):
        assert r.state.get(key) == before.get(key)
    assert r.state["blocked_reason"] == held["blocked_reason"]
    if INSTALLED:
        assert not list((r.manager.run.parent / ".route-success").iterdir())
    r.manager._check_cli_job_transcript_idle_timeouts()
    r.manager._after_cli_job_watchdogs()
    assert r.manager.states["sibling"] == sibling
    assert read(registration) == {"pid": 99, "token": "fixture"}
    assert read(r.runtime / "state.json")["blocked_reason"] == RESTRICTION_HOLD
    # Natural exit, including zero, must never schedule a fallback.
    r.session.process.poll = lambda: 0
    r.session.process.returncode = 0
    r.manager.probe = True  # Suppress independent periodic alert publication.
    r.manager.poll_cli_jobs()
    assert r.state["pid"] is None
    assert r.state["token"] == SID
    assert r.state["launches"] == before["launches"]
    assert r.state["blocked_reason"] == RESTRICTION_HOLD
    assert not r.manager._load_cli_job_state("worker").resume_launch_eligible
    assert not r.manager.launch_cli_job("worker")
    if INSTALLED:
        r.manager._retry_legacy_hold("worker", finished=True)
        assert r.state["blocked_reason"] == RESTRICTION_HOLD


@pytest.mark.parametrize("body", ["Done.", "The text quotes: " + NOTICE,
                                 NOTICE + " This message was quoted in our data.",
                                 "This", "x" * 4200 + NOTICE])
def test_useful_response_and_quoted_notice(replay, body):
    r = replay
    r.feed(step("agent_response", 10, text_delta=body))
    r.feed(result(body))
    assert not r.cli.restriction_held
    assert r.state.get("blocked_reason") is None
    assert r.state["last_response"] > 10
    assert r.state["api_retries"] == 0
    assert Messages(r.work).list()[0]["status"] == "delivered"
    if INSTALLED:
        assert any(e.get("type") == "rstation.turn_succeeded" for e in r.emitted)
        assert r.state["last_success"] > 9
        assert "gemini_outage" not in r.state
        assert read(r.manager.run.parent / ".route-success" / "run.json") == {
            "fixture": r.state["last_success"]}


def test_tool_only_and_quoted_tool_output(replay):
    r = replay
    r.feed(step("agent_response", 2, usage={"output_tokens": 20}))
    r.feed(step("tool", 3, tool_name="view_file", tool_info={"output": NOTICE}))
    r.feed(result(""))
    assert not r.cli.restriction_held
    assert r.state["last_tool_completed"] > 10
    assert r.state["last_response"] > 10
    assert r.state["api_retries"] == 0
    assert completed_turn(r.emitted)


def test_prior_real_progress_survives_restriction(replay):
    r = replay
    r.feed(step("agent_response", 2, text_delta="Real result."))
    r.feed(result("Real result."))
    r.feed(step("user_input", 3))
    r.state["api_retries"] = 5
    before = copy.deepcopy(r.state)
    for event in events_for("chunks", NOTICE):
        r.feed(event)
    assert r.state["last_response"] == before["last_response"]
    assert r.state["last_success"] == before["last_success"]
    assert r.state["last_response_excerpt"] == "Real result."
    assert r.state["api_retries"] == 5
    assert r.cli.restriction_held


def test_transient_outage_classification(replay):
    r = replay
    detail = ("agent executor error: generating and executing: Error 503, Message: Service unavailable, Status: UNAVAILABLE"
              if INSTALLED else "HTTP 503 Service unavailable")
    failure = result("", status="ERROR", finished_reason="error", error=detail)
    with pytest.raises(RuntimeError, match="Gemini turn failed"):
        r.feed(failure)
    r.manager._before_cli_job_poll()
    assert r.manager._classify_cli_job_failure("worker", r.session).category == "provider_unavailable"
    assert not r.cli.restriction_held
    assert not r.state.get("blocked_reason")


def test_completed_turn_ignores_prior_notice_and_tool_output():
    assert not completed_turn(events_for("chunks", NOTICE))
    assert not completed_turn([step("agent_response", 10, text_delta=NOTICE),
                               step("agent_response", 11, text_delta="Useful"), result("Useful")])
    assert completed_turn(events_for("single", NOTICE) + [
        step("user_input", 11), step("tool", 12, tool_info={"output": NOTICE}),
        step("agent_response", 13, text_delta="Useful"), result("Useful")])


def test_native_recovery_records_failover_evidence_without_wrapper_success(replay):
    r = replay
    r.feed(step("tool", 2, tool_name="read_file", tool_info={"output": "fixture"}))
    assert r.state["gemini_rotation"]["successful_tool"]
    r.feed(step("agent_response", 3, text_delta="Recovered research progress."))
    assert "gemini_outage" not in r.state
    rotation = r.state["gemini_rotation"]
    assert rotation["failures"] == 0
    assert rotation["observations"]["primary"]["status"] == "working"
    assert not any(e.get("type") == "rstation.turn_succeeded" for e in r.emitted)


def test_live_loop_does_not_send_or_signal_after_notice(tmp_path, monkeypatch):
    # Native child is a disposable local Python process. It reads the startup
    # frame, emits a synthetic native receipt and restriction, then waits.
    # Any subsequent stdin data is visible in its output and fails the test.
    work = tmp_path / "worker"
    work.mkdir()
    binary = tmp_path / "fake_native.py"
    binary.write_text(
        "import json, sys, select, time\n"
        "sys.stdin.readline()\n"
        f"print({json.dumps(step('user_input', 1))!r}, flush=True)\n"
        f"print({json.dumps(step('agent_response', 2, text_delta=NOTICE))!r}, flush=True)\n"
        f"print({json.dumps(result(NOTICE))!r}, flush=True)\n"
        "ready, _, _ = select.select([sys.stdin], [], [], 0.8)\n"
        "if ready: print(json.dumps({'unexpected_input': sys.stdin.readline()}), flush=True)\n"
        "sys.exit(0)\n"
    )
    cli = live_cli.LiveCLI(SimpleNamespace(workspace=str(work), kind="gemini", model="fixture",
                                           prompt="fixture", conversation=SID,
                                           command=[sys.executable, str(binary)]))
    monkeypatch.setattr(live_cli, "native_command", lambda kind, command: command)
    monkeypatch.setattr(live_cli, "refresh_context_budget", lambda *args: None)
    monkeypatch.setattr(cli, "continue_ready", lambda: True)
    emitted = []

    def emit(event):
        emitted.append(event)
        if event.get("event") == "result":
            Messages(work).add("Queued instruction after native failure")

    monkeypatch.setattr(live_cli, "emit", emit)
    cli.run_native({"PATH": "/usr/bin:/bin"})
    assert cli.restriction_held
    assert cli.child.returncode == 0
    assert not any("unexpected_input" in event for event in emitted)
    assert Messages(work).list()[0]["status"] == "queued"
