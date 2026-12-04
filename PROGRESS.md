# PROGRESS.md

Status of the build, one milestone at a time (`BUILD_SPEC.md` section 16).

| Milestone | Status |
|---|---|
| M0: Skeleton | **Done, awaiting human review** (branch `m0-skeleton`) |
| M1: Workspace, policy, commands | Not started |
| M2–M9 | Not started |

---

## M0: Skeleton (2026-12-04)

### What was built
- **Project setup:** `pyproject.toml` (uv, hatchling, Python 3.12), ruff (lint + format), `mypy --strict` on `src/`
  with the pydantic plugin, pytest + pytest-asyncio. `uv.lock` is committed.
- **Package layout** per §4.1: `src/rezerv_agents/` with empty `domain`, `runtime`, `agents`, `gateway`, `db`,
  `api`, `integrations`, `knowledge`, `evals` packages. Each docstring names the milestone that fills it in.
- **`config.py`:** `Settings` (pydantic-settings). Sources, highest priority first: keyword arguments, then
  `REZERV_*` environment variables (`__` for nesting, e.g. `REZERV_MODELS__PLANNER`), then an optional YAML file,
  then defaults. Per-role model IDs follow §6.2, plus `rule_drafter` (Haiku, §9.4). Command-runner defaults
  (600 s timeout, 20 KB output cap, environment-variable allowlist). Unknown keys are rejected. Settings are frozen.
  `.env` files are deliberately **not** read. `load_settings()` returns a fresh object, so there is no global state.
- **`domain/repo_config.py`:** pydantic schema for `.agents/config.yaml` (§9.2) with `extra="forbid"` at every
  level and the spec defaults. Also rejects empty argv prefixes (an empty prefix would allow every command),
  shell strings instead of argv lists, non-positive budgets, empty globs, and area names outside `[a-z0-9_-]`
  (area names become rule file names). YAML is loaded with `safe_load`.
- **`logs.py`:** structured JSON logger. Context (`run_id`, `stage`, `agent`, `attempt`) is bound explicitly on the
  logger. Anthropic keys, GitHub tokens, bearer tokens and PEM private keys are redacted in messages and fields.
- **`cli.py`** (typer): `--help`, `--config <file>`, `version`, `show-models`, `validate-config --repo <path>`.
- **`tests/fixtures/sample-dotnet-repo`:** .NET 8 solution with one class library (`ReservationWindow`: `Overlaps`,
  `Duration`, `FromLocalTimes`) and one xUnit test project (4 tests). Also has `global.json`, `Directory.Build.props`
  (nullable on, warnings as errors) and a full `.agents/` folder (`AGENTS.md`, `config.yaml`, `rules/general.md`,
  `rules/reservations.md` with one `active` and one `proposed` rule, and an empty `evals/tasks.yaml`).
  `FromLocalTimes` rejects windows that cross midnight. This is left in on purpose as a realistic bug/feature task
  for the M2/M3 smoke tests ("Editing a booking that crosses midnight succeeds").
- **`docker/worker.Dockerfile`:** `python:3.12-slim-bookworm` base, with the .NET 8 SDK and Node 24 LTS copied in
  from their official images, plus git and uv. rezerv-agents is installed in a venv. Runs as non-root `agent`
  (uid 10001) in `/work`. No credentials.
- **`.github/workflows/ci.yml`:** job 1 runs ruff, mypy, pytest (including the dotnet integration test) and a CLI
  smoke test. Job 2 builds the worker image, runs the CLI inside it, and runs `dotnet test` on the fixture inside it.
- `prompts/README.md`: placeholder. The role prompts arrive in M2/M3.

### How to run
```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy src/
uv run pytest                                   # 49 tests; the dotnet test is skipped if no .NET SDK
uv run rezerv-agents --help
uv run rezerv-agents validate-config --repo tests/fixtures/sample-dotnet-repo
docker build -f docker/worker.Dockerfile -t rezerv-agents-worker .
docker run --rm -v "$PWD/tests/fixtures/sample-dotnet-repo:/fixture:ro" rezerv-agents-worker \
  bash -c 'cp -r /fixture /work/repo && cd /work/repo && dotnet test --nologo'
```

### Verified locally
- ruff, ruff format, mypy (strict, 14 files) all clean. pytest: 49 passed, including `dotnet test` on the fixture.
- Worker image builds. Inside it: Python 3.12.16, .NET SDK 8.0.428, Node v24.23.0, npm 11.21.3, git 2.39.5, uid 10001.
  `dotnet test` on the fixture: 4/4 passed.
- **Not verified:** that GitHub Actions CI is green. The repo has no remote yet, so the workflow has never run.

### Assumptions (please confirm or correct)
1. **.NET SDK 8.0 (LTS)** for the worker image and the fixture (`global.json` 8.0.100, `rollForward: latestFeature`).
   This matches the local machine. `TODO(human)` §17 item 2 is still open.
2. **Node 24** as "Node LTS" in the worker image.
3. **typer** is the CLI library (the plan proposed it and was approved).
4. `ruff` is configured to skip `*.md`. Ruff 0.17 formats Python code blocks inside Markdown, and it had re-spaced
   the code sample in `BUILD_SPEC.md` §6.1. That change was reverted, so the spec is unchanged.
5. `risk.manual_only` defaults to the §9.2 example globs (Payments, Auth, Migrations), matching the §1.2 non-goals.

### Open questions / `TODO(human)`
- §17 item 1: target repo names, GitHub org, base branch. Not needed until later milestones.
- §17 item 2: .NET SDK version used by `rezerv-backend` (see assumption 1).
- Where to push this repo so CI can run (no git remote is configured).
- The test SDK prints a warning in the container about `VSTEST_ARTIFACTS_DIRECTORY` / an outdated
  `Microsoft.NET.Test.Sdk` (17.11.1). It doesn't affect results. The fixture's package versions can be bumped later
  if you want them to match `rezerv-backend`.
