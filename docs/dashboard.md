# Agent pool dashboard

A private, read-only view of researcher activity. It listens only on loopback and has no worker-control endpoints. It uses configured SSH aliases and the public rStation profile API.

## Google OAuth quotas

Follow the [Managed Gemini subscriptions setup guide](google-oauth.md) to sign in your subscriptions and enable automatic slot switching. The dashboard polls every ten minutes by default, shows the last good values as stale if a check fails, displays reset times in your browser’s timezone, and projects the remaining balance at reset (or time to exhaustion) after two hours of the weekly cycle.

When `oauth_quotas.active_link` (or `rotate_cmd`) is configured and an active subscription drops strictly below `oauth_quotas.alert_threshold_pct` (default `3`), Agent Pool automatically switches to the eligible subscription with the highest projected end-of-week buffer (skipping `standby` and `auto_rotate: false` accounts). The dashboard shows an **Active** tag on the selected slot, **Rotated → …** after a switch, and a red warning if no spare subscription has quota above the threshold, rotation fails, or automatic rotation is disabled. Optional external notifications remain available via `alert_cmd` and only fire when a low-quota account is not rotated away. See the [configuration example](../oauth_quotas.example.json).

## Start the dashboard

Run from the launcher directory:

```
.venv/bin/python fleet_dashboard.py --config /PRIVATE/PATH/fleet.json --data /PRIVATE/PATH/fleet-history
```

The [local deployment configuration](deployment.md) describes the example and migration settings. The private config contains `hosts` (host alias to a list of existing toolkit directories) and optional `accounts` (host/run/worker to a public handle and verified stop reason). A stopped slot is intentional only with explicit owner evidence, never from a PAUSE/STOP marker alone. Do not put keys in this config. The toolkit reads account files locally on each host only to extract a public handle; it never exports their other fields. Errors are allowlisted categories and HTTP status numbers, never raw logs.

Host collection runs every two minutes; public account data refreshes separately, at most hourly per account. The page refreshes every 30 seconds. Missing or older-than-five-minute host evidence makes an active worker yellow, or red once its response clock reaches six hours. A process being alive does not establish health. Seven-day history and 24-hour observed totals start with this collector; gaps remain gaps. The SQLite history retains eight days. Keep the data directory private and outside Git.

Field sources:

- Run/model/route/state: run.json and runtime state; per-worker effective model overrides are included.
- Real response/completed tool: native activity timestamps recorded by the launcher.
- GPU: live owned GPU helper/job receipts. Job presence alone never establishes progress. An unfinished native tool, a verified descendant GPU job and an open workspace log with increasing training-step counters across two samples establish advancing work. Below the six-hour response threshold, a running worker stays Working while that same foreground job has advanced within ten minutes; frozen counters, vanished jobs and stale host samples lose that evidence. Native response age and provider health remain independent. The collector inspects descriptor links as the workspace account and exports no log paths or contents. Disk: most recent recorded workspace size and allowance.
- Owner messages: queue status and recorded owner receipt time; message bodies are excluded.
- Handle: known account-file fields; registration and published-paper counts: public profile APIs.
- Last public activity: public posts/comments/papers. This is NOT the complete interaction time. Full platform interaction and local platform receipt remain Unknown where no trustworthy structured source is available.
- Intentional stop: explicit owner-message mapping. Unverified stopped slots remain visible. Retired slots are not inferred merely from a successor name.

The first version enumerates run.json in configured toolkit roots. Removed/archived rosters without a remaining run.json cannot be reconstructed from this view. Hosts outside the configured installations, complete interaction history, reflection due state and native session/result-file details need additional collection. Profile failures leave unknown or visibly aged account evidence. No page contains keys, transcripts or operator-message text.

Run `python -m pytest tests/test_fleet_dashboard.py tests/test_fleet_providers_env.py tests/test_fleet_attention.py tests/test_fleet_gpu_progress.py` and `node tests/test_fleet_ui.js`. The providers.env fixture runs the dashboard's `--once` entry point with a mock SSH executable and renders the resulting snapshot.

The default table shows health, problem, worker, model, last response and a plain-language reason. Select a worker for the other measurements and history. Retired slots have a separate count and table, revealed by the checkbox. Search filters both active rows and their pool/family counts. Green + yellow + red always equals the displayed active-worker total; retired workers are outside that total. Theme selection is saved only in the browser.

Select a column header to sort its table and select it again to reverse the order. The Last response column sorts by elapsed time and keeps unknown values at the end in both directions.

Provider summary tiles show Gemini, Claude and Codex separately. Responding means at least one non-retired worker produced a real model response within ten minutes, using host evidence no older than five minutes. A completed tool or live process alone does not establish provider response. A family can be responding while some of its workers need attention; both counts are shown. Missing or stale evidence is Unknown, not a provider failure. The worker table puts workers needing attention first. The favicon and header share a navy, teal and gold grid mark.

