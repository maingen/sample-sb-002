# sample-sb-02

SolarBench sample task (`sample-sb-002`): a week-long solar operations desk, packaged as a self-contained [Harbor](https://pypi.org/project/harbor/) eval.

The runnable Harbor task lives under `task/` (two containers: `main` agent, `envsrv` world + grader). The environment ships hermetic (`no-network`); open the model API for the agent phase with `--allow-agent-host`.

## Prerequisites

1. **Docker** running (`docker info` should succeed).
2. **Harbor** installed:

   ```bash
   pip install harbor
   # or: uv tool install harbor
   ```

3. **API key** for the agent you want to run (oracle / nop need none):

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and set only the key(s) you need:

   | Agent | Env var |
   |---|---|
   | `oracle`, `nop` | — |
   | `claude-code` | `ANTHROPIC_API_KEY` |
   | `codex` | `OPENAI_API_KEY` |

   `.env` is gitignored. Never commit it.

## Verify the task (no API key)

Run these first. Both should finish in under a minute after images are built.

**Oracle** — replays the authored solution. Expect **reward 1.0**.

```bash
harbor run -p task -a oracle --job-name oracle-run --env-file .env -y
```

**Nop** — agent does nothing. Expect partial credit (**~0.37**).

```bash
harbor run -p task -a nop --job-name nop-run --env-file .env -y
```

## Run a real agent

Agent timeout is 3 hours (`task/task.toml`); a full week campaign can take a long time.

**Codex** (set `OPENAI_API_KEY` in `.env`):

```bash
harbor run -p task -a codex -m gpt-5.6-sol --job-name codex-run --env-file .env -y \
  --allow-agent-host api.openai.com
```

**Claude Code** (set `ANTHROPIC_API_KEY` in `.env`):

```bash
harbor run -p task -a claude-code -m claude-sonnet-4-5 --job-name agent-run --env-file .env -y \
  --allow-agent-host api.anthropic.com
```

Without `--allow-agent-host`, the agent cannot reach the provider API (hermetic `no-network` baseline).

## Results

Each run writes to `jobs/<job-name>/` (also gitignored).

```bash
harbor view jobs
```

Reward summary is in `jobs/<job-name>/result.json`.
