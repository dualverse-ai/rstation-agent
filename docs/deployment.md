# Local deployment configuration

Use `deployment.env.example` as a reference when updating an ignored `.env` or service environment. The examples are placeholders. For an existing installation, carry forward the actual directory paths, endpoint settings and ports from that installation's private configuration before upgrading. This source change requires no edits to a running installation.

## Protected operations

The guardian and root issuer must use the same absolute `RSTATION_UPGRADE_STORE` path. Pass it explicitly through the root issuer's environment when using an isolated interpreter. Include the same setting in the controller service environment and the handoff environment. Keep the store and all ancestors root-owned and unwritable by group and others. Maintain the same store to preserve outstanding request and archive state. A guardian with no configured store still performs ordinary crash recovery.

Use `RSTATION_FRESH_APPROVAL_DIR`, `RSTATION_GEMINI_SAVED_APPROVAL_DIR`, and `RSTATION_GEMINI_FAILED_CLAIM_DIR` for the corresponding protected approval and permit readers and issuers. When migrating, point each at its existing store. Set the applicable variables in the worker controller service and root issuer environments. The approval checks still require protected directory ownership and modes. Missing configuration leaves protected actions unavailable until the operator configures them. [Protected handoff](controller-upgrades.md)

For the ordinary launcher, put reader settings in the installation's ignored `.env` or export them in the launcher environment. Exported settings take precedence. The launcher passes its effective settings to newly started controllers and guardians, and manual fresh and failed-claim commands use the same configuration. Process environment changes take effect on startup. Root issuers require explicit environment settings from a trusted operator and do not load the launcher's `.env`.

Set `RSTATION_GEMINI_TOOL_RESULT_HOSTS` to the comma-separated exact upstream hostnames requiring Gemini tool-result correction. The selection also enables SSE normalization for those hosts. Apply the same setting to the controller and to the account that prepares explicit failed-claim recovery. Recovery still verifies the existing policy and root permit. Ordinary configurable SSE compatibility remains available through the run configuration.

## Fleet dashboard

Use the optional `site.local.json` to configure installation-specific settings. Start from `site.local.example.json` and keep the file at the checkout root. Set `profile_env_paths` to give the collector a list of files to read on each SSH host. It expands home-relative paths on that host and applies later files over earlier ones. The `stream_relay_hosts` field lists upstream hostnames for Gemini stream compatibility.

Use `fleet.example.json` as the schema for a private fleet config. Supply your existing SSH aliases and toolkit directories, the previous dashboard port if clients rely on it, and an optional loopback GPU pool URL. A port of zero selects a free loopback port. The dashboard prints the assigned port on startup.

The collector looks for literal provider-specific assignments in the toolkit's `.env` and optional `.internal/provider.env`. If an installation used a separate account-level provider profile, place the same approved assignments at the new ignored toolkit path before switching collector source. Keep its permissions private. Package indexes and download proxies belong in your existing package-manager and account configuration. [Fleet dashboard](dashboard.md)

## Tool discovery

For a shared Node installation, add its executable directory to the worker service's `PATH`. Automatic NVM discovery uses the worker's own home. Set `CONDA_BIN_PATH` to the approved shared Conda executable when Conda lives outside the account or system defaults.
