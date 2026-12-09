"""Antigravity's native stream and resume protocol, using the shared lifecycle."""
from dataclasses import replace
import json
import re
from pathlib import Path

from common import read, save
from station.workers.cli import BaseCliWorkerBackend, PreparedCliWorkerLaunch

NEON_XHIGH = "gemini-4-neon-xhigh"
STREAM_CANCELLED = "stream input cancelled: context canceled"
GATEWAY_TIMEOUT = re.compile(
    r'\b(?:(?:http(?:/\d(?:\.\d)?)?|(?:api )?error|status(?:_code)?)[\s":=]+(?:504|524)'
    r'|gateway[ -]+time(?:out|[ -]+out)|gateway[ -]+timed[ -]+out)\b', re.I)
UNSUPPORTED_FUNCTION_RESPONSE_PARTS = (
    'agent executor error: generating and executing: Error 400, '
    'Message: UNSUPPORTED_PARAMETER: contents.parts.functionResponse.parts, '
    'Status: INVALID_ARGUMENT, Details: [map[@type:type.googleapis.com/google.rpc.ErrorInfo '
    'domain:gemini-app2api metadata:map[parameter:contents.parts.functionResponse.parts] '
    'reason:UNSUPPORTED_PARAMETER]]'
)


def cancelled_after_success(previous, current, sid):
    if not sid or any(event.get("event") != "result" for event in (previous, current)):
        return False
    success, error = previous.get("result"), current.get("result")
    if not isinstance(success, dict) or not isinstance(error, dict):
        return False
    response = success.get("response")
    return (all(event.get("conversation_id", sid) == sid and result.get("conversation_id") == sid
                and not result.get("is_error") and result.get("stop_reason") != "refusal"
                for event, result in ((previous, success), (current, error)))
            and success.get("status") == "SUCCESS" and not success.get("error")
            and error.get("status") == "ERROR" and error.get("finished_reason") == "interrupted"
            and error.get("error") == STREAM_CANCELLED
            and isinstance(response, str) and bool(response.strip())
            and error.get("response") == response and not provider_account_error(response))


def model_selector(model_name):
    model = model_name or NEON_XHIGH
    if model == NEON_XHIGH or model.startswith("gemini-api://"):
        return model
    return "gemini-api://" + model


def validate_context_budget(budget):
    if budget <= 65536:
        raise ValueError("Context must exceed Gemini's 65,536-token output reserve.")
    return budget


RESTRICTION_HOLD = "gemini_restriction_content"
RESTRICTION_DETAIL = "Gemini returned restriction-only content; origin unknown."
RESTRICTION_NOTICE = (
    "This service has been disabled in this account for violation of Terms of Service. "
    "Please submit an appeal to continue using this product. "
    "Submit Appeal: https://antigravity.google.com/appeal"
)
_ACCOUNT_PREFIX = "request is blocked due to the account restrictions for prohibited use policy"


def _normalized_response(text):
    return " ".join(text.strip().removeprefix("\u26a0").removeprefix("\ufe0f").split())


def possible_restriction_response(text):
    """A partial restriction notice cannot establish useful response progress."""
    normalized = _normalized_response(text)
    lower = normalized.lower()
    return (RESTRICTION_NOTICE.startswith(normalized)
            or _ACCOUNT_PREFIX.startswith(lower)
            or lower.startswith(_ACCOUNT_PREFIX))


def provider_account_error(text):
    """Some gateways put an account-level error in a successful text response."""
    return isinstance(text, str) and (
        _normalized_response(text) == RESTRICTION_NOTICE
        or text.strip().lower().startswith(_ACCOUNT_PREFIX))


def restriction_in_current_turn(events):
    """Inspect completed native response steps and the current result only."""
    response = ""
    index = None
    restricted = False
    for event in events:
        step = event.get("step_update", {})
        kind = step.get("step_type")
        if kind == "user_input":
            response, index, restricted = "", None, False
        elif kind == "agent_response":
            if step.get("step_index") != index:
                response, index = "", step.get("step_index")
            response += step.get("text_delta", "")
            if step.get("state") == "DONE" and provider_account_error(response):
                restricted = True
        if event.get("event") == "result" and provider_account_error(event.get("result", {}).get("response")):
            restricted = True
        elif event.get("event") == "result" and provider_account_error(response):
            restricted = True
    return restricted


