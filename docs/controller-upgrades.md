# Controller upgrades

The refreshed guardian ignores legacy `controller-upgrade.json` files. A protected request binds one source PID, kernel start token, and boot ID to the run's canonical path, device, and inode and to a target manifest and revision. The source authorization requires present process identity and ownership of the run's controller lock. Existing controllers can be authorized without reconstructing their loaded revision.

- `controller_guard.py` checks the protected request and signals only the authorized source using a Linux PID file descriptor. Native process, group, journal, and fresh-session checks still gate the handoff. The guardian reserves startup briefly for the operator launcher and falls back to ordinary crash recovery under the existing lock and backoff if that launcher exits or its lease expires.
- `controller_upgrade.py` verifies a protected bundle, serializes request publication and archival, and starts the replacement under the run owner's account with `--keep-experiments`. The issuer observes a kernel flock owned by its actual child on a private file descriptor. `main.py` takes that lock only after checking the authorized startup revision and reaching its ready checkpoint. Only the issuer persists the proof. A stale completion cannot consume a new request. A launched replacement without proof leaves the request for deployment review.
- `tests/test_controller_guard.py` covers stale hashes, failed archival, forged state, request replacement, PID reuse, the kernel startup witness, native tool and fresh-session deferral, wrong-revision status, guardian refresh, crash recovery, and STOP.

## Operator rollout

1. Check live source against the host's `before.sha256` and `dependencies.sha256`. Check that the patch applies cleanly and stage its payload. Install `controller_upgrade.py` first, then the updated `main.py` and guardian. Verify `release.sha256` afterward. Install a separate verified issuer copy and create the root-owned mode-`0755` store at `/var/lib/rstation-controller-upgrades`. Use a trusted system Python 3.10 or later with `-I` for the issuer.
2. Inventory legacy entries. With legacy publication serialized, archive only independently confirmed completed entries and record the request identity, evidence, and observation time. Preserve pending and unverified entries. End legacy publication. Recheck the actual guardian PID and start token, then send SIGTERM only to that guardian. Let the existing controller re-enrol it through the singleton locks. Verify a new guardian heartbeat and unchanged controller and native process identities, independent jobs and reservations. This refresh immediately disables the legacy marker trigger and requires no historical controller startup evidence.
3. Prepare a versioned root-owned bundle with the verified launcher sources and vendor dependencies. Use a trusted OS Python to run `python3 -m venv --copies "$bundle/.venv"` and install the verified dependency set into that environment. Bundle links must resolve within the bundle. Its Python home must resolve inside the bundle or the trusted OS under `/usr`. Retain the bundle for the controller lifetime. Pass the original run path and preserve the existing user home, environment, provider routes, and GPU coordination configuration.
4. Run the permission and manifest probe. Keep the run's operator-provided environment in a root-owned mode-`0600` JSON object of string values. Retain it for future handoffs because the protected controller disables ordinary same-UID `/proc/PID/environ` readback. Verify the source's current PID, start token, and boot ID from the kernel and confirm the source holds the run's controller lock. The issuer verifies all four Linux UIDs from the source's procfs status and checks process identity around the read. Start the handoff. Use `--expect` with the current ID for a superseding release.
5. Verify the expected native-tool or fresh-launch deferrals and one safe handoff. Confirm the replacement heartbeat progresses and check saved sessions, PAUSE, independent job identity and reservation state. `verified_live` requires the witnessed process to be live and match the current controller designation. `completed_historical` records a verified startup whose process no longer meets that check. Missing proof after the issuer exits appears as `deployment_review`. A failed startup does not authorize a second planned replacement. Ordinary recovery can still run. Older fleet collector builds still report legacy file presence as `upgrade_pending`. Use the protected record and guardian upgrade status for current requests.
6. Archive the exact ID after verification. Archive records a historical event, and the command reports whether the witnessed PID is still live. If archival fails, verified observation remains in the active record, closing the handoff. Retry archival with the same ID.

```bash
sudo /usr/bin/python3 -I "$issuer" probe "$bundle" "$bundle/release.sha256"
sudo /usr/bin/python3 -I "$issuer" handoff "$run" \
  --bundle "$bundle" --manifest "$bundle/release.sha256" --environment "$private_env_file" \
  --pid "$source_pid" --token "$source_start_token" --boot "$source_boot_id"
sudo /usr/bin/python3 -I "$issuer" archive "$run" --expect "$request_id"
```

## Trust and limits

The permission probe checks root ownership, directory permissions, the protected Python home, bundle links, the manifest, and Yama ptrace restrictions. Python starts in isolated mode with automatic site initialization disabled, and the launcher adds the pinned bundle and its site-packages explicitly. The operator supplies verified release bytes, the approved run and source identity, and a trusted private environment. The checksum manifests cover the supplied launcher sources. The operator must verify third-party dependencies and OS runtime provenance separately, keep the validated bundle immutable, and prevent process injection. The protected witness does not consume run-directory startup claims. A researcher who can disrupt the run or signals may still deny service.

No host deployment or root permission probe was performed from this clone. The isolated integration test exercises the real controller and private kernel-lock witness with a test-owned store and the supplied local interpreter.

## Verification and host bundles

The final revision passed all 38 guardian tests, including two consecutive isolated protected handoffs and UID validation. An earlier protected-launcher revision passed 129 targeted tests with one root-only skip. An earlier full-suite run reported 1,215 passes and 41 skips. Its three launcher failures passed after providing the checkout-local interpreter path. The full suite was not rerun on the final revision.

The H4, H6, and H7 patches applied to checksum-verified snapshots. After manifests matched and changed files compiled. H4 retains its Codex wrapper handling. H7 retains its existing guards and lacks the fresh-session API. The compatibility packages in `compat/guardian_upgrade/` contain only source and checksums. Their release manifests cover the supplied top-level host modules; vendor and interpreter provenance is verified separately before protected handoffs.

Python 3.10.12 compiled the changed files, ran the standalone issuer help, verified each staged manifest, and rejected a modified source file for each host. The local manifest checks bypassed the root ownership check for temporary fixtures. The production permission probe remains an operator step.

Operator 15907 reported Python 3.12 on H4 and Python 3.10 on H6 and H7. All three hosts have pidfd support and Yama scope 1. The operator verified all 37 enrolled controller and guardian pairs by process start token and command and reported zero active legacy markers.

| Host | Supplied source revision | Staged revision |
| --- | --- | --- |
| H4 | `22cc3c360fe75f36` | `1e93c56223882783` |
| H6 | `7d77f4575112c4bf` | `ebc4d97e4082b04b` |
| H7 | `056abac616e93228` | `1831ff82f40f27d7` |
