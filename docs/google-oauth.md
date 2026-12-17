# Managed Gemini subscriptions setup guide

Use this guide as the local AI agent setting up official Google AI Pro or Ultra subscriptions in Agent Pool. Work through one subscription at a time: you prepare each private folder, run the sign-in prompt, verify usage, and wire up the local dashboard and automatic slot link. The user completes Google sign-in in their browser. Use this only with your own paid subscriptions and the unmodified `agy` CLI (do not share, pool, or resell individual entitlements across multiple users).

## 1. Ask the user for subscription details

Before running commands, ask the user:

- Which Google AI Pro or Ultra subscriptions they want Agent Pool to manage, plus a short folder name (slot) and display label for each (for example `sub1` / "Subscription 1", `sub2` / "Subscription 2").
- Whether any subscription should be kept on `standby` (tracked on the dashboard, excluded from rotation/alerts) or marked `"auto_rotate": false` (wait-for-reset only, for lower-priority workloads that should never pull quota from higher-priority subscriptions).
- Whether this machine connects to Google directly or through an HTTP proxy.
- Where to store the private account folders (default `~/.local/share/google-oauth-accounts`, outside Git) and where the private dashboard configuration (`fleet.json`) lives.

**Capacity planning:** start with roughly **one Google AI Ultra (20x) subscription per three Gemini agents**. Monitor actual weekly usage and the projected end-of-week buffer on the dashboard, then add or rebalance subscriptions based on observed workload intensity.

## 2. Check the CLI and network