def bare_retry_error(step):
    """Only native metadata may be discarded after a proven successful retry."""
    fields = {"conversation_id", "step_index", "state", "step_type", "duration_seconds"}
    index = step.get("step_index")
    return (set(step) <= fields and type(index) is int and index >= 0
            and step.get("step_type") == "error_message" and step.get("state") == "DONE")


def completed_turn(events, *, require_whitespace_recovery=False):
    """Use current-turn evidence when agy repeats an earlier terminal error."""
    completed_replies = []
    raw_replies = []
    raw_replies_valid = True
    completed_replies_valid = True
    response = ""
    response_step = None
    finished = False
    native_finished = False
    finish_incomplete = False
    restricted = False
    failed = False
    recoverable_errors = True
    last_error_step = -1
    result_is_latest = False
    saw_user = False
    result = {}
    for event in events:
        step = event.get("step_update", {})
        kind = step.get("step_type")
        if kind:result_is_latest = False
        if kind == "user_input":
            completed_replies.clear()
            raw_replies.clear()
            raw_replies_valid = True
            completed_replies_valid = True
            response, response_step, finished, failed = "", None, False, False
            native_finished = False
            finish_incomplete = False
            restricted = False
            result = {}
            saw_user = True
            recoverable_errors, last_error_step = True, -1
        elif kind == "error_message":
            failed = True
            index = step.get("step_index")
            recoverable_errors &= bare_retry_error(step)
            if type(index) is int:last_error_step = max(last_error_step, index)
        elif kind == "agent_response":
            if step.get("step_index") != response_step:
                response, finished = "", False
                response_step = step.get("step_index")
            response += step.get("text_delta", "")
            finished = step.get("state") == "DONE"
            if finished:
                restricted |= provider_account_error(response)
                if type(response_step) is not int or any(index == response_step for index, _ in raw_replies):
                    raw_replies_valid = False
                raw_replies.append((response_step, response))
            if finished and response.strip():
                # A terminal result can join multiple completed response steps.
                # Repeated/unknown step identities cannot establish that match.
                if response_step is None or any(index == response_step for index, _ in completed_replies):
                    completed_replies_valid = False
                completed_replies.append((response_step, response.strip()))
        elif kind == "tool":
            finished = native_finished = False
        elif kind == "finish":
            native_finished = step.get("state") == "DONE"
            finish_incomplete = not native_finished
        if event.get("event") == "result":
            result = event.get("result", {})
            result_is_latest = True
    if (finish_incomplete or restricted or provider_account_error(response)
            or provider_account_error(result.get("response"))):
        return False
    if result.get("status") == "ERROR" and (result.get("error") == STREAM_CANCELLED
                                               or GATEWAY_TIMEOUT.search(str(result.get("error")))):
        return False
    # In agy 1.3.5, a successful resumed turn exits zero but its JSON result
    # can retain ERROR from history. Partial responses and fresh errors fail.
    terminal_response = result.get("response", "").strip()
    response_matches = terminal_response == response.strip() or (
        completed_replies_valid and len(completed_replies) > 1
        and terminal_response == "\n".join(text for _, text in completed_replies))
    if failed:
        # A bare native retry marker can precede a recovered response in the
        # same turn. Require explicit terminal SUCCESS and an exactly matched,
        # later completed reply; ERROR fallback never forgives such a marker.
        if not (result.get("status") == "SUCCESS" and not result.get("error")
                and result_is_latest and saw_user and recoverable_errors
                and completed_replies_valid and raw_replies_valid and finished
                and type(response_step) is int and response_step > last_error_step):
            return False
        raw_match = terminal_response == "".join(text for _, text in raw_replies).strip()
        if response.strip():
            return not require_whitespace_recovery and (response_matches or raw_match)
        # A whitespace-only final step needs an exact match to the complete stream.
        if not raw_match or not completed_replies:
            return False
        reply_step, reply_text = completed_replies[-1]
        return last_error_step < reply_step < response_step and not provider_account_error(reply_text)
    if require_whitespace_recovery:
        return False
    if result.get("status") == "SUCCESS":
        return True
    return bool(result.get("status") == "ERROR" and saw_user and terminal_response
                and (native_finished or (finished and response.strip()
                     and response_matches)))


