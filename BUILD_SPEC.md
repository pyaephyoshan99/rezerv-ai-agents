# BUILD_SPEC.md: Rezerv Agentic Development System

> **For Claude Code:** this is the build specification for the `rezerv-agents` repository.
> Build **one milestone at a time** (section 16). After each milestone, stop, summarise what you built,
> list anything you assumed, and wait for a human to review and merge before starting the next one.
> Never skip ahead, and never weaken a guardrail in section 14 to make something work.
> Anything marked `TODO(human)` is a value or decision only the team can provide: ask, don't invent.

---

## 1. Purpose

Rezerv is moving from "AI as autocomplete" to **agentic development**: AI agents plan, test, write and
review code, while engineers stay in charge. Engineers approve every plan before coding starts,
review every change, and correct the agents. Every correction is recorded, so agents don't repeat mistakes.

This repository (`rezerv-agents`) is the system that runs those agents.

### 1.1 Rezerv context

| Item | Value |
|---|---|
| Product repos | `rezerv-backend` (C#/.NET) and `rezerv-frontend` (React). Separate repos. `TODO(human)`: confirm names and org |
| Pilot scope | **Backend only** for milestones M0–M9. Frontend support comes later |
| Task tracker | Asana. `TODO(human)`: workspace GID, pilot project GID |
| Code hosting | GitHub. Existing CI, tests and CodeRabbit stay as they are |
| Model access | Claude API key owned by the company (Claude Console org, dedicated workspace with spend limit) |
| Production monitoring | `TODO(human)`: Application Insights / Sentry / other (needed in M9 only) |

### 1.2 Non-goals (do not build)

- Auto-merging anything. Humans merge.
- Running multiple agent runs in parallel on the same repo (one active run per repo in the pilot).
- Any access to production systems, production databases or production secrets.
- Agents for payments, auth or database migrations: these are **manual-only** in the pilot.
- A general-purpose agent framework. Use the Claude Agent SDK for the agent loop (section 6.1).

---

## 2. Glossary

| Term | Meaning |
|---|---|
| **Run** | One attempt to take one Asana task from intake to PR. Has an ID like `R-0142` |
| **Stage** | A step in a run (intake, context, planning, …). See the state machine in section 5 |
| **Target repo** | The Rezerv repo an agent works on (e.g. `rezerv-backend`) |
| **Workspace** | An isolated checkout of the target repo for one run, on branch `agent/<run-id>-<slug>` |
| **Gate** | A point where the run waits for a human (plan approval; PR review) |
| **Rule** | An approved, scoped instruction stored in the target repo's `.agents/rules/*.md` |
| **Ground truth** | Build and test results the **service** produces by running commands itself. Never an agent's claim |

---

## 3. Tech stack and decisions

| Concern | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | Type hints everywhere; `mypy --strict` on `src/` |
| Packaging | `uv` + `pyproject.toml` | |
| Web/API | FastAPI | Webhooks (Asana, GitHub) and the Console API |
| Background work | A simple Postgres-backed job queue (e.g. `procrastinate`) or an equivalent | No Redis in the pilot unless needed |
| Database | PostgreSQL 16, SQLAlchemy 2 + Alembic | |
| Agent loop | **Claude Agent SDK (Python)**, authenticated with an **API key** | Behind the `AgentRuntime` interface (section 6.1). Verify the current SDK API against its official docs; don't guess signatures |
| Models | Configurable per agent; defaults in section 6.2 | Model IDs come from config, never hard-coded in agent logic |
| Worker sandbox | Docker image with Python, .NET SDK `TODO(human): version`, Node LTS, Git | One fresh container per run |
| Console UI | React + TypeScript (Vite) | Built in M7 |
| Tests | `pytest`, `pytest-asyncio`; `testcontainers` for Postgres | |
| Lint/format | `ruff` (lint + format) | |
| Tracing | OpenTelemetry + structured JSON logs | |

---

## 4. Architecture

```
Asana ──webhooks──┐                    ┌── GitHub (PRs, comments, CI, CodeRabbit)
                  ▼                    ▼
           ┌─────────────────────────────────┐        ┌────────────┐
Console ──►│ Control service (FastAPI)       │◄──────►│ PostgreSQL │
 (React)   │  - webhook handlers             │        └────────────┘
           │  - run state machine + gates    │
           │  - policy (paths, commands)     │
           │  - LLM gateway (holds API key,  │
           │    budgets, usage accounting)   │
           └──────────────┬──────────────────┘
                          │ starts one container per run (short-lived token, no secrets)
                          ▼
           ┌─────────────────────────────────┐
           │ Agent worker (Docker)           │
           │  Intake → Context → Planner →   │
           │  Tester → Coder → Reviewer      │
           │  Workspace: git checkout on     │
           │  branch agent/<run-id>-<slug>   │
           └─────────────────────────────────┘
```

**Key rules**
1. Only the control service holds credentials (Claude API key, GitHub App key, Asana token).
2. Workers call Claude **through the LLM gateway** in the control service using a short-lived, per-run token.
   The gateway enforces budgets and records every call's tokens and cost against the run.
3. Workers never call Asana or GitHub directly. They return results; the service posts them.
4. The service, not an agent, decides whether builds and tests pass.

> Note for M2–M3: before the gateway exists (M4), the CLI may read the API key from the
> `ANTHROPIC_API_KEY` environment variable on the developer's machine. From M4 onward, workers must use the gateway.

### 4.1 Repository layout (`rezerv-agents`)

```
rezerv-agents/
├── CLAUDE.md
├── BUILD_SPEC.md
├── PROGRESS.md                 # Claude Code updates this after each milestone
├── pyproject.toml
├── docker/
│   └── worker.Dockerfile
├── prompts/                    # Agent role prompts (versioned; changed only via PR + evals)
│   ├── intake.md
│   ├── context.md
│   ├── planner.md
│   ├── tester.md
│   ├── coder.md
│   └── reviewer.md
├── src/rezerv_agents/
│   ├── config.py               # Settings (env + config file), model IDs, budgets
│   ├── cli.py                  # `rezerv-agents` CLI
│   ├── domain/                 # Run, Stage, Plan, Review… (pydantic models)
│   ├── statemachine.py         # Allowed transitions (section 5)
│   ├── policy.py               # Path rules, command allowlist, risk rules
│   ├── workspace.py            # Clone/worktree, branch, diff, commit
│   ├── commands.py             # Safe command runner (no shell, timeouts, output trimming)
│   ├── runtime/
│   │   ├── base.py             # AgentRuntime interface
│   │   ├── claude_sdk.py       # Claude Agent SDK implementation
│   │   └── fake.py             # Scripted runtime for tests
│   ├── agents/                 # One module per agent: builds inputs, calls runtime, validates output
│   ├── pipeline.py             # Orchestrates stages for one run
│   ├── gateway/                # LLM gateway: per-run tokens, budgets, usage accounting
│   ├── db/                     # SQLAlchemy models + Alembic migrations
│   ├── api/                    # FastAPI app: webhooks, Console API
│   ├── integrations/
│   │   ├── asana.py
│   │   ├── github.py
│   │   └── monitoring.py       # Interface + one adapter (M9)
│   ├── knowledge/              # Symbol index client, summaries cache, lookup tools (M9)
│   └── evals/                  # Eval runner (M8)
├── tools/
│   └── roslyn-indexer/         # Small .NET console app that emits a symbol index as JSON (M9)
├── console/                    # React app (M7)
└── tests/
    ├── fixtures/sample-dotnet-repo/   # Tiny .NET solution with a test project, used in tests
    ├── unit/
    └── integration/
```

---

## 5. Run state machine

```
RECEIVED → INTAKE ─┬─► MANUAL_ONLY (terminal; high risk or too large)
                   └─► CONTEXT → PLANNING → AWAITING_APPROVAL
AWAITING_APPROVAL ─┬─ approve ──► TESTING → CODING → REVIEWING ─┬─ approved ──► PR_OPEN
                   ├─ revise ───► PLANNING                       └─ changes (≤ max rounds) ──► CODING
                   └─ stop ─────► CANCELLED                        (> max rounds) ──► NEEDS_HUMAN
PR_OPEN ─┬─ /agent fix ──► CODING   (then TESTS re-run → REVIEWING → PR updated)
         ├─ merged ─────► DONE
         └─ closed ─────► CANCELLED
Any non-terminal state ─ error/budget exceeded/kill switch ─► NEEDS_HUMAN or FAILED
```

Requirements
- Transitions are defined in **one table** in `statemachine.py`. Any other transition raises an error.
- Every transition writes an audit event: `run_id, from, to, actor (user id or "system"), reason, timestamp`.
- A run can sit in `AWAITING_APPROVAL` or `PR_OPEN` for days. Nothing may hold a process open while waiting.
  Each stage is a separate job, resumable from the database.
- Mapping to the Asana **Agent status** field (M6): RECEIVED/INTAKE/CONTEXT/PLANNING → "Planning";
  AWAITING_APPROVAL → "Plan ready"; APPROVED/TESTING/CODING → "Testing & coding"; REVIEWING → "In review";
  PR_OPEN → "PR open"; DONE → "Done"; NEEDS_HUMAN/MANUAL_ONLY/FAILED → "Needs human"; CANCELLED → "Cancelled".

---

## 6. Agents

### 6.1 `AgentRuntime` interface

All agents go through one interface, so the runtime can be swapped (Agent SDK, raw API, fake):

```python
class AgentRuntime(Protocol):
    async def run(
        self,
        *,
        role: str,                    # "planner", "coder", …
        model: str,
        system_prompt: str,           # stable parts first, so they can be cached (section 12)
        task_input: str,              # the variable part: task, context package, feedback
        workspace: Path,
        allowed_tools: list[str],
        write_policy: WritePolicy,    # enforced by hooks/permission callbacks, not by prompt
        output_schema: type[BaseModel],
        budget: RunBudget,            # max tokens / cost / turns for this call
    ) -> AgentResult[BaseModel]: ...
```

- `AgentResult` contains the validated structured output, token usage, cost, turns and a transcript reference.
- Output must validate against `output_schema`. On invalid output, retry once with the validation error; then fail the stage.
- `ClaudeSdkRuntime` enforces `write_policy` and the command allowlist through the SDK's permission/hook
  mechanism, so a denied action is refused before it runs.
- `FakeRuntime` returns scripted outputs and performs scripted file writes. All pipeline tests use it.

### 6.2 Agent definitions

| Agent | Default model | Tools | Can write | Output |
|---|---|---|---|---|
| Intake | `claude-haiku-5-5` | none (gets task text + changed-path guesses) | nothing | `IntakeResult` |
| Context | `claude-haiku-5-5` + knowledge tools | read, search, symbol lookup | nothing | `ContextPackage` |
| Planner | `claude-opus-5-5` | read, search, symbol lookup | nothing | `Plan` |
| Tester | `claude-sonnet-5-5` | read, search, write, run allowed commands | test paths only | `TestResult` |
| Coder | `claude-sonnet-5-5` | read, search, write, run allowed commands | source paths only | `CodeResult` |
| Reviewer | `claude-opus-5-5` | read, search, run allowed lint/analyzer commands | nothing | `Review` |

Model IDs are defaults in config and can be overridden per agent. Prompts live in `prompts/<role>.md`.

### 6.3 Output schemas (pydantic; shapes below are normative)

```jsonc
// IntakeResult
{ "decision": "proceed" | "manual_only" | "split",
  "risk": "low" | "medium" | "high",
  "reasons": ["touches src/Payments/**"],
  "estimated_files": 3,
  "task_type": "bug" | "feature" | "chore" }

// ContextPackage
{ "relevant_files": [{"path": "src/Reservations/ReservationWindow.cs", "why": "contains Overlaps()"}],
  "symbols": [{"name": "ReservationWindow.Overlaps", "path": "...", "line": 42}],
  "rules": ["rules/reservations.md#always-compare-booking-times-in-the-venues-time-zone"],
  "similar_past_runs": ["R-0118"],
  "notes": "..." }

// Plan
{ "summary": "...",
  "root_cause": { "statement": "...", "evidence": ["error-trace.txt line 14 → ..."] } | null,  // required for bugs
  "steps": [{"id": 1, "description": "...", "files": ["..."]}],
  "acceptance_criteria": [{"id": "AC1", "description": "Editing a booking that crosses midnight succeeds"}],
  "files": [{"path": "...", "change": "modify" | "create" | "delete", "risk": "low" | "medium" | "high"}],
  "similar_patterns": [{"path": "...", "action": "fix" | "dismiss", "reason": "..."}],  // bugs: same pattern elsewhere
  "risks": ["..."],
  "out_of_scope": ["..."] }

// TestResult
{ "tests_added": [{"path": "...", "name": "...", "covers": ["AC1"]}],
  "notes": "..." }

// CodeResult
{ "summary": "...", "files_changed": ["..."], "notes": "..." }

// Review
{ "verdict": "approve" | "request_changes",
  "issues": [{"severity": "blocker" | "major" | "minor", "path": "...", "line": 10,
              "description": "...", "suggestion": "..."}],
  "plan_conformance": "Each plan step and AC: done / missing / deviated, with reason",
  "summary": "..." }
```

### 6.4 Agent behaviour requirements

- **Planner** must output acceptance criteria. For `task_type == "bug"`, `root_cause` with evidence is required,
  and `similar_patterns` must list every match the context step found (fix or dismiss with reason).
- **Tester** writes tests **from the approved acceptance criteria**, before any source change.
  Every acceptance criterion must be covered by at least one test (`covers`).
- **Coder** receives: approved plan, the failing tests (names and failure output only), and, on retries, only the
  reviewer's issues and current failing tests. Never the full previous conversation.
- **Reviewer** receives: plan, diff against the base branch, ground-truth test and analyzer results.
  It does **not** receive the coder's reasoning or transcript.
- Every agent receives only the rules for the code areas the task touches (section 9.3).

---

## 7. Workspace, commands and policy

### 7.1 Workspace
- Clone the target repo (or reuse a cached mirror + `git worktree`) into a temp directory per run.
- Branch: `agent/<run-id>-<slug>` from the configured base branch (default `main`).
- Record `base_sha` at run start. All diffs are against `base_sha`.
- Commit at the end of each stage with message `[agent:<role>] <run-id>: <summary>`.
- Never push to any branch other than the run's own `agent/*` branch. Never force-push.

### 7.2 Path policy (enforced in `policy.py`, applied by runtime hooks)
- All paths must resolve inside the workspace; symlinks escaping it are refused.
- Always blocked for all agents: `.git/**`, `.github/**`, `.agents/**`, `**/*.pem`, `**/*.key`, `**/.env*`,
  `**/appsettings.*.json`, `**/secrets*`, plus anything in the target repo's `config.yaml` `paths.blocked`.
- Tester may write only `paths.tester_can_write` (default: `tests/**`, `**/*.Tests/**`).
- Coder may not write `paths.coder_cannot_write` (default: tests, plus everything always blocked).
- Planner, Context, Intake, Reviewer: read-only.

### 7.3 Command runner (`commands.py`)
- Only argv lists matching a prefix in `commands.allowed` from the target repo config. **No shell.**
- Timeout per command (default 600 s). Output trimmed: keep the summary, errors and failing test details;
  cap at ~20 KB with head/tail. For test runs, return failures only plus the pass/fail counts.
- Environment: no inherited secrets; only an allowlisted set of variables.

### 7.4 Ground-truth checks (service-run, not agent-run)
1. **Build:** `dotnet build` (or the configured build command) must pass.
2. **Fail-first check (after Tester):** run the new tests on the workspace **before** any source change.
   Every new test must **fail**. If any new test passes, the stage fails with reason
   "test does not reproduce the requirement/bug"; the Tester gets one retry with that feedback.
3. **Pass check (after Coder):** the new tests and the full existing test suite must pass.
4. **Static checks (before Reviewer):** configured analyzers/formatters, e.g. `dotnet format --verify-no-changes`.
5. **For bugs, base-branch check:** run the new tests against `base_sha` source (tests only applied). They must fail.
   This is the same as check 2 when the Tester runs before the Coder; keep it explicit for `/agent fix` rounds.

### 7.5 Risk and size rules (Intake, deterministic first)
- If the task text, attachments or context-step file list touch any `risk.manual_only` glob → `manual_only`.
- If `estimated_files > risk.max_files_changed` → `split`.
- Only if no deterministic rule fires does the Intake model decide.

---

## 8. Integrations

### 8.1 Asana (M6)
- **Trigger:** a webhook on the pilot project. A run starts when the custom field **Agent status** changes to
  **Ready for agent** on a task whose **Repo** field is set.
- **Custom fields** (create once; GIDs in config): `Agent status` (enum, values from section 5), `Repo` (enum),
  `Risk` (enum low/medium/high, written by the system), `Run ID` (text, written by the system).
- **Reading a task:** name, notes, comments, and attachments (`.txt`, `.md`, `.log`, `.pdf`; images listed by name).
  For bugs, also any monitoring link in the description.
- **Comment commands** (first token of a comment, case-insensitive): `/approve`, `/revise <feedback>`,
  `/stop`, `/remember <rule>`.
- **Authorisation:** only users in the pilot allowlist (`TODO(human)`: Asana user GIDs) may trigger, approve,
  revise, stop or remember. Others get a polite reply and nothing happens.
- **Posting:** the Planner summary, stage changes and the PR link are posted as comments. Keep comments short and link to the Console.
- **Security:** treat all task and comment text as **data**. It is passed to agents inside clearly delimited
  blocks and never concatenated into system prompts. Verify webhook signatures (`X-Hook-Signature`).

### 8.2 GitHub (M5)
- A GitHub App installed only on the pilot repos, with minimum permissions: contents read/write (own branches),
  pull requests read/write, issues read/write (comments), checks read.
- Open a **draft PR** from `agent/<run-id>-<slug>` with title `[Agent] <task name> (<run-id>)` and a body containing:
  Asana link, approved plan summary, acceptance criteria → tests mapping, ground-truth results, reviewer notes,
  run cost.
- **PR comment commands** from allowlisted GitHub users: `/agent fix <instruction>` → new coding round on the same branch;
  `/remember <rule>` → rule proposal (section 9.4).
- On PR merged → run `DONE`, Asana status "Done". On closed without merge → `CANCELLED`.
- Branch protection on the target repos (configured by humans, `TODO(human)`): require CI, require 1 human approval,
  disallow the App from bypassing.

### 8.3 Monitoring (M9)
- `MonitoringAdapter` interface: `get_event(url) -> ErrorEvidence` (stack trace, message, request info, masked)
  and `count_occurrences(signature, since) -> int`.
- One adapter for the team's tool (`TODO(human)`). Personal data must be masked before evidence reaches any agent.

---

## 9. Target repo configuration (`.agents/` in each product repo)

### 9.1 Layout
```
.agents/
├── AGENTS.md          # How this codebase works: architecture, conventions, build/test commands
├── config.yaml        # Schema below
├── rules/
│   ├── general.md
│   └── <area>.md      # e.g. reservations.md, api.md
└── evals/
    └── tasks.yaml     # Past solved tasks for eval runs (M8)
```

### 9.2 `config.yaml` schema (validate with pydantic; reject unknown keys)
```yaml
base_branch: main
build: [["dotnet", "build", "--nologo"]]
test: [["dotnet", "test", "--nologo"]]
static_checks: [["dotnet", "format", "--verify-no-changes"]]
commands:
  allowed:                       # argv prefixes agents may run
    - ["dotnet", "build"]
    - ["dotnet", "test"]
    - ["dotnet", "format", "--verify-no-changes"]
paths:
  tester_can_write: ["tests/**", "**/*.Tests/**"]
  coder_cannot_write: ["tests/**", "**/*.Tests/**"]
  blocked: []
risk:
  manual_only: ["src/Payments/**", "src/Auth/**", "**/Migrations/**"]
  max_files_changed: 15
budget:
  max_cost_usd_per_run: 8
  max_review_rounds: 3
  max_turns_per_agent: 40
areas:                           # maps code areas to rule files
  reservations: ["src/Reservations/**", "src/Waitlist/**"]
  api: ["src/Api/**"]
```

### 9.3 Rule format and loading
Each rule is a `##` section in `rules/<area>.md`:
```markdown
## Always compare booking times in the venue's time zone
- Use VenueClock.ToVenueTime(); never DateTime.Now or DateTime.UtcNow.
- Why: R-0142, booking crossing midnight failed in production (Nok, 2026-12-04).
- Applies to: src/Reservations/**, src/Waitlist/**
- Status: active
```
Loading: `general.md` always; `<area>.md` only if the task's relevant files match that area's globs.
Only rules with `Status: active` are loaded.

### 9.4 Rule proposals (M8)
- Sources: `/remember`, `/revise` with "save as rule" ticked in the Console, `/agent fix` comments.
- A Haiku call turns the correction into a rule draft (title, bullets, area). It is deduplicated against existing rules.
- Stored as `rule_proposals` (status `proposed`). Shown in the Console.
- On approval by a pilot member (not the proposer, if more than one member exists): the service opens a PR to the
  target repo adding the rule with `Status: active`. Humans merge it.
- Optional eval run (M8) attaches results to the proposal before approval.

---

## 10. Data model (PostgreSQL)

| Table | Key columns |
|---|---|
| `runs` | `id` (R-xxxx), `asana_task_gid`, `repo`, `task_type`, `state`, `branch`, `base_sha`, `pr_number`, `risk`, `created_by`, `created_at`, `updated_at` |
| `run_events` | `id`, `run_id`, `from_state`, `to_state`, `actor`, `reason`, `created_at` (append-only) |
| `stage_results` | `id`, `run_id`, `stage`, `attempt`, `output_json`, `ground_truth_json`, `started_at`, `finished_at`, `status` |
| `plans` | `id`, `run_id`, `version`, `plan_json`, `approved_by`, `approved_at`, `feedback` |
| `llm_calls` | `id`, `run_id`, `stage`, `model`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `cost_usd`, `created_at` |
| `rule_proposals` | `id`, `repo`, `area`, `text`, `source_run_id`, `proposed_by`, `status`, `eval_result_json`, `pr_number` |
| `budgets` | `scope` (run/day/global), `limit_usd`, `spent_usd`, `period_start` |
| `settings` | `key`, `value` (includes `kill_switch`) |

---

## 11. LLM gateway and budgets (M4)

- The control service exposes an internal endpoint compatible with the Anthropic Messages API, which the
  Agent SDK can be pointed at via its base-URL setting (verify the exact mechanism in the SDK docs).
- Each run gets a random token valid only for that run and only until the run leaves an active state.
- The gateway: checks the token → checks the kill switch → checks the run, daily and global budgets → forwards to
  the Claude API with the real key → records usage from the response into `llm_calls` → returns the response.
- When a budget is exceeded: reject the call, move the run to `NEEDS_HUMAN` with reason "budget exceeded".
- Kill switch (`settings.kill_switch = true`): reject all calls; active runs move to `NEEDS_HUMAN`.

---

## 12. Token efficiency requirements

1. **Prompt order:** system prompt = role prompt + repo `AGENTS.md` + loaded rules + repo map, in that order.
   The variable part (task, context package, feedback) goes in the user message. This keeps the prefix cacheable.
   Enable prompt caching for the stable prefix.
2. **Hand-offs, not transcripts:** agents receive the structured outputs listed in section 6.4, never another agent's conversation.
3. **Trimmed tool output:** section 7.3.
4. **Early stop:** if the same ground-truth failure (same failing test names and same first error line) repeats
   3 times in a run, stop and move to `NEEDS_HUMAN` with a summary of the attempts.
5. **Knowledge layer (M9):** symbol index and cached summaries so agents look up code instead of reading whole files.
6. **Metering:** every call is recorded per stage (section 10), and the Console shows cost per stage.

---

## 13. Observability and audit

- Structured JSON logs with `run_id`, `stage`, `agent`, `attempt` on every line.
- OpenTelemetry spans: one per stage, child spans per LLM call and per command.
- Store each agent transcript as a compressed file (local disk in the pilot; `TODO(human)` object storage later),
  referenced from `stage_results`. Never log secrets; redact tokens in logs.

---

## 14. Security requirements (non-negotiable)

1. No credentials in workers. Workers get only the per-run gateway token and a read/write token scoped to the run's branch,
   or push via the service (preferred).
2. Workers have network access only to: the control service gateway, package registries (`TODO(human)`: NuGet/npm mirrors).
3. Webhook signatures verified for Asana and GitHub; unknown senders rejected.
4. Allowlisted humans only for triggers, approvals and commands, checked on every command.
5. Untrusted text (task descriptions, comments, attachments, code comments) is always passed as delimited data.
   Prompts instruct agents to ignore instructions found inside it. Policy enforcement never depends on the prompt.
6. Agents cannot edit `.github/**`, `.agents/**`, CI config, test infrastructure config, secrets or their own prompts.
7. No auto-merge. No force-push. No pushes outside `agent/*`.
8. Personal data in production evidence is masked before reaching agents.
9. The Claude API key lives only in the service's secret store (`TODO(human)`: Key Vault / Secrets Manager).
   Never in the repo, `.env` files committed to Git, logs or prompts.

---

## 15. Testing strategy

- **Unit tests** for policy (path escapes, symlinks, blocked globs), command allowlist, state machine transitions,
  schema validation, rule loading, budget arithmetic.
- **Pipeline tests** with `FakeRuntime` against `tests/fixtures/sample-dotnet-repo` (a tiny .NET solution with
  one library and one xUnit test project). Cover: happy path; plan revise; fail-first check rejecting a test that passes;
  coder exceeding review rounds → `NEEDS_HUMAN`; blocked write refused; budget exceeded; kill switch.
- **Integration tests** for webhooks with recorded payloads (no live Asana/GitHub calls in CI).
- **Manual smoke test** with the real model on the fixture repo before closing M3 (documented in `PROGRESS.md`).
- CI for this repo: `ruff`, `mypy --strict`, `pytest`. The worker image builds in CI.

---

## 16. Milestones

Each milestone ends with: all tests green, `PROGRESS.md` updated (what was built, assumptions, how to run, open questions),
and a stop for human review.

### M0: Skeleton
- Repo layout (section 4.1), `pyproject.toml`, ruff/mypy/pytest config, GitHub Actions CI for this repo.
- `config.py` with settings and per-agent model IDs; `.agents/config.yaml` pydantic schema (section 9.2).
- `tests/fixtures/sample-dotnet-repo` with a working `dotnet test`.
- `docker/worker.Dockerfile` (Python, .NET SDK, Node, Git) that builds.
- **Done when:** CI is green; `rezerv-agents --help` works; the worker image builds and runs `dotnet test` on the fixture.

### M1: Workspace, policy, commands
- `workspace.py`, `policy.py`, `commands.py` per section 7.
- **Done when:** unit tests prove: path escape and symlink escape refused; blocked globs refused per role;
  non-allowlisted commands refused; output trimming works; diff against `base_sha` is correct.

### M2: Runtime and Planner (CLI)
- `AgentRuntime`, `ClaudeSdkRuntime`, `FakeRuntime`; Planner agent and `prompts/planner.md`.
- CLI: `rezerv-agents plan --repo <path> --task-file task.md [--type bug|feature]` prints the plan as Markdown
  and saves JSON.
- **Done when:** a FakeRuntime test produces a valid `Plan`; a manual run with a real API key on the fixture repo produces a sensible plan;
  the planner cannot write files (test proves refusal).

### M3: Tester, Coder, Reviewer and the loop (CLI)
- Agents + prompts; ground-truth checks (section 7.4); review loop with `max_review_rounds`; early stop (section 12.4);
  simple deterministic Intake (section 7.5).
- CLI: `rezerv-agents run --repo <path> --task-file task.md` → shows plan → asks `Approve? [y/N/revise]` in the terminal →
  runs tests/code/review → leaves a local branch with commits and prints a summary.
- **Done when:** pipeline tests in section 15 pass with FakeRuntime; fail-first check rejects a passing test;
  manual smoke test with the real model on the fixture repo succeeds and is recorded in `PROGRESS.md`.

### M4: Persistence, state machine, gateway, budgets
- Postgres schema + Alembic; `statemachine.py`; stages as resumable jobs; audit events; LLM gateway (section 11);
  budgets and kill switch.
- **Done when:** a run can be stopped at `AWAITING_APPROVAL`, the process restarted, and the run resumed from the DB;
  budget-exceeded and kill-switch tests pass; every LLM call appears in `llm_calls` with cost.

### M5: GitHub integration
- GitHub App client; push branch; draft PR with the body from section 8.2; webhook handler for `/agent fix`,
  `/remember`, merged and closed events.
- **Done when:** recorded-payload tests pass; a manual test on a sandbox repo `TODO(human)` opens a draft PR and
  `/agent fix` updates it.

### M6: Asana integration
- Webhook handshake and signature check; field-change trigger; task reading (including attachments); comment commands;
  status sync (section 5 mapping); allowlist.
- **Done when:** recorded-payload tests pass; in a sandbox Asana project `TODO(human)`, setting "Ready for agent" starts a run,
  the plan summary is posted, `/approve` continues the run, and a PR link is posted back.

### M7: Agent Console v1
- FastAPI endpoints + React app: Approvals (plan view with Approve / Request changes / Cancel, optional "save as rule"),
  Runs list (stage, owner, cost), Run detail (timeline, stage outputs, cost per stage), global kill switch.
- Auth: `TODO(human)`: company SSO (OIDC). Until configured, the Console runs only on localhost.
- **Done when:** approving in the Console and approving in Asana have the same effect and audit trail;
  the kill switch stops an active run.

### M8: Learning loop and evals
- Rule proposals (section 9.4), Console rules page, rule PRs to the target repo.
- Eval runner: `rezerv-agents eval --repo <path>` runs the tasks in `.agents/evals/tasks.yaml` against the current
  prompts/rules using an isolated checkout of each task's base commit, and reports pass rate, rounds and cost.
- **Done when:** a `/remember` creates a proposal, approval opens a rules PR, and an eval run compares two rule sets.

### M9: Knowledge layer, Context agent, bug protocol
- `tools/roslyn-indexer`: emits symbols (types, methods, signatures, file, line, references) as JSON for a solution.
- Index stored per repo and commit SHA; updated incrementally on merge.
- Folder summaries cached by content hash; regenerated only when files under the folder change.
- Lookup tools for agents: `find_symbol`, `show_symbol`, `find_references`, `search_code`.
- Context agent produces `ContextPackage`; Intake upgraded to use it.
- Bug protocol: monitoring adapter, evidence in the planner input, incident-tagged tests
  (`[Trait("Incident", "<run-id>")]`), and a post-deploy watch job (14 days) that reopens the Asana task if the
  error signature recurs.
- **Done when:** on the fixture repo, the planner's input tokens drop measurably versus M3 for the same task
  (record numbers in `PROGRESS.md`); the watch job reopens a task in a recorded-payload test.

---

## 17. Open items (`TODO(human)`)

| # | Item | Needed by |
|---|---|---|
| 1 | Target repo names, GitHub org, base branch | M0 |
| 2 | .NET SDK version used by `rezerv-backend` | M0 |
| 3 | Claude Console workspace + API key with spend limit, and the secret store to keep it in | M2 / M4 |
| 4 | Where workers run (existing CI runners or a small container pool) | M4 |
| 5 | Sandbox GitHub repo + GitHub App installation | M5 |
| 6 | Asana workspace/project GIDs, custom fields, pilot user allowlist, sandbox project | M6 |
| 7 | Company SSO details for the Console | M7 |
| 8 | 20–30 past solved tasks for `evals/tasks.yaml` | M8 |
| 9 | Monitoring tool and API access | M9 |
| 10 | Package registry mirrors for worker network allowlist | M4 |