Complete the [Agent Pool installation](../README.md#installation). In Bash from the repository root, run `agy --version` and confirm **[Antigravity CLI](https://antigravity.google/docs/cli/install) 1.5.32 or later**. Older builds such as 1.5.19 may reject the unified file format created by 1.5.32.

Use a shell without API-key or gateway overrides. On a direct connection, leave proxy variables unset. On a host that requires an HTTP proxy for Google, set `PROXY_URL` and keep `rstation.ai` direct:

```bash
export HTTP_PROXY="${PROXY_URL:?Set the proxy URL first}"
export HTTPS_PROXY="$HTTP_PROXY"
export NO_PROXY="localhost,127.0.0.1,::1,rstation.ai,.rstation.ai${NO_PROXY:+,$NO_PROXY}"
export http_proxy="$HTTP_PROXY" https_proxy="$HTTPS_PROXY" no_proxy="$NO_PROXY"
```

The local dashboard probe starts with a clean environment and does not inherit shell proxy variables. If the local probe requires a proxy, point `agy_bin` at a private wrapper script that sets the approved proxy variables and `exec`s `agy "$@"`. For SSH remote probes, set `remote.proxy` and `remote.no_proxy`.

## 3. Sign in each subscription interactively

Create one private mode-`0700` folder per subscription under the agreed vault directory (`quota_root`). Keep the sign-in flow one account at a time and never log or commit tokens:

```bash
umask 077
quota_root="$HOME/.local/share/google-oauth-accounts"
quota_home="$quota_root/sub1"
mkdir -p "$quota_home"
chmod 700 "$quota_root" "$quota_home"
quota_env=(
  "HOME=$quota_home"
  "XDG_CONFIG_HOME=$quota_home/.config"
  "XDG_DATA_HOME=$quota_home/.local/share"
  "XDG_CACHE_HOME=$quota_home/.cache"
  "XDG_STATE_HOME=$quota_home/.local/state"
  AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
)
env "${quota_env[@]}" BROWSER=/bin/true agy login --no-browser
```

1. **Show the printed Google sign-in URL to the user** while keeping the `agy login` command waiting for stdin.
2. Ask the user to open the URL in their browser, sign in to the intended Google account, and paste the authorization code back within ~5 minutes (enter it into the waiting `agy login` prompt).
3. **If Google returns a one-time personal Antigravity verification URL** (`accounts.google.com/v3/signin/continue?...`), show that verification URL to the user, wait for them to confirm verification is complete, and then run `env "${quota_env[@]}" BROWSER=/bin/true agy login --no-browser` again for a fresh login link.

## 4. Verify each subscription before moving on

```bash
env "${quota_env[@]}" agy login --status
env "${quota_env[@]}" agy usage
```

Confirm that `agy login --status` succeeds for the intended Google account and `agy usage` shows the Gemini weekly and five-hour balances. Optionally verify live model inference with a one-turn prompt (consumes minimal quota):

```bash
env "${quota_env[@]}" agy -p 'Reply with OK.'
```

Repeat steps 3 and 4 with a separate slot name (`sub2`, `sub3`, …) for each remaining subscription, rebuilding `quota_env` each time.

## 5. Enable automatic switching and the local dashboard

Merge `oauth_quotas` into your private `fleet.json` (preserving any existing `hosts` settings). Setting `active_link` tells Agent Pool to maintain an atomic symlink pointing to the eligible subscription with the highest projected end-of-week buffer, automatically switching it whenever the active subscription drops strictly **below 3%** weekly remaining:

```json
{
  "hosts": {},
  "oauth_quotas": {
    "vault_dir": "~/.local/share/google-oauth-accounts",
    "active_link": "~/.local/share/google-oauth-accounts/active",
    "interval_seconds": 600,
    "alert_threshold_pct": 3,
    "accounts": {
      "sub1": {"label": "Subscription 1", "assigned": "Gemini workers"},
      "sub2": {"label": "Subscription 2", "assigned": "Gemini workers"},
      "math": {"label": "Low-priority pool", "auto_rotate": false},
      "reserve": {"label": "Reserve", "standby": true}
    }
  }
}
```

Agent Pool automatically discovers signed-in non-symlink subdirectories under `vault_dir` (the `active` symlink itself is ignored during discovery).

| Setting | Meaning |
| --- | --- |
| `vault_dir`, `agy_bin` | Private folder containing signed-in `<slot>/` directories and optional path to `agy`. |
| `active_link` | Symlink path maintained atomically by Agent Pool. Initialized to the eligible subscription with the highest projected buffer, and switched automatically whenever the active subscription drops below `alert_threshold_pct`. |
| `alert_threshold_pct` | Weekly remaining percentage below which automatic rotation (and red alert if unrotated) triggers. Default is `3` (strictly `< 3%`; exactly `3%` stays active). |
| `auto_rotate` | Global boolean (defaults to `true` when `active_link` or `rotate_cmd` is set). Set `false` for monitoring only. |
| `rotate_cmd` | Optional executable + arguments invoked on rotation with `[from_slot, to_slot, to_home]` and non-secret `OAUTH_*` environment variables (for signaling remote hosts or reloading running sessions). Never reads or passes raw tokens. |
| `interval_seconds` | Poll cadence in seconds (default `600`). |
| `accounts.<name>` | Optional `label`, `assigned`, `home`, `standby` (exclude from rotation and alerts), and `auto_rotate: false` (wait-for-reset only: never rotated away and never selected as a target). |
| `accounts.<name>.remote` | Optional SSH quota probe (`host`, absolute `home`, optional `user`, `agy_bin`, `cache_dir`, `proxy`, `no_proxy`, `settings_json`). |
| `alert_cmd`, `timezone`, `alert_note` | Optional notification command and formatting. Fires only when an eligible subscription drops below threshold and was **not** rotated away (e.g., all subscriptions are low, rotation failed, or rotation is disabled). |

## 6. Launch Gemini agents using the managed active slot

Run the initial poll so Agent Pool creates `active_link` pointing to your subscription with the most available buffer, then launch Gemini runs using `active_link` as their CLI home:

```bash
fleet_dir="${FLEET_DIR:?Set the private fleet directory}"
.venv/bin/python oauth_quotas.py --config "$fleet_dir/fleet.json" --data "$fleet_dir/history" --once
readlink -f "$HOME/.local/share/google-oauth-accounts/active"
```

Start the dashboard (which polls and rotates in the background):

```bash
.venv/bin/python fleet_dashboard.py --config "$fleet_dir/fleet.json" --data "$fleet_dir/history"
```

To keep automatic switching active 24/7 even when your laptop is off, run `fleet_dashboard.py` (or a 10-minute cron job invoking `oauth_quotas.py --once`) on an always-on host; already-running agents continue unaffected if the monitoring machine sleeps.

Launch a Gemini researcher against the managed active slot (replace `PROBLEM_NAME` with your target rStation problem):

```bash
active_home="$HOME/.local/share/google-oauth-accounts/active"
env HOME="$active_home" \
    XDG_CONFIG_HOME="$active_home/.config" \
    XDG_DATA_HOME="$active_home/.local/share" \
    XDG_CACHE_HOME="$active_home/.cache" \
    XDG_STATE_HOME="$active_home/.local/state" \
    AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 \
    ./agents start PROBLEM_NAME --name first-run --codex 0 --claude 0 --gemini 1 --no-council --no-coder
```

Note: `active_link` switches take effect on new CLI invocations. If you need an already-running long-lived process or remote host to reload immediately on rotation, supply `rotate_cmd`.

## 7. Verification checklist

- [ ] Run a read-only check without mutating links or firing alerts: `.venv/bin/python oauth_quotas.py --config "$fleet_dir/fleet.json" --data "$fleet_dir/history" --once --no-alert`
- [ ] Open the local dashboard and verify **Google OAuth accounts** lists every signed-in subscription with matching weekly/five-hour balances, browser-local reset times, and projected buffers (after 2 hours of the cycle).
- [ ] Confirm the chosen subscription shows the **Active** tag and `readlink -f` on `active_link` resolves to its folder.
- [ ] Confirm any `standby` or `auto_rotate: false` (wait-for-reset) subscriptions display their expected tags and are excluded from rotation.
- [ ] Confirm that when an active subscription drops below 3% while another eligible subscription has quota above 3%, `active_link` switches atomically to the highest-projected-buffer peer and the dashboard shows **Rotated → &lt;target&gt;** — and turns **red** only if no spare subscription has buffer or a rotation fails.
