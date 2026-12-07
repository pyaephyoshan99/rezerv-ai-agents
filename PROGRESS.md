# PROGRESS.md

Status of the build, one milestone at a time (`BUILD_SPEC.md` section 16).

| Milestone | Status |
|---|---|
| M0: Skeleton | **Done, merged** (PR #1, 2026-12-07; CI green on `main`) |
| M1: Workspace, policy, commands | **Done, awaiting human review** (branch `m1-workspace-policy`) |
| M2–M9 | Not started |

---

## M1: Workspace, policy, commands (2026-12-07)

### What was built
- **`policy.py`: path policy (§7.2, §14.6).**
  - A `**`-aware glob matcher. Python 3.12's `fnmatch` doesn't handle `**` correctly.
  - `resolve_in_workspace()` refuses `..` escapes, absolute paths outside the workspace, NUL bytes, and
    symlinks that lead outside, including dangling links and chains of links.
  - `WritePolicy` with `check_read()` / `check_write()`, built per role by `build_write_policy()`:
    - every role is refused the always-blocked globs from §7.2 plus the repo's `paths.blocked`, for reads
      **and** writes;
    - Tester may write only `tester_can_write`;
    - Coder may write anything except `coder_cannot_write`;
    - Intake, Context, Planner, Reviewer and rule drafter are read-only.
  - Each refusal has its own exception type: `PathEscapeError`, `BlockedPathError`, `WriteNotAllowedError`
    (all subclasses of `PolicyViolation`).
  - Every check looks at both the requested path and where it really points, so a symlink can't be used to
    write source from `tests/`, or to reach `.env`.
  - `matches_any()` is ready for the M3 deterministic risk rules.
- **`commands.py`: safe command runner (§7.3).**
  - The argv must start with an allowlisted prefix, compared token by token. There is no shell
    (`create_subprocess_exec`).
  - Arguments that look like paths (including `--opt=path` and `-p:X=path`) must stay inside the workspace.
  - Timeout (default 600 s) kills the whole process group, grandchildren included.
  - The child gets only allowlisted environment variables plus forced telemetry-off settings, and stdin is
    closed.
  - Raw output is captured with a bounded buffer. It is trimmed to a cap (default 20 KB) as head + error lines
    from the omitted middle + tail, and the absolute workspace path is shortened to `.`.
  - `kind="test"` reduces `dotnet test` output to counts, failing test names, error messages and the first 3
    stack lines, plus any build errors. The result is a `CommandResult` with an optional `TestRunSummary`.
- **`workspace.py`: per-run checkout (§7.1).**
  - `Workspace.create()` clones into `<workspaces_dir>/<run-id>`, creates `agent/<run-id>-<slug>` from the
    base branch and records `base_sha`.
  - `diff()` and `changed_files()` are always against `base_sha` and include new untracked files.
  - `commit()` uses `[agent:<role>] <run-id>: <summary>`. `Workspace.open()` reattaches to a workspace for M4
    resumes; `remove()` deletes it.
  - Run IDs are validated (`R-0001`) and slugs sanitised. A source or base branch starting with `-` is
    refused, to block option injection.
  - Git safety:
    - repo hooks never run (`core.hooksPath` forced on the command line, plus `--no-verify`);
    - user and system git config are ignored;
    - `protocol.ext` is disabled;
    - diffs use `--no-ext-diff --no-textconv`.
  - No push: that arrives in M5.
- **`config.py`:** added `git.author_name` / `git.author_email` (default `rezerv-agents <rezerv-agents@localhost>`)
  and `workspaces_dir` (default `var/workspaces`).
- **Recorded fixtures:** `tests/fixtures/command-output/` holds real `dotnet test` output (2 failing tests, and
  a compile error) captured from the sample repo, with paths normalised to `/work/repo`.

### Tests (335 total, all passing)
- **`test_policy.py` (204):**
  - glob edge cases;
  - `..`, absolute-path, symlinked-file, symlinked-directory, dangling-symlink and symlink-chain escapes;
  - every always-blocked glob × every role, for read and write, including upper-case variants;
  - symlink to `.env` refused;
  - repo `blocked` globs;
  - read-only roles refuse all writes;
  - Tester allowed/refused paths, and the symlink trick;
  - Coder allowed/refused paths, and the symlink trick;
  - build/CI config write-protected but readable;
  - custom paths from config.
- **`test_commands.py` (44):**
  - 11 non-allowlisted commands refused, including lookalike tokens, `bash -c` and a different `argv[0]`;
  - malformed argv; an empty prefix allows nothing;
  - path arguments escaping the workspace;
  - a refused command never starts;
  - shell metacharacters stay literal;
  - timeout kills a grandchild;
  - host secrets (`ANTHROPIC_API_KEY`, `GITHUB_TOKEN`, …) don't reach the child;
  - 4.5 MB of output trimmed to the cap with the head, tail and error line kept;
  - parsing of the recorded `dotnet test` output.
- **`test_workspace.py` (36):**
  - slugs, branch names, invalid run IDs, commit message format;
  - clone and branch, non-default base branch, existing workspace refused, option injection refused;
  - added, modified and deleted files;
  - diff against `base_sha` across several commits plus uncommitted files, byte-identical to `git diff`;
  - ignored build output excluded;
  - commit author and format, empty commit returns None;
  - repo hooks don't run even when `core.hooksPath` is set in the repo;
  - the source repo is untouched.
- **`tests/integration/test_runner_dotnet.py`:** end to end with the real .NET SDK. A workspace is created, the
  Tester policy allows writing a new test, and the runner refuses `dotnet run`. `dotnet test` through the
  runner returns the exact failing test name and message. The commit and changed-file list are checked.

### How to run
```bash
uv run pytest tests/unit -q                        # fast
uv run pytest                                      # includes the dotnet integration tests
```
The modules are libraries for now. The CLI uses them from M2 (`plan`) and M3 (`run`).

### Assumptions and interpretations (please review)
1. **§14.6 write-protected list.** §14.6 says agents cannot edit CI config or test/build infrastructure, but
   §7.2 lists only some globs. I added a **write-only** block, so these files stay readable, for:
   - `global.json`
   - `nuget.config`
   - `Directory.Build.props` / `Directory.Build.targets` / `Directory.Packages.props`
   - `*.runsettings`
   - `.editorconfig`
   - `.config/dotnet-tools.json`
   - `.gitattributes` / `.gitmodules`
   - non-GitHub CI files (`.gitlab-ci.yml`, `azure-pipelines*.yml`, `Jenkinsfile`, `.circleci/**`)

   Blocking `Directory.Packages.props` means agents can't add NuGet packages under central package
   management. I think that's right for the pilot ("no new dependencies without approval"). Say if you want
   any of these removed.
2. **Deny lists match case-insensitively and also match parent directories.** For example, `.ENV` is blocked,
   and so is everything under a `secrets/` folder. Allow lists (`tester_can_write`) are case-sensitive and
   match the path itself. This errs on the side of refusing.
3. **Path-like command arguments** (containing `/`, or starting with `.` or `/`) must resolve inside the
   workspace. This means MSBuild switches must use the `-p:` form, not `/p:`. `~` is not expanded (there is no
   shell), so it is just a folder name.
4. **Git author** for agent commits: `rezerv-agents <rezerv-agents@localhost>`, configurable via
   `REZERV_GIT__AUTHOR_NAME` / `REZERV_GIT__AUTHOR_EMAIL`.

### Known limits (by design, for later milestones)
- `dotnet build` / `dotnet test` run code from the repo (MSBuild targets, test code). Path policy can't contain
  that. The containment is the worker container (no credentials, restricted network: M4 / §14.2).
- The policy check and the write are separate steps, so a process could swap a symlink in between. In the
  pilot, only the agent's own tool calls write files, inside its own container.
- The workspace clones the source fresh for each run. A cached mirror + `git worktree` (§7.1, optional) can
  come later if clone time matters for `rezerv-backend`.

### Open questions
- Confirm or adjust the §14.6 write-protected list above (assumption 1).
- Should agent commits use a real bot identity (e.g. the GitHub App's) instead of `rezerv-agents@localhost`?
  M5 may need this anyway.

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