def prepare_profile(work, disable_web=False, model_name=NEON_XHIGH, context_tokens=500000, *,
                    council=False, coder=False, adviser=False, native=False):
    work = Path(work)
    if native:
        # agy discovers workspace agents independently of its login/config home.
        agents = work / '.agents/agents'
    else:
        home = work / ".home/.gemini"
        agents = home / 'config/agents'
        model = model_selector(model_name)
        validate_context_budget(context_tokens)
        save(home / "antigravity-cli/settings.json", {
            "modelProvider": "gemini",
            "customModelsConfig": {"customModels": {model: {
                "modelName": model, "maxTokens": context_tokens,
            }}},
        })
    tools = ["run_command", "view_file",
             "write_to_file", "replace_file_content", "multi_replace_file_content",
             "list_dir", "find_by_name", "grep_search", "wait", "finish"]
    if not disable_web:
        tools += ["read_url_content", "search_web"]
    role = "rstation-council" if adviser else "rstation-researcher"
    if adviser:
        tools = ["view_file", "list_dir", "find_by_name", "grep_search", "finish"]
    if adviser:
        instructions="Provide research consultation. Read relevant local files using the read-only tools and listed workspaces. Do not execute code, edit files, run experiments or delegate.\n"
    else:
        instructions="Follow your research assignment. Read AGENTS.md for the available skills.\n"
        if coder:instructions+="Use ./coder for implementation and tests; focus on scientific ideas and interpretation.\n"
        if council:instructions+="Use ./council for outside scientific advice.\n"
        instructions+="Do not launch native subagents.\n"
    path = agents / (role + ".md")
    if native and (path.is_symlink() or not agents.resolve().is_relative_to(work.resolve())):
        raise ValueError('Antigravity workspace roles must stay inside the workspace.')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nname: " + role + "\n"
                    "description: Independent rStation researcher\n"
                    "mainAgent: true\nsubagent: false\n"
                    "tools: " + json.dumps(tools) + "\n---\n"
                    + instructions)


def refresh_context_budget(work, model_name):
    """Apply an explicit run budget even when the parent controller has old code."""
    config = read(Path(work).parent / "run.json", {})
    if "gemini_context_tokens" not in config:
        return
    budget = int(config["gemini_context_tokens"])
    validate_context_budget(budget)
    path = Path(work) / ".home/.gemini/antigravity-cli/settings.json"
    settings = read(path)
    model = model_selector(model_name)
    models = settings.setdefault("customModelsConfig", {}).setdefault("customModels", {})
    models.setdefault(model, {"modelName": model})["maxTokens"] = budget
    save(path, settings)


class AntigravityResume(BaseCliWorkerBackend):
    backend_name = "gemini"
    supports_resume = True

    def prepare_launch(self, *, executable, run_dir, model_name, prompt, **kwargs):
        # API-key mode's built-in catalog can lag new Gemini releases. The native
        # custom-model selector passes the actual model ID to the configured API.
        model = model_selector(model_name)
        return PreparedCliWorkerLaunch(
            backend="gemini",
            command=[executable, "--model", model, "--agent", "rstation-researcher",
                     "--output-format", "stream-json", "--print-timeout", "0",
                     "--dangerously-skip-permissions", "-p", prompt],
            stdin_text=None, transcript_path=str(Path(run_dir) / "transcript.jsonl"),
            stderr_path=str(Path(run_dir) / "stderr.txt"), last_message_path=None,
            transcript_format="jsonl", env_overrides={})

    def prepare_resume_launch(self, *, resume_token, **kwargs):
        launch = self.prepare_launch(**kwargs)
        return replace(launch, command=launch.command + ["--conversation", resume_token])

    def extract_resume_token(self, path):
        try:
            with open(path) as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    token = (event.get("conversation_id") or
                             event.get("step_update", {}).get("conversation_id") or
                             event.get("result", {}).get("conversation_id"))
                    if token:
                        return token
        except FileNotFoundError:
            pass
        return None
