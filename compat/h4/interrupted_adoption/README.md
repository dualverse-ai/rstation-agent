# H4 interrupted-adoption compatibility fix

This source patch repairs the H4 deployment's existing session-adoption feature. A queued retry for the same session and current interrupted launch now reaches adoption validation before the general blocked-launch guard. The normal launch guards run after adoption. Other blocks, changed identities, refusals, pending controls and live work continue to prevent a retry.

The canonical launcher does not include H4's session-adoption module. Apply this patch only to a staging copy matching `before.sha256`; verify `after.sha256` before installation. It changes only `recovery.py` and `session_adoption.py`. Preserve the host's other code. Use the normal guarded installation and verify the loaded controller revision and original conversation before checking a fresh response and successful tool.

Copy `test_interrupted_adoption.py` into the staged host test directory. Run it together with `test_worker_control.py`, `test_fresh_approval.py` and `test_fresh_conversation.py` using `python -m pytest`. The tested H4 overlay passed 111 tests; its root-only permission probe was skipped. The tests exercise the real launcher and polling path with a synthetic native process, stale identities, live work, malformed queues and failed persistence. No production evidence is included here.