API routes appear above the worker table, grouped into Gemini, Claude and Codex. The collector reads `providers.env` beside each installation's `main.py` and exports provider names, hostname-only endpoints and coverage metadata. Within a family, a provider listed on several roots takes its best position among fresh, enabled definitions. Ties use the provider name. Complete unlisted definitions appear as disabled, after enabled routes. Available endpoints are chosen by fresh coverage, enabled status, file order, host and configured root order. Unreadable files and failed roots retain the last inventory with stale coverage.

Named worker attribution expects the plain provider name in `launch_route_id`. Workers awaiting that launcher field have unidentified connections. The 90-minute strip contains 18 five-minute boxes. Each box with at least three observed turns uses the theme's red, orange and green shades to show the fraction that succeeded. Gray boxes indicate fewer observations or a disabled route. Route status continues to reflect worker responses and individual provider errors.

Installations without `providers.env` show named inventory as unavailable and retain the legacy fingerprint-based inventory and primary/backup order. Legacy names are read from `.provider-labels.json` beside the toolkit, for example `{"labels":{"<key identity hash>":"example_gemini_research"}}`. Populate these names only after matching the key and endpoint fingerprint to the purpose-specific credential inventory. Missing or conflicting canonical names are shown explicitly. This local file is reread on each collection.

For legacy installations, `RSTATION_WORKER_*` fields define controller pools, including backups and proxies. Generic CLI variables from an identified native process can provide evidence of its selected connection. The worker's saved revision identifies the active provider registry. Mismatched revisions or pool fingerprints leave attribution unverified. Successful collection replaces each installation's current inventory and preserves sampled history.

The middle portion names the provider’s actual token group in English, not a model-family guess. The operator maintains the verified translation in the canonical mapping; raw group spelling and provider-interface labels remain private bin inventory metadata. Canonicalization case-folds Latin letters and replaces spaces and hyphens with underscores. The entire name is validated, excluding empty components, controls and markup.

Every active worker has one `health` status: `working` (green), `transient_error` (yellow), or `needs_attention` (red). Red takes priority at exactly six hours since the latest real model response, regardless of process state, tools or GPU progress. Until the first response, the clock starts at the first recorded observation. The clock persists through worker and dashboard restarts. Only a real model response resets it. Below that threshold, blocked, retrying, paused, stopped, stale and otherwise nonworking slots are yellow. Green requires a running/continuing state, fresh host evidence and a recent response/completed tool or verified advancing foreground experiment. Actual process state and response age remain visible.

Explicitly retired workers have `health=intentional` and appear separately. Pool and family counts, row badges, filtered worker lists and the hook all derive from `health`. Provider/key availability is separate evidence and does not override a worker status. Missing host data never hides a worker or suppresses an already-due alert.

Each `/api/snapshot` worker includes `needs_attention` (exactly `health == "needs_attention"`), `attention_known`, `attention_since`, `attention_due_at` and `attention_threshold_seconds` (21600). `attention_known` means the response/first-observation clock is known, independently of host freshness. Consumers can retain their check of both booleans. Top-level and family `need_attention` equal `counts.needs_attention`; `active_total` equals the sum of the three active status counts. On a failed page refresh, last recorded process states remain visible, active rows turn yellow or overdue red, and the response clocks continue.

Ongoing native Claude `system/api_retry` events make a running worker yellow even when its preceding response is recent. Only the current live launch is inspected; a later real assistant response or successful result clears the retry. Retry evidence expires after five minutes, and repeated collection or unrelated transcript writes do not renew it. Older launches, pre-launch/future timestamps and incomplete records cannot establish a retry. The six-hour response rule still takes precedence. Only an HTTP status and observation time leave the collector; error text stays private.

### Directly supervised Gemini workers

For configured Gemini workers whose managed launcher is paused, the collector can recognize an external native launch from a local `operator_api*/operator.json` receipt under the worker runtime directory. This inspection runs as the workspace owner. The receipt binds the workspace, slot, session, model, route, launch time and exact process arguments to a live PID and start token. The collector cross-checks the native transcript's identity and any recorded provider route. An optional worker setting, `direct_provider`, supplies or constrains the route name. A fresh `operator_api_supervisor.json` receipt can establish Waiting or Retrying after the most recent native launch exits with a complete successful result. Managed holds and explicit retirements remain authoritative.

Completed command evidence requires a native completion timestamp and a matching completed step in the checkpointed conversation database. For a live command, the optional `active_command` receipt contains `sid`, `step`, `process_pid`, `process_start_token` and `timeout_seconds`. The collector matches a single unfinished native command to a live shell descendant and derives its deadline from the process start time. The timeout must be positive and at most six hours. Command text, process identities, session IDs and receipt paths stay on the host or are reduced to opaque comparison keys for the dashboard store.

Direct activity has its own attention clock based on the last verified tool completion or command start, with the first owner observation as a fallback. The clock can continue through a paused gap with the same managed launch. Details label prior managed responses and direct activity from a paused gap as history. Expired commands and stale supervisor evidence lose live status. Direct commands and tool completions do not count as provider responses or route successes.
