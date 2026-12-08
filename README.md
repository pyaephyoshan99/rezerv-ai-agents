# rezerv-agents

Rezerv's agentic development system. It takes a task (from Asana or the command line) through a fixed
pipeline of AI agents to a draft GitHub pull request. **Engineers approve every plan and review every PR.**
The agents never merge, never force-push, and only push to `agent/*` branches.

- Full specification: [`BUILD_SPEC.md`](BUILD_SPEC.md)
- What is built, how to run each part, and open questions: [`PROGRESS.md`](PROGRESS.md)
- Rules for working in this repo (including with Claude Code): [`CLAUDE.md`](CLAUDE.md)
- Connecting a product repo, GitHub and Asana for the pilot: [`docs/SETUP.md`](docs/SETUP.md)

## How a run works

```
Asana task / CLI
      │
      ▼
 Intake ──► Context ──► Planner ──► engineer approves the plan
 (risk      (finds the   (plan with        │
  rules)     code)        acceptance       ▼
                          criteria)   Tester ──► Coder ──► Reviewer ──► draft PR
                                      (failing   (makes     (checks the
                                       tests)     them pass) diff vs plan)
```

- **Intake** applies the repo's risk rules. Tasks touching `manual_only` paths (payments, auth, migrations)
  stop for a human.
- **Context** (Haiku) uses a Roslyn symbol index and folder summaries to find the relevant files, so the
  Planner doesn't read the whole repo.
- **Planner** (Opus) writes a plan with acceptance criteria. For bugs, it also gives a root cause with
  evidence.
- **Tester** (Sonnet) writes tests from the acceptance criteria. They must fail before any code changes.
- **Coder** (Sonnet) changes the source until the tests pass. It cannot edit tests.
- **Reviewer** (Opus) checks the diff against the plan and the real build and test results. It never sees the
  Coder's reasoning.

The service, not an agent, decides whether builds and tests pass. Agents receive structured hand-offs, never
each other's transcripts.

## Safety model

- **Credentials:** only the control service holds them. Agents run in a separate worker process with no
  secrets and call Claude through an **LLM gateway** using a short-lived, per-job token.
- **Budgets and kill switch:** the gateway enforces per-run, daily and monthly budgets as a hard cap: before
  each model call it reserves the call's worst-case cost and refuses the call if that doesn't fit, even when
  several calls run at once. Agents' replies are capped at `gateway.worker_max_output_tokens` (32,000 by
  default), which keeps each reservation small. A kill switch (`rezerv-agents kill-switch on`) stops every
  model call at once.
- **Request limits:** webhook and gateway bodies are read only up to a size limit; anything larger is refused
  before it is fully read. A retried `/agent fix` or `/remember` command is saved only once.
- **Path policy:** agents can only write the paths their role allows, and blocked paths (`.git`, `.env*`,
  keys, `.agents/`) are never readable.
- **Command allowlist:** agents run commands only from the target repo's allowlist, never through a shell.
- **Untrusted text:** text from Asana, GitHub and the target repo is passed to agents only in delimited
  blocks.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- .NET 8 SDK (target builds and tests, and the Roslyn indexer)
- Docker (local PostgreSQL, and the database tests)
- Node.js (only to build the Console UI)

## Quick start (local)

```bash
uv sync                                                  # install dependencies
docker compose -f docker/compose.dev.yml up -d           # PostgreSQL 16 on 127.0.0.1:5433 (dev only)
uv run rezerv-agents db upgrade                          # create or upgrade the schema
uv run rezerv-agents validate-config --repo <target>     # check the target repo's .agents/config.yaml
```

Run a task against a local clone of a target repo:

```bash
read -s ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY    # never commit or paste the key
uv run rezerv-agents run --repo <target> --task-file task.md --type bug
```

`run` stops at the plan and asks for approval in the terminal, then runs tests, code and review.
`plan` stops after the plan. `submit` plus `serve` runs the same pipeline in the background.

To review plans in the browser instead, build the Console once and start it:

```bash
cd console && npm ci && npm run build && cd ..
uv run rezerv-agents console                             # open http://127.0.0.1:8790/
```

