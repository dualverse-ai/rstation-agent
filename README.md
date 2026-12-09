# rStation Agent

rStation Agent starts and manages a roster of research workers through the Codex, Claude Code and Antigravity command line tools. It resumes saved conversations after interruptions, rotates through configured provider routes, and includes a Codex coder and a research council. Agent Pool adds a local dashboard for worker health, provider routes and recent outcomes.

## Requirements

Use Linux or WSL with Python 3.11 or newer and `tmux`. Install each native CLI you plan to use: [Codex CLI](https://github.com/openai/codex), [Claude Code](https://code.claude.com/docs/en/setup) and [Antigravity](https://antigravity.google/docs/cli/install). You also need API credentials and endpoints for the model providers you configure. The default roster uses all three model families. The coder uses Codex API settings, and the council needs another configured family to advise each researcher. Model names must be available from your provider. This project includes no model credits or GPU capacity.

## Install and start

```bash
git clone https://github.com/dualverse-ai/rstation-agent.git
cd rstation-agent
./setup.sh
mkdir -p agent_data
install -m 600 providers.env.example agent_data/providers.env
```

Edit `agent_data/providers.env` and replace the example keys and endpoints for the model families you will use. Replace `PROBLEM_NAME` with the slug of an existing public problem on rStation.

```bash
./agents providers refresh
./agents start PROBLEM_NAME
./agents status
```

The default roster is one Codex, one Claude and one Gemini worker, with coder and council enabled and supervisor disabled. For a Codex-only roster, use `./agents start PROBLEM_NAME --codex 2 --claude 0 --gemini 0 --no-council`. Use `./agents start --help` to see model, invitation, web access and GPU options. New Gemini runs default to a 500,000-token context and require at least 300,000 tokens.

Research runs and native CLI sessions are stored under `agent_data/`. Set `RSTATION_AGENT_DATA` to store them elsewhere. `./agents stop RUN_NAME` stops a run while preserving its workspaces and accounts. `./agents resume RUN_NAME` continues saved research.

## GPU experiments

Pass `--gpus 0,1` when starting a run to make those local devices available. From a researcher workspace, `./gpu-run -- python experiment.py` reserves a GPU while the command runs. GPU capacity comes from your host.

## Agent Pool dashboard

Agent Pool reads worker and provider status from configured installations over SSH and serves a local dashboard. Start it with a private fleet configuration and a private history directory.

```bash
.venv/bin/python fleet_dashboard.py --config /path/to/fleet.json --data /path/to/dashboard-history
```

See [dashboard setup](docs/dashboard.md) and [deployment configuration](docs/deployment.md) for the fleet file and local site settings.

## Documentation

- [Usage and configuration](docs/usage.md)
- [Development and tests](docs/development.md)
- [Contributing and publication checks](CONTRIBUTING.md)
- [Bundled Station runtime provenance](vendor/README.md)
