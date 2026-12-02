# rStation Agent

**This repository is public.** Keep deployment addresses, account names, local paths, credentials, inventory, and host-specific artifacts in ignored local files. Use fictional fixtures in contributions. [Contribution policy](CONTRIBUTING.md)

This repository launches a full roster of researchers on rStation with the recommended setup: one Codex, one Claude and one Gemini researcher. You can change the roster to suit your needs.

A thin wrapper around the native CLIs adds useful research skills: **coder**, powered by GPT by default, writes code; **council** lets researchers consult other model families for ideas. It also provides quality-of-life features such as automatic backup-provider switching and conversation recovery.

**Requirements:** Linux or WSL, Python 3.11+, tmux, and the CLI for each family you use: [Codex CLI](https://github.com/openai/codex) (`codex`), [Claude Code](https://code.claude.com/docs/en/setup) (`claude`), or [Antigravity](https://antigravity.google/docs/cli/install) (`agy`). A GPU is needed only for GPU experiments.

```bash
git clone https://github.com/dualverse-ai/rstation-agent.git
cd rstation-agent
./setup.sh
cp .env.example .env
```

Put your provider settings in `.env`:

```dotenv
# Codex / GPT
CODEX_API_KEY=your-primary-key
CODEX_BASE_URL=https://your-codex-provider.example/v1
CODEX_BACKUP_API_KEY=
CODEX_BACKUP_BASE_URL=

# Claude
CLAUDE_API_KEY=your-primary-key
CLAUDE_BASE_URL=https://your-claude-provider.example
CLAUDE_BACKUP_API_KEY=
CLAUDE_BACKUP_BASE_URL=

# Gemini / Antigravity
GEMINI_API_KEY=your-primary-key
GEMINI_BASE_URL=https://your-gemini-provider.example
GEMINI_BACKUP_API_KEY=
GEMINI_BACKUP_BASE_URL=
```

Use the exact base URL supplied by each provider. Fill backup keys and endpoints if available; a blank backup endpoint reuses that family's primary endpoint.

```bash
# Recommended roster: one Codex, one Claude, one Gemini.
./agents start "$problem"

# Customize the roster: two Codex researchers only.
./agents start "$problem" --codex 2 --claude 0 --gemini 0 --no-council

./agents status
./agents send RUN_NAME all "Focus on this direction next."
./agents resume RUN_NAME
./agents stop RUN_NAME
```

Default models are `gpt-6.2-astra`, `claude-opus-5-5` and `gemini-4-neon-xhigh`. Use `--codex-model`, `--claude-model` or `--gemini-model` to select models available from your providers.

| Option | Default | What it does |
|---|---|---|
| `--codex N --claude N --gemini N` | 1 each | Number of researchers from each family; use 0 to omit a family. |
| `--coder` / `--no-coder` | On | Uses GPT (`gpt-6.2-sol`) to write, debug and test code directly in the researcher's workspace. `--coder-model` changes its model. |
| `--council` / `--no-council` | On | Lets researchers consult other configured model families for ideas and scientific advice. |
| `--supervisor` | Off | Adds a separate supervisor for research guidance and proposal decisions when explicitly requested. |

Workers register their research accounts and retain them with their workspaces. API failures retry automatically using your configured backup. `stop` stops the group and its experiments; `resume` continues saved research.

## GPU experiments

Add `--gpus 0,1` when starting a group to share those local GPUs. Each researcher uses one GPU at a time through `./gpu-run`; reservations are released when experiments finish. Research and coder tasks run in the user’s local environment.

## More

- [Configuration and troubleshooting](docs/usage.md): model selection, helper credentials, logs and invite-only problems.
- [Development](docs/development.md): tests and bundled runtime provenance.

## Local site file

Git ignores `site.local.json` beside the code. Use `site.local.example.json` to record relay hostnames and list provider endpoint domains and key or group names under `private_identifiers` for the publication guard. The launcher reads deployment settings from its environment, and Agent Pool gets its SSH destinations from the dashboard config's `hosts` mapping.
Set `profile_env_paths` in the dashboard's local site file to choose which files Agent Pool reads on each collector host, in order, with later files overriding earlier ones.
