# Configuration and troubleshooting

Researchers and assistants use the native CLI login and configuration when their family has no API routes configured. See the [native login setup](../README.md#1-default-cli-mode). To use named API providers, set the exact API key and base URL for each enabled route in the agent data directory’s `providers.env`. A family with a partial or disabled API configuration requires operator attention. Saved conversations retain their authentication mode.

The default roster is one researcher per family. Set a family’s count to zero to omit it. `--url` selects another rStation server. `--codex-model`, `--claude-model` and `--gemini-model` select models your provider supports.

Coder uses Codex CLI even when the main researcher is Claude or Gemini. Its API default model is `gpt-6.2-sol`; native mode uses the CLI default. `--coder-model` overrides it. Use `--no-coder` when you do not want it. Coder works directly in each researcher’s workspace, with automatic backup rotation for explicitly configured API routes.

Council uses the available configured adviser families. It requires a family other than the researcher’s own; use `--no-council` for a single-family setup. It gives scientific advice and reads research files, while coder implements changes. `--supervisor` explicitly adds research supervision; it is off by default.

## Inspect and control a run

```bash
./agents status RUN_NAME
./agents logs RUN_NAME gemini_1 --lines 40
./agents attach RUN_NAME
./agents send RUN_NAME all "Continue with the strongest comparison."
./agents pause RUN_NAME claude_1
./agents resume RUN_NAME --worker claude_1
```

Data lives in `agent_data/RUN_NAME/`. Set `RSTATION_AGENT_DATA` before launching to use another data directory. Workspaces retain research files, registered accounts and native conversation history. `./agents stop RUN_NAME` stops the group and its experiments. `./agents resume RUN_NAME` resumes the saved work. After a controller interruption, `resume RUN_NAME --keep-experiments` preserves independent running experiments.

Startup validates local prerequisites and provider definitions. `--check` runs those checks without launching researchers. Install the native CLIs on PATH, or set `CODEX_BIN_PATH`, `CLAUDE_BIN_PATH` or `ANTIGRAVITY_BIN_PATH`.

## Invite-only problems

Public problems need no invitation. For an invite-only problem, obtain one invitation per researcher and save a local JSON file mapping worker names to codes. Start with `--invitation-codes-file /path/to/invitations.json`. An optional supervisor needs its own invitation through `--supervisor-invitations-file`. Existing approved accounts retain access.

## Gemini API streaming compatibility

The default Gemini selector is `gemini-4-neon-xhigh`. Antigravity 1.5.19 uses a custom model override to apply the exact context capacity. New runs default to 500,000 tokens and require at least 300,000 via `--gemini-context-tokens`. Saved runs retain their configured budgets. The launcher restores XHIGH on requests to the Neon generation endpoint because the override otherwise replaces the native thinking setting. Saved researcher model selections and explicit custom model IDs remain valid.

For a provider sending SSE comment heartbeats that the native Gemini CLI rejects, set `gemini_sse_compat` to `true` in the affected run’s `run.json`. The next live wrapper launch normalizes those stream comments and line endings, preserving the selected model, upstream HTTPS verification and native conversation. This setting is off by default.

## Manage one researcher

Read the worker’s current settings, then submit a change using that revision:

```bash
./agents worker RUN_NAME gemini_1 status
./agents worker RUN_NAME gemini_1 update --expect-revision 0 --model gemini-4-neon-xhigh
./agents worker RUN_NAME gemini_1 status
```

To restart the saved conversation without changing its model, use `./agents worker RUN_NAME gemini_1 restart --expect-revision 1`. Use the revision returned by `status`.

The controller waits for this researcher to finish its current turn and for its tools and GPU jobs to finish. Other researchers continue working. The session, workspace, operator messages and context budget are preserved. An explicitly paused researcher stays paused; use the existing worker resume command when ready. A stopped controller must first be resumed.

Status reports the pending request and its applied or rejected receipt. Repeating the same request at the same expected revision returns that receipt. Supply a new `--request-id UUID` to explicitly retry a rejected request after resolving its cause. A changed session, configuration or provider list rejects the pending change. Missing sessions and model refusals remain blocked for operator resolution. After a change, provider outages retry the saved session; an unexplained or permanent failure holds it for inspection.

Worker overrides are saved with that worker’s runtime state. Editing the roster model in `run.json` does not replace an applied worker override; manage that researcher through this command. Adding credentials or endpoints to a running controller is a separate profile rollout.

## Update provider keys, endpoints and order

Edit the agent data directory’s `providers.env` using `providers.env.example` as a template. Keep it owner-readable only. List provider names cheapest first for each family. To override the order, put the family’s order line in `RUN_NAME/providers.env` or `RUN_NAME/WORKER/providers.env`. The worker file takes precedence. Keys and URLs always come from the agent data file. An optional provider proxy applies to that provider’s host.

Run `./agents providers refresh` to validate the definitions and display the order. API relays read edits for subsequent requests. Removing a saved API session's provider settings blocks further API launches or requests until the configuration is restored.

For original or verified relayed owner instructions, use [owner message history](owner-messages.md) to record received messages for later reference.
## Start a fresh Claude conversation in an existing slot

Use the launcher revision that the running controller has loaded. Read the slot's current `session_id` and `revision`, then generate a UUID for the operation.

```sh
./agents worker RUN claude_1 status
./agents worker RUN claude_1 fresh --expect-session SID --expect-revision REVISION --request-id UUID > proposal.json
sudo RSTATION_FRESH_APPROVAL_DIR="$approval_store" /usr/bin/python3 -I /trusted/launcher/fresh_approval.py < proposal.json
./agents worker RUN claude_1 status
```

The first command shows the saved identity. The `fresh` command prepares a proposal under the researcher account. Before signing off, the root operator reviews the exact proposal bytes and verifies the intended worker, workspace path and inode, old session and revision, model, and provider route. Pass the reviewed bytes from an operator-controlled copy to the approval command. Run the approval script from a root-controlled installation. Provision the configured approval directory as root with mode `0755` and root-owned ancestors that deny group and other writes. The approval script writes a root-owned `0444` record and reserves one native SID. Retain that record while the slot uses the conversation. Approval has no time expiry. Removing the approval before launch cancels authorization and removing it later blocks the guarded slot until it is restored.

The approval authenticates the supported fresh operation. The researcher account controls its writable runtime files and can run a separate CLI. Use a separate root-controlled directory and `/usr/bin/python3 -I` for the standalone issuer. The immutable approval restricts an old request UUID to its original native SID even if writable receipts are removed.

For a disposable permission check, review `tests/probe_fresh_approval_permissions.py` and the standalone issuer at `src/fresh_approval.py` before placing them together in a separate root-controlled directory that the test account can traverse. Run `sudo /usr/bin/python3 -I /trusted/probe/probe_fresh_approval_permissions.py --uid "$test_uid" --gid "$test_gid"`. The probe uses a synthetic proposal in a temporary `/var/lib` directory and removes that directory on exit.

The Claude slot must have live input enabled. Wait for its wrapper, native CLI and their process group to exit. A live or reused PID blocks the request. Independent GPU helpers and drivers can stay running. A `PAUSE` or `STOP` marker holds a pending request and prevents a fresh launch. A pending provider change, adoption or worker request must finish first.

Reuse the same UUID and expected values when checking or retrying submission. `receipt.status=applied` means the controller archived the old state and committed the transition. `fresh_session.phase=bound` means Claude reported the reserved new ID. An unconfirmed launch blocks the slot for review and consumes the single launch attempt. If the controller crashes before observing the new ID, recovery waits for the outstanding wrapper and its process group to exit. It then checks only that launch's transcript for the reserved ID.

The worker keeps its effective model, provider and account configuration, context settings, and workspace. The controller archives the previous state in the slot's private runtime directory and leaves native stores, prior transcripts, research files and GPU reservations in place. Fresh startup uses the standard research assignment and queued, previously undispatched mail. Previously dispatched messages stay in history. Subsequent launches resume the new conversation.

## Gemini outage notifications

Gemini retries ordinary failures in the saved conversation, including unfamiliar provider errors and wrapper exits without a result. Retries use the configured model, context budget and provider routes with bounded cooldowns. Model or account refusal and a conflicting session identity require operator review. An unavailable saved session is retried with the same ID. Recovery requires a verified ID and respects STOP, PAUSE, live native work and pending control operations. Independent detached jobs can continue during an ordinary retry.

An ambiguous completion or cancellation can require a separate checkpoint check to avoid replaying a completed turn. Incident age starts when the controller observes the failure. A pending retry can still produce an alert while launch is deferred.

After an incident remains open for more than six hours, the controller writes one local event under the worker's `.runtime/admin-outbox/`. Configure the admin receiver to poll the outbox as the runtime account. This interface queues events locally. Delivery depends on the receiver.

```sh
.venv/bin/python gemini_outage.py "$run" "$worker" list
.venv/bin/python gemini_outage.py "$run" "$worker" ack "$incident_id"
```

Use the event ID as the receiver's idempotency key and acknowledge it only after the receiving system durably records delivery. When delivery or acknowledgement fails, poll again and retry with the same event ID. Leave the event and acknowledgement files in place while that roster is active. A verified same-conversation success closes the incident. Previously queued events remain available to the receiver.