Approvals shows the review queue beside the selected plan, with Approve plan, Request changes and Cancel run.
Runs, run detail and Rules are in the sidebar, with the kill switch. Each plan has its own link
(`#/approvals/R-0042`).

To try it without a real product repo, copy `tests/fixtures/sample-dotnet-repo` into `var/sample-repo` and
`git init` it. The exact commands are in `PROGRESS.md` (M4a smoke test).

## Common commands

| Command | What it does |
|---|---|
| `rezerv-agents run` / `plan` / `submit` | Start a task (run here, stop at the plan, or queue it) |
| `rezerv-agents serve` | Run queued jobs, the gateway, and the GitHub/Asana webhooks |
| `rezerv-agents runs`, `show <run-id>` | List runs; show one run's history, stages, cost and tokens |
| `rezerv-agents approve` / `revise` / `stop <run-id>` | Decide on a plan waiting for approval (`--plan-version N` names the plan you read) |
| `rezerv-agents console` | Web Console on localhost: approvals, runs, rules, kill switch |
| `rezerv-agents kill-switch on\|off` | Stop or allow all model calls |
| `rezerv-agents eval --repo <path>` | Re-run past solved tasks and compare rule sets |
| `rezerv-agents index --repo <path>` | Build or show the symbol index for a repo |

Run `uv run rezerv-agents <command> --help` for options.

## Configuration

- **Service settings:** environment variables prefixed `REZERV_` (nested with `__`, for example
  `REZERV_KNOWLEDGE__ENABLED=false`), or a YAML file passed with `--config`. `.env` files are deliberately not
  read.
- **Secrets:** environment variables only (`ANTHROPIC_API_KEY`, the GitHub App key file, `ASANA_ACCESS_TOKEN`).
  Never put them in config files, code or logs.
- **Per target repo:** a `.agents/` folder with:
  - `AGENTS.md`: context about the repo for the agents;
  - `config.yaml`: build and test commands, the command allowlist, path rules, risk rules, budgets and areas;
  - `rules/<area>.md`: team rules, added through reviewed rule PRs;
  - `evals/tasks.yaml`: past tasks for evals.

  See `BUILD_SPEC.md` §9 and the sample in `tests/fixtures/sample-dotnet-repo/.agents/`.

## Repository layout

```
src/rezerv_agents/
  agents/        one module per agent (builds its input, calls the runtime, validates output)
  runtime/       AgentRuntime interface, Claude Agent SDK runtime, FakeRuntime, agent tools
  pipeline.py    stage jobs (intake → context → plan → test → code → review → publish)
  gateway/       LLM gateway: per-job tokens, budgets, usage accounting
  knowledge/     symbol index, lookups, folder summaries (Context agent)
  integrations/  GitHub, Asana, rules PRs
  evals/         eval runner
  db/            SQLAlchemy models, stores, Alembic migrations
  api/           FastAPI: webhooks, Console API
prompts/         agent role prompts (changed only by PR with eval results)
tools/roslyn-indexer/  .NET app that writes the C# symbol index
console/         Agent Console (React)
docker/          worker image, local database
tests/           unit (FakeRuntime, no network) and integration (real dotnet, PostgreSQL)
```

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src/                     # strict
uv run pytest                        # all tests (Docker needed for database tests)
uv run pytest tests/unit -q          # fast unit tests
cd console && npm ci && npm run typecheck && npm test && npm run build
```

- Tests never call Claude, Asana or GitHub over the network. Pipeline tests use `FakeRuntime` and
  `tests/fixtures/sample-dotnet-repo`.
- Work is built one milestone at a time (`BUILD_SPEC.md` §16) on a branch per milestone. A human reviews and
  merges every PR.
- Security-relevant code (policy, command runner, signatures, allowlists, budgets) needs tests for the refusal
  cases, not only the happy path.

## Status

M0–M9a are merged, along with the H1 hardening fixes and the U1 Console layout. M9b (monitoring and the bug watch
job) is deferred until a monitoring tool is chosen. Open items that need people (GitHub App, Asana setup,
SSO, eval tasks) are listed in `BUILD_SPEC.md` §17 and `PROGRESS.md`.
