# PROGRESS.md

Status of the build, one milestone at a time (`BUILD_SPEC.md` section 16).

| Milestone | Status |
|---|---|
| M0: Skeleton | **Done, merged** (PR #1, 2026-12-07; CI green on `main`) |
| M1: Workspace, policy, commands | **Done, merged** (PR #3, 2026-12-07) |
| M2: Runtime and Planner (CLI) | **Done, merged** (PR #4, 2026-12-07; real-model smoke test passed) |
| M3: Tester, Coder, Reviewer and the loop (CLI) | **Done, merged** (PR #5, 2026-12-07; real-model smoke test passed) |
| M4a: Persistence, state machine, resumable jobs | **Done, merged** (PR #6, 2026-12-07; real-model smoke test passed) |
| M4b: Gateway, budgets, kill switch, worker isolation | **Done, merged** (PR #7, 2026-12-07) |
| M5: GitHub integration | **Done, merged** (PR #8, 2026-12-07); sandbox test needs the GitHub App (`TODO(human)`) |
| M6: Asana integration | **Done, merged** (PR #9, 2026-12-08); sandbox test needs the Asana setup (`TODO(human)`) |
| M7: Agent Console v1 | **Done, merged** (PR #10, 2026-12-08); SSO is `TODO(human)`, so localhost only |
| M8a: Rule proposals, Console rules page, rules PRs | **Done, merged** (PR #11, 2026-12-08) |
| M8b: Eval runner | **Done, merged** (PR #12, 2026-12-08); real eval tasks are `TODO(human)` |
| M9a: Knowledge layer, Context agent | **Done, merged** (PR #13, 2026-12-08); token measurement needs a real-model run |
| M9b: Bug protocol (monitoring, watch job) | Deferred by the pilot owner (needs the monitoring tool, §17 item 9) |
| H1: Hardening from the 2026-12-08 review | **Done, merged** (PR #14, 2026-12-08) |
| U1: Console layout | **Done, merged** (PR #15, 2026-12-08) |
| H2a: Approval tied to the plan version | **Done, merged** (PR #17, 2026-12-08) |
| Fix: requested changes shown above a revised plan | **Built; awaiting human review** (branch `fix-revision-feedback`) |

---

## Fix: requested changes shown above a revised plan (2026-12-09)

The Approvals card has a "Changes requested for this version" box, added in U1, but it never appeared. The
feedback is saved on the plan it was given on (v1), and the queue sends only the newest plan (v2), whose own
feedback is empty while it waits. Found while recording the Request changes scene for the walkthrough video.
The run detail page was not affected ("Feedback on v1: ...").

- `GET /approvals`: each item now has `requested_changes`, the feedback saved on the previous version
  (`null` for a first plan).
- The Console card shows that above the plan, instead of the waiting plan's own (empty) feedback.
- Tests: an API test (revise to v2, the item carries v1's feedback) and two component tests. All three
  failed before the fix.

---

## H2a: Approval tied to the plan version (2026-12-08)

The follow-up review (`docs/reviews/2026-12-08-follow-up.md`, P1 "Bind approval to the plan the engineer
reviewed") found that approving sent only the run ID, and the store approved whichever plan was newest. If a
revision had produced v2 meanwhile, an engineer still looking at v1 would approve v2 without reading it. This
is the first of the review's fixes; the others are listed under Open questions.

### What was built
- **Store** (`RunStore.decide`): takes the `plan_version` the person was shown, checked under the run lock.
  - A different version: `StalePlanError`, and nothing is recorded (no approval, no event, no Tester job).
  - No version: accepted for approve only while the run has a single plan (v1).
  - Revise with an older version is refused the same way. Stop always works.
- **Console**: Approve plan and Request changes send the version on screen; the API requires it (422
  without it, 409 if a newer plan exists). After a 409 the queue reloads so the new plan shows. If a refresh
  replaces the plan while it is open, the card says "This plan changed to v2 while you had it open".
  Request changes is disabled when there is no plan.
- **Request changes with "save as rule"**: the revision and the rule proposal are saved in one transaction
  (`RunStore.revise_with_rule`); before, the revision was committed first and a failure lost the proposal.
- **Asana**: `/approve v2` names the version; the plan comment now says "/approve v1 to start...". An old
  version, or a bare `/approve` after a revision, gets a reply saying which version to read; nothing happens.
- **Terminal** (`run`, `resume`): sends the version it printed. If the plan was revised meanwhile, it
  prints why and shows the new plan.
- **CLI**: `approve` and `revise` take `--plan-version N`; `show` prints the command with the version.
- README: the Status section said M9a was in review; it now says M0–M9a, H1 and U1 are merged.

### How to run it
```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src/
uv run pytest                                   # Docker required for the database tests
cd console && npm ci && npm run typecheck && npm test && npm run build
```

### Assumptions
- Stopping a run does not check the version: stopping is always safe.
- A bare `/approve` (and `rezerv-agents approve` without `--plan-version`) still works while there is only
  v1, so the common case stays one word. Once a plan has been revised, the version must be named.
- `/approve v2 looks good` is read as version 2; `/approve looks good` names no version.

### Open questions (rest of the follow-up review, not started)
- **Before a real repository:** run builds, tests and the agent worker in an isolated container (review P1).
  Needs a decision on Docker or a VM, and on which package servers builds may reach (`TODO(human)`).
- Later: pin `.agents/` config to the run's base commit; one bounded file-read path for all tools; generated
  summaries as data; Planner "needs evidence" outcome; per-criterion review; data minimisation and retention
  (needs a policy); readiness checks, job leases, pinning CI actions and images; test markers.

---

## U1: Console layout (2026-12-08)

The Console was rebuilt to the layout the pilot owner supplied: a dark green sidebar, and Approvals as a review
queue beside the selected plan. Front end only (`console/src`); no API or Python changes, and no new
dependencies (icons are inline SVG).

### What was built
- **App shell** (`App.tsx`, `styles.css`), used by every page:
  - a sidebar with the Rezerv mark, Approvals (with a live count of waiting plans), Runs and Rules;
  - "Local console" at the bottom (shows who you act as), and the kill switch;
  - a page header on every page: large title, subtitle, **Refresh**, "Updated … ago", and a visible warning
    when a refresh fails (before, old data stayed on screen with only a small error).
- **Approvals** (`Approvals.tsx`):
  - left: the review queue (ID, title, repo, status), the selected run highlighted;
  - right: ID, plan version and risk badges, "Open Asana task", title, summary, numbered plan steps,
    acceptance criteria, then **Approve plan**, **Request changes** and **Cancel run**;
  - the selected run is in the address (`#/approvals/R-0042`), so it can be linked and survives a reload;
  - after a decision the page says what happened and reloads the queue;
  - **one change from the mockup, as agreed:** Risks stay visible below the acceptance criteria, and root
    cause, files, similar patterns and out of scope are in a "More plan details" section;
  - feedback that produced a revised plan is shown above it.
- **Kill switch** (`KillSwitch.tsx`) now refreshes every 10 seconds, so a change made from the CLI or by another
  operator shows up. Turning it on still needs a second confirmation.
- **Runs, run detail and Rules** use the new shell and header. Their content is unchanged; wide tables scroll
  sideways instead of widening the page.
- **Small screens** (under 900 px): the sidebar becomes a top bar and the queue sits above the plan. Long code
  names in plans wrap.
- **Accessibility:** visible keyboard focus everywhere, a "Skip to content" link, the current page marked for
  screen readers, and decisions announced in a status region.

### How to run it
```bash
cd console && npm ci && npm run typecheck && npm test && npm run build
uv run rezerv-agents console           # then open http://127.0.0.1:8790/
```
All checks pass: Console typecheck, 31 component tests (13 new), production build; ruff, `ruff format
--check`, mypy --strict, pytest (1,222 tests after merging H1, with Docker required).

### Visual check
- Screenshots in headless Chrome at desktop width and at 600 px, of Approvals, Runs, run detail and Rules,
  against the local database. The Chrome extension was not connected, so I could not click through by hand.
- The data: two plans waiting for approval, seeded in the local dev database with no model calls (one
  using R-0005's real plan). Afterwards they were stopped (`R-0006` and `R-0007`, now CANCELLED).
- Fixed from the screenshots: long code names in plan steps could widen the page on narrow screens, and the
  Rules header was indented.

### Assumptions
- The queue, count and plan come from one shared poll of `/approvals`, so they cannot disagree.
- The mockup's font is not bundled. The Console uses "Avenir Next" where available (macOS), then the system
  font, so it looks slightly different on Windows and Linux.
- Approve, request changes and cancel call the same endpoints as before; only their labels and layout changed
  ("Approve" is now "Approve plan").

---

## H1: Hardening from the 2026-12-08 review (2026-12-08)

An outside review of the repository (`docs/reviews/2026-12-08.md`, moved there from `review.md`) found two
P1, four P2 and two P3 issues. Every finding was checked against the code and confirmed. H1 fixes all of them
except the test-layout note (P3), and each fix starts with a test that failed on the old code.

### What was built, finding by finding

| Finding | Fix | Commit |
|---|---|---|
| **P1** Webhook bodies were read in full before the size check (chunked uploads, or a false `Content-Length`) | `api/limits.py: read_body_limited` stops reading as soon as the limit is passed: 413 when too large, 400 for a malformed `Content-Length`. Used by both webhooks and the gateway (new `gateway.max_request_bytes`, 32 MB) | `d2d563c` |
| **P1** Budgets were checked before a call but charged after it, so a call (or several at once) could go past the limit | Each call **reserves its worst-case cost** before it is sent, under one advisory lock, counting recorded calls **and** the reservations of calls in flight. If that doesn't fit the run, daily or monthly budget, the call is refused. The reservation is released in the transaction that records the call, and also on upstream errors, an unreachable upstream, and broken streams. New table `gateway_reservations` (migration 0008) | `259f160` |
| **P2** Asana comments linked to `/runs/<id>`, which is the JSON API, not the Console page | `console_links.console_run_url` builds `<console_url>/#/runs/<id>` | `67000b5` |
| **P2** Events after the first 1,000 of an Asana delivery were dropped, yet Asana got a 200 | All events are stored in one transaction, inserted 1,000 rows at a time. Entries that are not objects are counted and logged | `e53baac` |
| **P2** Two triggers at once (webhook plus poller) could start two runs for one task | `create_run` checks for an active run of the task under the lock that already numbers runs, and raises `TaskBusyError` | `6470617` |
| **P2** `/agent fix` was committed before its rule proposal; a failure in between made GitHub redeliver, the redelivery was refused and the proposal lost | `request_fix` saves the fix and its proposal in one transaction. A **source key** (GitHub comment ID or Asana story GID) makes a retried `/agent fix` or `/remember` return what was already saved. New column `rule_proposals.source_key`, unique (migration 0009) | `a3717a2` |
| **P3** The CLI and the Console's Host guard disagreed on what is loopback (`127.0.0.2` started, then got 421 on every request) | One parser, `hosts.is_loopback_host`, used by both. It also rejects malformed Host values the old guard let through (`127.0.0.1:port`, `[::1]x`) | `04bd33d` |
| **P3** `pytest tests/unit` without Docker quietly skips the database tests | Not changed in H1 (CI already fails closed with `REZERV_REQUIRE_DOCKER=1`) | — |

The README and `docs/SETUP.md` now explain that budgets are a hard cap and how the reservation works.

### How the worst case is estimated
- **Prompt:** one token per 3 bytes of request body (`gateway.reserve_bytes_per_token`). Each token is priced
  at the dearest input-side rate (plain input, or a 5-minute or 1-hour cache write), and at the long-prompt
  tier if the estimate is over that tier's threshold.
- **Answer:** `max_tokens` at the output rate. `/v1/messages` now requires a positive integer `max_tokens`
  (the API requires it anyway). `count_tokens` is free and reserves nothing.
- **Expiry:** a reservation stops counting after `gateway.reservation_ttl_seconds` (1 hour). Normally it is
  released when the call finishes; expiry only matters if the gateway dies mid-call.
- If a call still costs more than it reserved, the gateway logs a warning "llm call cost more than its
  reservation". For that, its prompt would have to average under 3 bytes per token.

### How to run it
```bash
uv run rezerv-agents db upgrade        # applies 0008 and 0009
uv run pytest tests/unit/test_gateway.py tests/unit/test_gateway_pricing.py tests/unit/test_request_limits.py
uv run pytest tests/unit/test_asana_webhooks.py tests/unit/test_asana_events.py tests/unit/test_github_webhooks.py
uv run pytest tests/unit/test_hosts.py tests/unit/test_console_api.py tests/unit/test_console_links.py
```
All checks pass: ruff, `ruff format --check`, mypy --strict (92 files), pytest (1,222 tests, with Docker
required). The Console UI did not change.

### Assumptions
- One advisory lock serialises every budget check, across all runs. At pilot scale this costs a few
  milliseconds per call.
- A released reservation is deleted, not marked. The call itself is kept in `llm_calls`.
- Two tests were changed on purpose:
  - `test_run_budget` used to assert that the last call "may go over by this call". That is the old behaviour
    this fix removes.
- The GitHub test helper `comment_payload` now gives each comment its own ID, as GitHub does. Before, every
  comment shared one ID, which the new idempotency rightly treated as the same command.

### Capping the agents' output tokens
- **Problem:** the Claude CLI asks for `max_tokens: 128000` on every call, so each call would reserve about
  $1.28 (Sonnet) or $2.56 (Opus) of output alone. With the $8 run budget, an Opus stage would be refused after
  about $4–5 of real spending.
- **Fix:** the worker now sets `CLAUDE_CODE_MAX_OUTPUT_TOKENS` (new setting
  `gateway.worker_max_output_tokens`, default 32,000, allowed 1,024–128,000). Checked against the current
  Claude Code docs (https://code.claude.com/docs/en/env-vars, 2026-12-08):
  - the variable sets "the maximum number of output tokens for most requests";
  - thinking is capped one token below that limit, so the cap covers thinking too;
  - the SDK's `env` is merged on top of the environment, and our worker builds that environment from scratch,
    so the value reaches the CLI.
- **Tests:** the real-CLI integration test now checks that every Messages call asks for at most 32,000 output
  tokens, and runs again with its original $1 run limit. Two more tests cover the setting and its bounds.
- **Real-model run: PASSED (2026-12-08, run R-0005).** `plan`, `approve`, `resume` on `var/sample-repo` with
  `tests/fixtures/tasks/midnight-bug.md` and the $8 run budget unchanged.
  - The run ended **DONE** for **$0.2473**: context $0.0020, planning $0.0977, testing $0.0409, coding
    $0.0320, reviewing $0.0744, summaries $0.0004. The Reviewer approved and 7/7 tests pass.
  - 16 model calls. The largest reservation was **$0.71** (Opus), against **$0.05** of real cost for the
    dearest call. No call cost more than it reserved, nothing was refused, and no reservations were left
    over.
  - So with the cap, an Opus stage is refused only when less than about $0.71 of the $8 is left.

### Open questions
- None from this change. The cap can be raised in config if a stage ever needs longer answers.
- **Health checks, metrics, pinning GitHub Actions and Docker images, and UI improvements** were left for the
  next step, as agreed.

---

## M9a: Knowledge layer and Context agent (2026-12-08)

M9 is split in two (agreed in the plan):
- **M9a** (this branch): the symbol index, folder summaries, lookup tools, the Context agent and the Intake
  upgrade.
- **M9b** (next): the bug protocol, which is the monitoring adapter, error evidence for the Planner,
  incident-tagged tests and the 14-day watch job. It needs the monitoring tool (`TODO(human)`, §17 item 9).

### What was built
- **`tools/roslyn-indexer`**: a small .NET 8 console app using `Microsoft.CodeAnalysis.CSharp` 4.14.0 (the one
  new dependency, approved).
  - It parses every `.cs` file in the repo into one Roslyn compilation. The .NET runtime is the only
    reference, and the SDK's implicit usings are added.
  - It writes JSON: types and members, with signature, file, start/end line and first doc-summary line, plus
    every place each one is referenced in the repo.
  - It never loads the target's projects, restores its packages or runs its code. Calls into outside packages
    are not resolved.
  - `bin`, `obj`, `.git`, `TestResults` and symlinks are skipped. Files over 1 MB and more than 20,000 files
    are not read.
  - On the fixture it indexes 30 files and 110 symbols in under a second.
- **`knowledge/index.py`**: the index models with strict validation (format version, hashes, kinds) and a size
  cap.
- **`knowledge/indexer.py`** runs the indexer:
  - it builds the indexer once into `var/tools/roslyn-indexer` (and again when its sources change);
  - it runs it as an argv list, with a timeout and only the allowlisted environment variables, so no
    credentials;
  - one index is cached per repo and commit SHA in `var/knowledge/<repo>/<sha>.json`.
- **Incremental updates:** for a new commit, the newest cached index is reused if no `.cs` file changed;
  otherwise the repo is parsed again.
  - **This differs from the spec as agreed:** there is no per-file update, because Roslyn needs the whole
    compilation to resolve references, and a full parse takes seconds.
  - The index is built when the next run needs it, not on the merge webhook. The result is the same, and no
    extra clone is needed.
- **The run's copy of the index:** a run gets a copy at `.git/rezerv-knowledge/index.json` inside its
  workspace.
  - It is never in a diff or commit, and the worker needs no new plumbing.
  - `.git/**` is always blocked, so agents can neither read nor change it directly.
- **Lookup tools** (`runtime/tools.py`): `find_symbol`, `show_symbol` (just that member, with its doc comment)
  and `find_references` (`path:line: code`).
  - They are offered to every role that reads code (Context, Planner, Tester, Coder, Reviewer), and only when
    the workspace has an index.
  - Symbols and references in blocked files never show.
  - `show_symbol` reads through the same read policy as `read_file`.
  - It warns when the file changed since indexing, for example after the Coder's edits.
- **Folder summaries** (`knowledge/summaries.py`, `prompts/folder_summary.md`, table `folder_summaries`,
  migration 0007):
  - one or two sentences per code folder, written by the context model (Haiku) from the folder's signatures
    and doc summaries, not whole files, 15 folders per call;
  - cached by a hash of the folder's own files, so only changed folders are summarised again;
  - billed to the run that first needs them, at most 60 new summaries per run, and $0.10 per call.
- **Context agent** (`agents/context.py`, `prompts/context.md`): Haiku, with read, search and lookup tools,
  capped at $0.50 per run.
  - It gets the repo overview (folder summaries) in its system prompt and returns a `ContextPackage`
    (§6.3).
  - Every relevant file must exist and be readable; otherwise the runtime retries once with the error.
  - The **service** fills `rules` (rules for the areas of the task and of the relevant files) and
    `similar_past_runs` (earlier runs on the repo whose approved plan touched the same files). The model
    can't fill them; it is told to leave them empty and retried if it doesn't.
- **Pipeline**: a new `context` job between Intake and Planning (`CONTEXT` state). It records three stages:
  `index`, `summaries` (one per call) and `context` (the package, plus the overview for the Planner).
  - If the index can't be built (no .NET SDK, indexer error), the run goes on to planning without context,
    as before M9.
  - `Services.knowledge = None` turns the stage off. `knowledge.enabled: false` does the same in
    `run`/`serve`.
- **Intake upgrade** (`assess_context`): the manual-only rule runs on the package's relevant files. A match
  stops the run (`NEEDS_HUMAN`) before the Planner is called. The file-count rule still waits for the plan,
  because relevant files are files to read.
- **Planner**:
  - its system prompt gets the folder overview instead of the full file list; folders with relevant files
    also list their files;
  - the package goes into its input in a `<context_package>` block, marked as hints from a cheaper model;
  - it loads the rules for the relevant files' areas too;
  - `prompts/planner.md` tells it to prefer the lookup tools.

  A revised plan reuses the same package.
- **`rezerv-agents index --repo <path>`** builds or reuses the index for the checked-out commit and prints
  counts.
- **`rezerv-agents show`** now prints input tokens per stage (uncached, cache reads and cache writes), for
  the comparison below.
- **Bigger fixture:** `tests/fixtures/sample-dotnet-repo` grew from 2 to 30 `.cs` files (venues, pricing,
  guests, notifications, payments, a booking service; 14 tests), so the overview and lookups have something
  to work on.
  - `ReservationWindow` is unchanged, so the midnight-bug task still works.
  - New areas: `venues` and `pricing`.
  - `**/Payments/**` is now `manual_only`.

### How to run
```bash
uv run rezerv-agents db upgrade                      # migration 0007 (folder_summaries)
uv run rezerv-agents index --repo ../rezerv-backend  # build the index once (needs the .NET SDK); prints counts
# runs and serve use the context stage automatically; to turn it off:
REZERV_KNOWLEDGE__ENABLED=false uv run rezerv-agents serve
```

### "Done when" part 1 (token drop): needs a real-model run (`TODO(human)`)
The milestone is done when the Planner's input tokens drop measurably compared with M3 on the same task. I
could not measure this, because this session has no API key. **I also checked the plan's idea of a
deterministic "smaller prompt" test, and it would be false:**
- on the fixture, the Planner's starting prompt is about 2,000 characters **longer** with the knowledge layer
  (9,166 vs 7,157), because the folder overview and the package outweigh a 45-line file list;
- any saving has to come from the Planner exploring less (fewer `list_files`/`read_file` turns, each of which
  re-sends the conversation). Only a real run shows that.

To measure, after `db upgrade` and with your key exported:
```bash
rm -rf var/sample-repo && mkdir -p var
rsync -a --exclude bin --exclude obj tests/fixtures/sample-dotnet-repo/ var/sample-repo/
(cd var/sample-repo && git init -q -b main && git add -A && git -c user.name=dev -c user.email=dev@localhost commit -qm init)
TASK=tests/fixtures/tasks/midnight-bug.md
REZERV_KNOWLEDGE__ENABLED=false uv run rezerv-agents plan --repo var/sample-repo --task-file $TASK --type bug
uv run rezerv-agents plan --repo var/sample-repo --task-file $TASK --type bug
uv run rezerv-agents show R-xxxx   # compare "planning: … input tokens" (and context + summaries cost)
```
Both runs stop at the plan. The cost should be a few tens of cents; M4a's planning stage cost $0.08. The
fixture is still small, so a clear drop may only show on `rezerv-backend`. Running it there once (two `plan`
runs on the same task, without approving) is the real test.

### Tests (1132 Python, all passing; no network, no Claude)
- `test_knowledge.py`:
  - index validation and refusals (version, unknown keys, bad hashes and lines, size cap);
  - `install_index` needs `.git`, and a symlinked index is ignored;
  - repo keys are safe, and the fingerprint matches the indexer's skip rules;
  - indexer cache: reuse, reuse across commits when no `.cs` file changed, rebuild otherwise, refusal of
    non-SHA cache names, no credentials in the indexer's environment;
  - lookups and ranking;
  - every tool: output, ambiguity, the stale-file warning, blocked files never shown, no index, argument
    limits;
  - agents can't read or write the index;
  - the CLI factory.
- `test_knowledge_summaries.py`:
  - folders, hashes, a blocked folder left out, outlines without code bodies, delimited input;
  - cached once, only changed folders summarised again, batches, the per-run cap, no budget means no calls;
  - answers for the wrong folders and too-long summaries are refused;
  - the overview (focus, truncation, blocked folders) and the DB store (no overwrite, per repo).
- `test_context_stage.py` (pipeline with FakeRuntime and the recorded index):
  - the Planner gets the overview, package and lookup tools;
  - summaries are reused and past runs found on a second run;
  - a Payments file stops the run before planning;
  - no index means planning as before;
  - a package naming a missing file is retried;
  - the model can't fill rules or past runs;
  - a revised plan reuses the package;
  - the Context agent's cost cap applies.
- `tests/integration/test_roslyn_indexer.py` (skipped without the .NET SDK):
  - the real indexer's output equals the recorded `tests/fixtures/knowledge/sample-index.json`. If this fails
    after a fixture change, re-record it with `rezerv-agents index` and copy the file;
  - caching and re-indexing after a rename;
  - a pipeline run with the real index and summaries table;
  - the `index` command.
- Updated:
  - the dotnet integration tests' expected test counts (the fixture has 14 tests now);
  - the CLI tests that script the pre-M9 flow pass `knowledge_factory=lambda s, e: None`;
  - `show`'s expected output.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (87 files) and pytest (1132, none skipped; dotnet installed)
  all pass. `dotnet format --verify-no-changes` is clean on the indexer and the fixture.
- `rezerv-agents index --repo tests/fixtures/sample-dotnet-repo`: 30 files, 110 symbols, 214 references.
- Migration 0007 matches the models (`test_db_schema`).
- Not done: a real-model run (above) and a run on `rezerv-backend`.

### Assumptions and decisions (please review)
- **The context stage is optional for correctness.** If the index fails, the run plans without context rather
  than failing.
- **Manual-only on relevant files stops the run.** A task that only needs to *read* payments code will stop
  too. I chose the safe side; say if you want a softer rule (for example, only a warning in the plan).
- **The index is built by the control service** (it needs the .NET SDK and NuGet access the first time),
  not in the worker.
- **The Tester, Coder and Reviewer get the lookup tools too.** After edits, line numbers can move; `show_symbol`
  says so when a file changed.
- **Summary and context costs count towards the run's budget**, under the `context` stage in `llm_calls`.

### Open questions
- M9b needs the monitoring tool and API access (§17 item 9): Application Insights, Sentry or something else?
- Should a run without an index warn in the Console or Asana (today it is only a failed `index` stage)?

---

## M8b: Eval runner (2026-12-08)

The second half of M8 (§12). An eval re-runs past solved tasks through the whole pipeline and reports the
pass rate, review rounds and cost, for one rule set or two side by side. This answers whether a rule change
helped.

### What was built
- **`evals/tasks.py`**: the `.agents/evals/tasks.yaml` format (below). It is validated strictly:
  - unknown keys are refused;
  - ids are unique and lower-case;
  - SHAs are hex, and `base` must differ from `fix`;
  - each task has exactly one of `description` or `task_file`;
  - `task_file` paths stay inside `.agents/evals/`;
  - at most 200 tasks.
- **`evals/sandbox.py`** builds a copy of the target repo for each task:
  1. it clones with `--no-checkout` and checks out the base branch at the task's `base` commit;
  2. it removes the remote, so nothing can be pushed;
  3. it replaces `.agents/` with **today's** setup (from the base branch or `--ref`) and `.agents/rules`
     with the rule set under test;
  4. it commits that as one `[eval]` commit. The commit is the run's base, so it never shows in the agents'
     diff.

  Git refs given on the command line are checked: no leading `-`, no `..`, and a safe character set.
- **`evals/grading.py`**: a task **passes** when all of these hold:
  1. the run reaches `DONE` (the Reviewer approved and the agents' own checks passed);
  2. on a separate copy of the agents' branch, with the fix commit's own test files added (the "hidden
     tests": files the fix changed that match `paths.tester_can_write`), the build and tests pass.

  Failures say why, for example "tests failed with the hidden tests: Foo_Bar", or "run ended NEEDS_HUMAN: …".
- **`evals/runner.py`**: `plan_eval` validates everything before anything is spent. `EvalRunner` then runs
  tasks **one at a time** (attempt → task → rule set):
  - plans are approved automatically by `eval:<eval-id>`;
  - each run is a normal run with `created_by = eval:<eval-id>`, so per-run, daily and monthly budgets and the
    kill switch all apply;
  - no new task starts once the eval has spent `--max-cost-usd` (default **$25**) or the kill switch is on.
    The report says the eval stopped early, and the exit code is 2.
- **`evals/report.py`** produces a terminal table:
  - per task, the pass/fail result for each rule set;
  - per rule set, the pass rate, average review rounds, cost and turns;
  - a comparison line ("pass rate a → b") and the tasks whose result changed.

  The full report goes to `var/evals/<eval-id>/report.json` (`Settings.evals_dir`).
- **`rezerv-agents eval`** (CLI) takes `--repo <path>` and these options:
  - `--rules <ref|dir>`: the rule set to use;
  - `--compare <ref|dir>`: a second rule set to run every task with;
  - `--proposal <id>`: compares the current rules with the current rules plus a drafted proposal's rule.
    The result is saved on the proposal (`eval_result_json`) and shown on the Console Rules page;
  - `--repeat N`, `--task <id>` (repeatable), `--ref`, `--max-cost-usd` and `--keep`.

  It needs a local clone (GitHub `owner/name` is refused) and a database (runs are stored).
- **Console**: the Runs list marks eval runs with an `eval` badge.
- `integrations/rules_repo.parse_config_text` is now public, so the eval can read `.agents/config.yaml` from
  any commit.

### tasks.yaml format
```yaml
tasks:
  - id: midnight-bookings          # lower-case, unique
    title: Bookings crossing midnight fail
    type: bug                      # bug | feature | chore
    description: |                 # or: task_file: tasks/midnight.md  (under .agents/evals/)
      Editing a reservation from 23:00 to 01:00 throws 'End must be after start'.
    base: 1a2b3c4                  # the commit before the fix (quote all-digit SHAs)
    fix: 5d6e7f8                   # the merged fix; its test files are the hidden tests
```

### How to run
```bash
# needs serve's settings: DATABASE_URL, the gateway (`rezerv-agents gateway`) and its budgets
uv run rezerv-agents eval --repo ../rezerv-backend                          # current rules
uv run rezerv-agents eval --repo ../rezerv-backend --compare origin/rules-x # two rule sets
uv run rezerv-agents eval --repo ../rezerv-backend --proposal 7 --repeat 2  # rule proposal 7
uv run rezerv-agents eval --help
```
Real evals call the real agents and cost money (not measured yet; each task costs about one normal run per rule
set and repeat). The $25 default cap and the budgets limit the spend.

### Tests (1078 Python + 18 UI, all passing; no network, no Claude)
- `test_eval_tasks.py`: the format, every refusal (bad ids, SHAs, duplicate ids, both or neither of
  description/task_file, `..` paths, unknown keys, too many tasks).
- `test_eval_sandbox.py`:
  - the source copy has the base commit's code, today's `.agents/` and the chosen rules, and no remote;
  - unsafe refs are refused;
  - rule sets load from a ref or a folder, and bad rule file names are refused;
  - the hidden tests come from the fix commit.
- `test_eval_runner.py` uses FakeRuntime and scripted checks:
  - **M8 "done when"**: an eval compares two rule sets, and the agents' system prompts show which rules
    each run had;
  - the `--proposal` comparison (a proposal without a drafted rule is refused) and the result saved on the proposal;
  - grading failures (hidden test fails, build fails), and runs ending `NEEDS_HUMAN`/`FAILED`;
  - the cost cap and the kill switch stop the eval;
  - `--repeat` and `--task`;
  - eval runs stored with `eval:<id>`;
  - folders are cleaned up unless `--keep`;
  - CLI exit codes and refusals.
- `tests/integration/test_eval_dotnet.py` (skipped without the .NET SDK): real `dotnet build`/`test`
  grading on a generated history. The agents' fix passes, and a fix that misses the hidden test fails.
- Console: the eval badge appears on eval runs only.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (79 files) and pytest (1078, none skipped; dotnet installed)
  all pass. In `console/`: typecheck, 18 tests and the build pass.
- Not done: an eval with the real model. There are no real tasks yet (`TODO(human)`, below).

### Assumptions and decisions (please review)
- **Evals use the normal pipeline and budgets.** Their spend counts towards the daily and monthly budgets, so
  a large eval can use up a day's budget for real tasks. Run big evals outside working hours, or raise the
  budget for that day.
- **Today's `.agents/` is used on old code**, so the eval measures today's rules and config, not those of the
  time of the fix. If old code no longer builds with today's commands, that task fails for every rule set.
  Drop such tasks from `tasks.yaml`.
- **Hidden tests = files the fix commit changed under `paths.tester_can_write`.** A fix without its own test
  is graded only on Reviewer approval plus build/tests, and the report notes this.
- **Sequential only.** Parallel runs can come later; they would need per-eval worker limits.
- **No new migration**: eval runs are normal runs, and the label comes from `created_by`.

### Open questions
- **The 20–30 real eval tasks** for `rezerv-backend` (`TODO(human)`, §17 item 8). Someone who knows the
  history should pick past bugs and small features with a clean fix commit that includes tests. The fixture's
  `tasks.yaml` stays empty.
- Should eval runs have their own daily budget, separate from real work?

---

## M8a: Rule proposals, Console rules page, rules PRs (2026-12-08)

M8 is split in two (agreed in the plan): **M8a** turns corrections into team rules, **M8b** (next) is the eval
runner. In M8a:
- `/remember` (GitHub or Asana), "save as rule" in the Console and `/agent fix` comments each create a rule
  proposal;
- `serve` drafts each proposal with the **Rule Drafter** (Haiku), checking for duplicates against the repo's
  existing rules;
- a person reviews the draft on the Console's new **Rules** page;
- approving it makes `serve` open a **rules PR** on the target repo that adds the rule with
  `Status: active`. A human merges the PR, and the GitHub webhook marks the proposal merged or closed.

### What was built
- **Proposal lifecycle** (`domain/rule_proposal.py`): `proposed` → `drafted` | `duplicate` | `not_a_rule` |
  `draft_failed`. Then `drafted`/`duplicate` → `approved` → `pr_open` (or `pr_failed`) → `merged` | `closed`.
  Anything before `pr_open` can be `rejected`.
- **Migration `0006`** adds to `rule_proposals`:
  - the `source` (`remember` | `console` | `agent_fix`; existing `console:*` rows are backfilled as
    `console`);
  - the draft (JSON) and the rendered rule;
  - the decision (who, when, note) and the PR (number, URL, branch);
  - attempt counters, the last error, a work lease and `updated_at`;
  - CHECK constraints on status and source, and indexes.
- **`db/rule_store.py`** (`RuleStore`):
  - drafting and PR work is claimed with `FOR UPDATE SKIP LOCKED` plus a lease, so several `serve`
    processes can share it, and a crashed process's claim expires;
  - every status change runs on a locked row and checks the current status;
  - approval refuses the proposer (exact actor match) unless `rules.single_member_pilot` is set.
- **Rule Drafter** (`agents/rule_drafter.py`, `prompts/rule_drafter.md`):
  - one Haiku call (`models.rule_drafter`) with no tools;
  - the request, the areas and every existing rule are passed in delimited blocks;
  - it decides whether the text is a lasting rule (`/agent fix` is flagged as probably a one-off) and
    drafts a title, bullets, why, area, globs and `duplicate_of`;
  - the service then cleans the draft:
    - titles and bullets become single plain lines;
    - `Status:`/`Applies to:`/`Why:` bullets are dropped;
    - an unknown area becomes `general`;
    - globs must be relative, with no `..`;
    - `duplicate_of` must name an existing rule, and the same title counts as a duplicate;
  - the service, not the model, writes `Status: active`. The rendered rule is parsed back with the real
    rule loader and must be exactly one active rule;
  - an unusable draft gets one retry with the reason.
- **Rules PRs** (`integrations/rules_repo.py`):
  - **GitHub repos**, through the contents API with no clone:
    - read `.agents/config.yaml` from the default branch, and the rules from `base_branch`;
    - create `agent/rules-P<id>-<slug>` from `base_branch` and append the rule to
      `.agents/rules/<area>.md`;
    - open a (non-draft) PR. Its body shows the rule and the original request in fences they can't close,
      so @mentions in them notify nobody.
  - **Local repos**: the same branch is made in a temporary `git worktree`, so the checkout is never touched.
    Nothing is pushed.
  - Both are idempotent: a retry reuses the branch, doesn't append twice and reuses an open PR.
- **GitHub client** (`integrations/github.py`):
  - new calls: `default_branch`, `get_file`, `list_dir`, `branch_sha`, `create_branch`, `put_file` and
    `create_pr(draft=...)`;
  - **`create_branch`, `put_file` and `create_pr` refuse any branch outside `agent/`** before making a
    request.
- **`serve`** runs a rule loop (`rule_proposals.py`):
  - drafting: real agents call Claude only through the gateway, with a token for that one call. It is billed
    to the source run (stage `rule_drafting`), capped at `rules.draft_max_cost_usd` ($0.10) above what the
    run had spent, and revoked afterwards. Failures are retried (`max_draft_attempts`), then `draft_failed`;
  - rules PRs: failures are retried (`max_pr_attempts`), then `pr_failed`;
  - nothing happens while the kill switch is on.
- **Gateway (please review):** tokens for the `rule_drafting` stage keep working after their run stops.
  `/remember` usually arrives on a merged PR, whose run is already `DONE`. The token must still not be
  revoked, and the kill switch and every budget still apply. Tokens for every other stage still stop when
  their run stops.
- **Webhooks**:
  - `/agent fix` now also creates an `agent_fix` proposal (only when the fix is accepted);
  - a closed PR from `agent/rules-*` whose number and branch match a proposal marks it `merged` or
    `closed`;
  - the `/remember` reply (GitHub and Asana) now says another pilot member reviews it in the Console.
- **Console**:
  - API: `GET /rules` (`?status=`), `GET /rules/{id}`, `POST /rules/{id}/approve` (403 for the proposer, 409
    in the wrong status) and `POST /rules/{id}/reject` (`note`). Each rule carries `can_approve` and the
    reason when it can't be approved. The localhost guards apply as before;
  - approval only marks the proposal `approved`, and `serve` opens the PR, so the Console still holds no
    GitHub credentials;
  - **Rules page** (`#/rules`): the source, the original text, the draft rendered as it will be added, a
    duplicate warning, the drafter's note, the last error, the eval result (from M8b), the decision, and the
    PR link (or the local branch). Approve (disabled for the proposer, with the reason) and Reject (with an
    optional note). By default it shows only open proposals.
- **Settings**: `rules.*`: `single_member_pilot` (false), `draft_max_cost_usd`, `draft_max_turns`,
  `max_draft_attempts`, `max_pr_attempts`, `retry_after_seconds`, `lease_seconds`, `interval_seconds`.

### How to run
```bash
uv run rezerv-agents db upgrade                  # applies 0006
cd console && npm ci && npm run build && cd ..   # the UI has a new Rules page
uv run rezerv-agents serve                       # drafts proposals; opens PRs for approved ones
uv run rezerv-agents console                     # http://127.0.0.1:8790/#/rules
```
To try it locally without GitHub:
1. Run a task on a local repo (`submit --repo <path>`).
2. Use "Request changes" with "save as rule" in the Console.
3. `serve` drafts the rule.
4. Approve it as a *different* OS user, or set `REZERV_RULES__SINGLE_MEMBER_PILOT=true`.
5. `serve` creates `agent/rules-P<id>-…` in that repo.

### Tests (1022 Python + 17 UI, all passing; no network, no Claude)
- `test_rule_drafter.py` (30):
  - input blocks (a closing tag inside the request is neutralised);
  - cleaning: multi-line titles, list markers, smuggled field lines, unknown or traversal areas, the glob
    allowlist, duplicates from the model and by title, unknown `duplicate_of`, not-a-rule, empty
    title/bullets;
  - the exact §9.3 rendering; injection attempts still give exactly one active rule;
  - `append_rule`;
  - the call: Haiku, no tools, request text only in the user message; one retry; failure after two.
- `test_rules_repo.py` (24):
  - branch and file names (unsafe areas refused); fenced PR text;
  - GitHub, in memory: snapshot, PR, new area file, base untouched, an idempotent retry after a failed
    `create_pr`, no credentials;
  - the real client against a mock transport: reads, writes, and **refusal of `main`, `feature/x`,
    `agent/../main` and the like before any request**;
  - local git: reads committed rules (not the working tree), the branch is created and the checkout is
    untouched, an idempotent retry, a missing base branch, no rules dir.
- `test_rule_store.py` (19): leases and expiry; drafts; retries and giving up; approve, **self-approval
  refused** (allowed for a single-member pilot); only drafts can be approved; reject; the PR lifecycle and
  `find_by_pr`; DB constraints.
- `test_rule_proposals.py` (18):
  - drafted, duplicate and not-a-rule; retries then `draft_failed`; an unreadable repo makes no model call;
  - the kill switch stops drafting and PRs;
  - **gateway token**: for the source run, stage `rule_drafting`, capped, revoked afterwards, and working
    after the run stopped; real agents without a gateway fail;
  - GitHub and local rules PRs; PR retries then `pr_failed`;
  - `/agent fix` creates a proposal, and a refused fix creates none; rules PR merged or closed; mismatched
    PR number or branch ignored; the serve loop;
  - **M8 "done when" (first half)**: `/remember` webhook → drafted → approved via the Console API → rules PR
    opened → merge webhook → `merged`.
- `test_gateway.py` (+3): a `rule_drafting` token outlives its stopped run while other tokens die; it is still
  capped and revocable; it obeys the kill switch.
- `test_console_api.py` (+6): list and detail, approve and reject (409s, 404), the proposer refused with 403
  and the reason, single-member pilot, the header and JSON guards on rule decisions, "save as rule" recorded
  as source `console`.
- `console/src/Console.test.tsx` (+5): approve posts with the header; the proposer sees why it's disabled;
  reject sends the note; duplicates, unsafe PR links and `<img onerror>` text; non-rules can only be
  rejected; the `#/rules` route.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (74 files) and pytest (1022, none skipped) all pass. In
  `console/`: typecheck, 17 tests and the build pass.
- Migration on a throwaway PostgreSQL: upgrade 0005 → 0006 with existing rows (a `console:*` row became
  source `console`, the other `remember`), downgrade to 0005, and upgrade again.
- Not done: a real Haiku draft, a real GitHub rules PR (needs the GitHub App, `TODO(human)`), and a look at
  the Rules page in a browser.

### Assumptions and decisions (please review)
- **The gateway exception for `rule_drafting` tokens** (above). Without it, `/remember` on a merged PR could
  never be drafted. The alternative is a separate billing run for rule work. Please confirm this is
  acceptable.
- **"Not the proposer"** is an exact match on the actor string until SSO. `github:alice` and `console:alice`
  count as different people.
- **Approval opens the PR from `serve`**, not from the Console, so the Console stays credential-free and
  retries survive GitHub outages.
- **Rules PRs are ready for review, not drafts**: a person has already approved the content. Agent code PRs
  stay drafts.
- **`duplicate` can still be approved** (the reviewer compares); `not_a_rule` and `draft_failed` can only be
  rejected.
- **Existing rules from every file and status** are shown to the drafter for duplicate checks (capped at 40k
  characters).
- **Local repos get a local branch and no PR.** Nothing tracks their "merge"; the proposal stays `pr_open`.
- Proposals made before M8a (status `proposed`) are drafted by the next `serve`.

### Open questions
- Should a rule proposal's status be reported back on the PR or Asana task where it came from (drafted,
  PR opened)?
- For local repos, should the Console have a "mark merged/closed" action?
- M8b next: eval runner (`rezerv-agents eval --repo <path>`), comparing two rule sets. The 20–30 real eval
  tasks are `TODO(human)`.
- Still open from earlier milestones: SSO (§17 item 7), a per-run stop, `/agent fix` on `NEEDS_HUMAN` runs,
  how Asana reaches `serve`, the Coder-round counting question and the `dotnet format` CI flake.

---

## M7: Agent Console v1 (2026-12-08)

`rezerv-agents console` opens a web Console on this machine. It has four parts:
- **Approvals**: the full plan, with Approve, Request changes (with an optional "save as rule") and Cancel;
- **Runs**: each run's stage, owner and cost;
- **Run detail**: the timeline, stage outputs, cost per stage, plans, the task text and the model calls;
- the **global kill switch**, in the header.

Approving in the Console calls the same code as `/approve` in Asana, so the effect and the audit trail are
the same; only the recorded actor differs. Company SSO isn't set up yet, so the Console only listens on
localhost.

### What was built
- **Console API** (`api/console.py`, FastAPI, under `/api/console`):
  - `GET /me`, `GET /runs` (filter with `?state=`; costs come from a single query), `GET /runs/{id}` and
    `GET /approvals`;
  - `POST /runs/{id}/approve`, `/revise` (`feedback`, plus an optional `rule`) and `/stop`. These go through
    `RunStore.decide`, the same call Asana's commands use, so they write the same `run_events` row, plan
    approval and Asana outbox row. A decision on a run in the wrong state gets 409; an unknown run gets 404;
    bad input gets 422;
  - `GET /kill-switch` and `POST /kill-switch`;
  - "Save as rule" adds a `rule_proposals` row, but only if the revise succeeded.
- **Localhost safety** (no login until SSO):
  - `rezerv-agents console` refuses to listen on any non-loopback address;
  - **`Host` must be `127.0.0.1`, `localhost` or `[::1]`** (421 otherwise), which blocks DNS rebinding;
  - **every POST needs `Content-Type: application/json` and `X-Rezerv-Console: 1`** (otherwise 415 or 403).
    Cross-site pages can't send these without a CORS preflight, and no CORS is allowed;
  - security headers on every response: a strict CSP (`script-src 'self'`, `frame-ancestors 'none'`),
    `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, `no-store`.

  The actor is `console:<OS user who started the Console>`.
- **The `console` command**: serves the API and the built UI on `127.0.0.1:8790` (`console.*` settings,
  or `--port`). It needs only the database: no Claude, GitHub or Asana credentials. Ctrl-C stops it.
- **UI** (`console/`, React 19 + TypeScript + Vite):
  - runtime dependencies are `react` and `react-dom` only (a small hash router, plain CSS);
  - task, plan and agent text is always rendered as text, never as HTML; links are only made for `http(s)`
    URLs;
  - the pages refresh every 10 s;
  - Cancel and turning the kill switch on each need a second click to confirm;
  - `npm run build` writes `console/dist`, which the `console` command serves. `npm run dev` serves the UI on
    `127.0.0.1:5173` and forwards API calls to the Console.
- **Rule status** is now `proposed` (§9.4), not `new`. Migration `0005` converts existing rows.
- **CI**: a new `console` job runs `npm ci`, typecheck, tests and build.
- **Kill switch ("done when")**: no new mechanism was needed. Since M4b, when it is on, the gateway refuses
  every model call and no queued stage starts, so working runs move to Needs human. The Console only adds
  the switch itself.

### How to run
```bash
cd console && npm ci && npm run build && cd ..   # once, and after UI changes
uv run rezerv-agents db upgrade                  # applies 0005
uv run rezerv-agents console                     # http://127.0.0.1:8790/
uv run rezerv-agents serve                       # in another terminal: runs the jobs
```
UI development: run `uv run rezerv-agents console` and `cd console && npm run dev`, then open
http://127.0.0.1:5173/.

### Tests (922 Python + 12 UI, all passing; no network)
- `test_console_api.py` (43):
  - runs list (costs, filter, bad filter), run detail (events, stages, plans, cost per stage, model calls,
    no token hashes), PR and Asana links, approvals, `me`, unknown runs and paths;
  - approve (actor and plan approval, then 409 a second time); revise with and without a rule (status
    `proposed`); input validation (empty, too long, extra fields); stop; a failed revise saves no rule;
  - **parity with Asana**: one run approved by an Asana comment and one in the Console have the same state,
    the same queued Tester job, the same `run_events` trail apart from the actor, and the same outbox rows;
  - **the kill switch stops an active run**: approve, switch on, and the queued Tester ends in Needs human;
  - refusals: other `Host` values (including `127.0.0.1.evil.example`) for reads and writes, a missing
    header, non-JSON bodies (form, text, multipart), CORS preflight; security headers (also on refusals);
    the `console` command refuses non-loopback hosts;
  - the built UI is served, and the API wins over static files; a hint when the UI isn't built.
- `console/src/Console.test.tsx` (12, vitest + Testing Library):
  - Approve sends a JSON POST with the header;
  - Request changes requires feedback and sends the rule (or `null`);
  - Cancel and the kill switch need confirmation; the kill switch can be turned off;
  - server refusals are shown;
  - task and plan text containing `<script>`/`<img onerror>` is rendered as text;
  - the runs table; the run detail timeline and costs; `javascript:` links are not rendered as links;
  - routes; `safeHref`.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (68 files) and pytest (922, none skipped) all pass. In
  `console/`: `npm ci` (0 vulnerabilities), typecheck, 12 tests and the build pass.
- Smoke test against a throwaway PostgreSQL:
  - `db upgrade` through 0005; `console` started;
  - the built page loads with the CSP, and its script comes from `/assets` (no inline script);
  - a foreign `Host` got 421, and a POST without the header got 403;
  - kill switch on and off; a revise with a rule recorded `console:<user>` in the timeline, matching
    `rezerv-agents show`;
  - Ctrl-C exits with code 0.
- I couldn't look at the page in a browser here (the Chrome extension wasn't connected). Please give the UI
  a quick look.

### Assumptions and decisions (please review)
- **A separate `console` command**, not part of `serve`: it holds no credentials and can run on a laptop
  against the shared database.
- **Without SSO there is no login.** Anyone who can open the page on that machine acts as the OS user who
  started the Console. That is why it is localhost-only and refuses other hosts.
- **Cancel exists only for plans waiting for approval** (the §5 `stop` edge). A working run is stopped with
  the global kill switch; a per-run stop is left for later.
- **"Save as rule"** saves the feedback as the rule text unless you type a different rule. It is only a
  proposal (`proposed`), reviewed in M8.
- **The kill switch has no Console-specific behaviour**: the Console turns on the same switch the CLI uses.
- TypeScript resolved to 7.0 (the native compiler), Vite to 8 and Vitest to 4. All versions are pinned
  exactly in `package.json`, with `package-lock.json` committed.

### Open questions
- Company SSO (OIDC) details (§17 item 7): needed before the Console can be reached from anywhere but
  localhost. Should it then be served by `serve` behind the same reverse proxy as the Asana webhook?
- Should the Console get a per-run stop for working runs (a new transition to `CANCELLED` from working
  states)?
- Still open from M5 and M6: `/agent fix` on `NEEDS_HUMAN` runs, the Tester for fixes, how Asana reaches
  `serve`; and from M4a, the Coder-round counting question and the `dotnet format` CI flake.

---

## M6: Asana integration (2026-12-08)

An Asana task can now start a run. When an allowed person sets **Agent status** to "Ready for agent" on a
task in the pilot project (with **Repo** set), a run starts. The plan summary is posted on the task.
`/approve`, `/revise <feedback>` or `/stop` in a comment answers it, and the PR link is posted back when the
draft PR opens. The task's **Agent status**, **Run ID** and **Risk** fields follow the run (section 5
mapping). Asana is optional: with `asana.*` unset, everything works as in M5.

### What was built
- **Settings** (`config.py`, `asana.*`):
  - `project_gid`, `workspace_gid`;
  - `fields`: the GIDs of Agent status, Repo, Risk and Run ID, plus an optional Task type;
  - `allowed_users`: Asana user GIDs;
  - `repos`: Repo option name → `owner/name` in `github.repos`, or a local path;
  - `console_url`, plus limits and intervals.

  Asana is on when `project_gid` and `fields` are set. The bot user's token comes only from
  `ASANA_ACCESS_TOKEN` in the control service's environment.
- **REST client** (`integrations/asana.py`, httpx, no Asana SDK):
  - tasks, custom fields, stories (comments), attachments, webhooks and the Events API;
  - pagination (`limit=100` + `offset`); `429` retried after `Retry-After` (capped at 60 s, 3 times);
  - GIDs must be ASCII digits, so nothing can be injected into a path or query;
  - errors carry Asana's message, never the token;
  - attachment downloads use a **second HTTP client without the token**, only for Asana-hosted files over
    HTTPS, and are size-capped while streaming.
- **Reading a task** (`integrations/asana_task.py`): the run's `Task` gets the name and a description built
  from:
  - the notes (links such as monitoring links stay in);
  - the comments, except the bot's own and command comments;
  - attachments: `.txt`/`.md`/`.log` read (200 KB each); `.pdf` text extracted with `pypdf` (5 MB, 30 pages,
    in a thread); images and other files listed by name only.

  The whole text is capped at 60,000 characters. The task type comes from the optional Task type field;
  otherwise a `bug`/`incident` tag makes it `bug`, and anything else is `feature`. The text reaches agents
  only inside the existing delimited `<task>` block.
- **Webhook endpoint** `POST /webhooks/asana` (`api/asana_webhooks.py`, served by `serve` on the same port
  as GitHub's):
  - **Handshake**: accepted only while `asana webhook create` holds a short window open (120 s, one handshake
    per opening), so nobody else can register a secret. The secret is stored in the `settings` table and
    echoed back as Asana requires.
  - **Deliveries**: `X-Hook-Signature` must be the HMAC-SHA256 of the body (401 otherwise, also when no
    handshake ever happened). An empty `events` list is a heartbeat.
  - Events are stored in the new `asana_inbox` table and the endpoint answers immediately, because Asana
    wants a fast reply. Events have no ID, so a repeated event is recognised by the SHA-256 of its JSON.
- **Event processor** (`integrations/asana_events.py`). It re-reads the task or comment from the API and
  never trusts the event body. Events caused by the bot itself are ignored.
  - **Trigger** (a custom field changed). A run starts only if:
    - the task is in the pilot project and not completed;
    - Agent status is "Ready for agent";
    - the task has no run in progress;
    - the user who made the change is allowlisted;
    - Repo is set to an option listed in `asana.repos`.

    For the last two, the task gets a short reply and nothing starts. The run gets
    `created_by=asana:<user gid>` and `asana_task_gid`.
  - **Commands** (the first word of a comment, case-insensitive): `/approve`, `/revise <feedback>`, `/stop`
    and `/remember <rule>` act on the task's latest run. The comment's **author** is read from the API, so
    the event's user doesn't count. Authors who aren't allowlisted get a polite reply. A command that doesn't
    fit the run's state gets a reply that explains why.
  - An event that keeps failing with a server or network error is retried with backoff, 5 times. A deleted
    or unreadable task or comment (403/404) is not retried.
- **Outbox** (`asana_outbox` table, `integrations/asana_sync.py`):
  - Every state change of an Asana run writes an outbox row **in the same transaction** as the change
    (`RunStore._transition` and `create_run`), so Asana can't miss one. This covers changes from the CLI,
    the pipeline and GitHub.
  - A sender in `serve` sends rows **in order per run**. It sets Agent status, Run ID and Risk, then posts
    a comment when a person should know or act:
    - the run started;
    - the plan is ready (a short summary of steps, acceptance criteria, files and risks, plus how to
      `/approve`, `/revise` or `/stop`);
    - the plan was approved or sent back for revision;
    - the PR link;
    - a fix was requested on the PR;
    - the PR was merged;
    - why the run stopped (needs human, failed, manual-only, cancelled).

    Other stage changes only update the field; Asana shows every field change in the task's activity
    anyway.
  - Retries use backoff, up to 10 times. A missing field option fails at once, with a hint to run
    `asana check`. One run's failures never hold up another run.
- **Poller** (`serve --asana-poll`): reads the project's Events API into the same inbox, for when Asana
  can't reach the service (for example during local development). The sync token is kept in `settings`; an
  expired token is reset with a warning.
- **CLI**:
  - `asana check` checks the setup and exits 1 on problems: the token, the project, all fields on the
    project, every Agent status option, the Risk options, Run ID being a text field, the repo mapping
    (including each target), and the allowlist.
  - `asana webhook create --target https://…/webhooks/asana`: `serve` must be running and reachable there.
    The command refuses if the project already has a webhook, because only one secret is kept.
  - `asana webhook list` and `asana webhook delete <gid>` (delete also forgets the secret).
  - `serve` now runs the Asana loops next to the job runner. Missing Asana credentials stop it at start.
- **Database**: migration `0004` adds `asana_inbox` and `asana_outbox`, and an index on
  `runs.asana_task_gid`.
- **Logs**: Asana personal access tokens are redacted.
- **New dependency**: `pypdf>=5` (pure Python, for PDF attachments; approved in the M6 plan).

### How to run
Settings (environment or `--config` YAML). **No secrets in them:**
```bash
export REZERV_ASANA__WORKSPACE_GID=...       # TODO(human): §17 item 6
export REZERV_ASANA__PROJECT_GID=...         # TODO(human): the sandbox project first
export REZERV_ASANA__FIELDS='{"agent_status": "...", "repo": "...", "risk": "...", "run_id": "..."}'  # TODO(human)
export REZERV_ASANA__ALLOWED_USERS='["<user gid>"]'                   # TODO(human)
export REZERV_ASANA__REPOS='{"<Repo option name>": "<org>/<repo>"}'  # each repo also in github.repos
```
Secret, in your shell only:
```bash
export ASANA_ACCESS_TOKEN=...   # personal access token of a dedicated bot user (TODO(human))
```
Then:
```bash
uv run rezerv-agents db upgrade              # applies 0004
uv run rezerv-agents asana check             # fix every PROBLEM line first
uv run rezerv-agents serve                   # webhooks (GitHub + Asana) + jobs + Asana sync
# Asana must reach the service over public HTTPS: put a tunnel or reverse proxy in front of
# 127.0.0.1:8788, then (while serve is running):
uv run rezerv-agents asana webhook create --target https://<public-host>/webhooks/asana
# No public URL? Poll instead (no webhook needed):
uv run rezerv-agents serve --asana-poll
```

### Asana setup (`TODO(human)`, §17 item 6)
1. Create a bot user (for example "Rezerv Agents"), add it to the sandbox project, and create its personal
   access token.
2. Create the custom fields and add them to the project:
   - **Agent status** (single-select), with exactly these options: `Ready for agent`, `Planning`,
     `Plan ready`, `Testing & coding`, `In review`, `PR open`, `Done`, `Needs human`, `Cancelled`.
   - **Repo** (single-select): one option per repo, for example `Backend`. Map each option in
     `asana.repos`.
   - **Risk** (single-select): `Low`, `Medium`, `High` (case doesn't matter).
   - **Run ID** (text).
   - Optional **Task type** (single-select: `Bug`, `Feature`, `Chore`), set as `fields.task_type`.
3. Put the GIDs in the settings above. Find a field's GID in the project's "Customize" menu, or with
   `GET /projects/<gid>?opt_fields=custom_field_settings.custom_field.name`.
4. Collect the pilot users' GIDs for `allowed_users`.

### Manual sandbox test (M6 "done when"): not run yet
With GitHub (M5) and Asana set up on sandboxes:
1. On a task in the sandbox project, set Repo, then set Agent status to "Ready for agent". Expect:
   - the status moves to Planning, then Plan ready;
   - Run ID is filled in;
   - a comment with the plan summary appears.
2. Comment `/approve`. Expect "Testing & coding", "In review", then "PR open" with the PR link as a
   comment.
3. Merge the PR. Expect "Done".
4. From a user who isn't allowlisted, set "Ready for agent" on another task, or comment `/approve`.
   Expect a polite refusal and nothing else.

### Tests (879 total, all passing; no network)
`FakeAsana` (`tests/unit/asana_fake.py`) is an in-memory Asana behind an httpx mock transport. The
payloads in `tests/fixtures/asana/` are hand-built from Asana's documented shapes.
- `test_asana_client.py` (30):
  - token loading; signatures (good, tampered, wrong secret, prefixed, missing);
  - the token is sent to the API, never to download hosts;
  - GID validation, including non-ASCII digits;
  - pagination; 429 retried with a capped wait, then given up;
  - errors carry no token; network errors;
  - field updates and comments; option cache;
  - download size cap; only Asana-hosted HTTPS files are downloaded;
  - Events API pages and the 412 reset;
  - reading a task: comments without commands or bot text, txt/log/PDF attachments, images by name;
  - caps; task type from the field, then tags; broken PDFs.
- `test_asana_webhooks.py` (18):
  - a handshake is refused with no window open, accepted once inside the window (the secret is echoed),
    and refused when expired, closed or malformed;
  - deliveries before any handshake → 401; bad or missing signatures;
  - heartbeat; events stored once; bad bodies; 413; the endpoints when nothing is configured.
- `test_asana_events.py` (26):
  - the trigger starts a run with the task text;
  - nothing starts when: a run is active, the user isn't allowed (reply), Repo is unset (reply), the
    option isn't mapped (reply), the mapping is broken, the status is wrong, the task is in another
    project, or the task is completed;
  - a finished task can start again; a local repo mapping works;
  - bot events and other changes are ignored;
  - a deleted task isn't retried; a 500 is retried;
  - `/approve`, `/revise` (feedback kept), `/stop`, and `/remember`;
  - refusals: not allowed, a forged event user (the comment's author counts), the wrong state, too long,
    empty; comments that do nothing.
- `test_asana_sync.py` (22):
  - outbox rows are written only for Asana runs, for each change;
  - the fields and every comment; risk matched case-insensitively; the console link; long reasons are
    clipped; the plan comment is capped;
  - **order per run after a failure**: the newer status is never overwritten by an older one;
  - other runs aren't blocked; giving up; a missing option fails at once; backoff;
  - leased rows aren't sent twice;
  - inbox: retry, then give up;
  - the poller and its sync token;
  - the `serve` loops run until stopped, and one failing loop doesn't stop the others.
- `test_asana_pipeline.py` (1), the "done when" end to end:
  - webhook handshake → "Ready for agent" → run → plan comment → `/approve` comment → tests, code and
    review → draft PR → PR link on the task → merged → Done;
  - the task text reaches the Planner inside `<task>`.
- `test_cli_asana.py` (12):
  - `asana check`: passes, reports 5 problems, missing token, bad token (not echoed);
  - `webhook create`: target checks, a real handshake through the endpoint, a refused duplicate, no
    handshake (fails, and the window is closed);
  - `webhook list` and `webhook delete`;
  - `serve` needs the token first; `--asana-poll` needs Asana;
  - the Asana endpoint is served without GitHub.
- Also: an Asana token redaction test (`test_logs.py`) and Asana settings from the environment
  (`test_config.py`). The migration/model match test covers `0004`.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (66 files) and pytest (879, none skipped) all pass, with
  Docker present.
- The real CLI: `asana --help`, `asana webhook --help` and `serve --help` (`--asana-poll`) work. Without
  configuration, `asana check` explains what is missing.

### Assumptions and decisions (please review)
- **The webhook secret is stored in the database** (`settings.asana_webhook`). It is created by the
  handshake, not chosen by us, so it can't come from the environment.
- **One webhook (one secret) per deployment.** `webhook create` refuses while one exists (when
  `workspace_gid` is set).
- **`/stop` works only while the plan waits for approval** (the §5 edge). Otherwise the reply points to the
  kill switch. Stopping a single working run is a Console feature (M7).
- **Commands act on the task's latest run.** "Ready for agent" on a task whose run is still working is
  ignored silently. Once the run has finished, the task can start a new one.
- **Who triggers.** The trigger checks the user of the field change that made all the conditions true. If
  an allowed user sets the status and someone else then sets Repo, that second person must be allowlisted.
- **Comments are posted only when a person should know or act** (listed above). Other stage changes only
  move the status field, which Asana already shows in the activity feed. This keeps comments short, as §8.1
  asks.
- **The poller is a `serve` flag** (`--asana-poll`), not a separate command, so one process does
  everything. Events seen by both the webhook and the poller are stored once only when their JSON matches.
  Use one or the other.
- **The Asana endpoint shares GitHub's host and port** (`github.webhook_host`/`webhook_port`, default
  `127.0.0.1:8788`). Asana needs public HTTPS, so production needs a reverse proxy or tunnel (§11 has no
  public ingress yet).
- **Two `serve` processes** could, in a rare race, both start a run for the same task. The pilot runs one.
- The inbox and outbox tables keep processed rows, for diagnostics. Clean-up can come with M9's ops work.

### Open questions
- Asana GIDs, fields, bot user, allowlist and sandbox project (§17 item 6): needed for the sandbox test.
- How will Asana reach `serve` in the pilot (a reverse proxy, a tunnel, or `--asana-poll`)?
- Should starting a run also need a specific section (for example "Agent queue"), or is the status field
  enough?
- Still open from M5: `/agent fix` on `NEEDS_HUMAN` runs, and the Tester for fixes; from M4a: the
  Coder-round counting question and the `dotnet format` CI flake.

---

## M5: GitHub integration (2026-12-07)

A run on a GitHub repo now ends with its branch pushed and a **draft PR** open. On that PR, allowed people
can comment `/agent fix <what to change>` for another Coder cycle on the same branch, or `/remember <rule>`
to save a rule proposal. Merging the PR finishes the run; closing it cancels the run. Runs on a local path
work exactly as before and end in `DONE` with a local branch.

### What was built
- **Which runs use GitHub.** `--repo owner/name` (for `run`, `plan` and `submit`) must be listed in
  `github.repos`. A local path keeps the M4 behaviour.
- **GitHub App client** (`integrations/github.py`, httpx, no GitHub SDK):
  - It signs an RS256 JWT for the App and uses an installation token. Each token is limited to **one repo**
    and to contents, pull requests and issues (write). Tokens are cached and refreshed 5 minutes before they
    expire.
  - API version header: `X-GitHub-Api-Version: 2022-11-28`, supported until 2028-03-10.
  - It creates the draft PR, finds an already-open PR, updates the PR body and posts comments. Error
    messages carry GitHub's message but never a token.
  - Webhook signatures are checked with HMAC-SHA256 (`X-Hub-Signature-256`) in constant time. A test uses
    GitHub's published example.
- **Git with credentials, safely** (`workspace.py`):
  - The token reaches git only as an environment variable for that one command (`GIT_CONFIG_*` →
    `http.<url>.extraHeader`). It is never in argv, a remote URL or `.git/config`.
  - `push` pushes only the run's own `agent/<run-id>-<slug>` branch, to the same name, and **never
    forces**. If the remote branch has moved, the push fails with `PushRejectedError` and the run goes to
    `NEEDS_HUMAN`.
  - `sync_with_remote` takes in commits a person pushed to the branch, fast-forward only. A rewritten
    branch raises `BranchDivergedError` and the run goes to `NEEDS_HUMAN`.
  - If the workspace is gone, `clone_branch` re-creates it from the pushed branch.
- **Pipeline** (`pipeline.py`):
  - Intake clones the repo's default branch with the token and reads `.agents/config.yaml` from it. If the
    config names another base branch, it clones again from that branch.
  - When the Reviewer approves a GitHub run, a new **`publish`** job runs. It pushes the branch and opens the
    draft PR titled `[Agent] <task> (<run-id>)`; after a fix, it updates the PR body and posts a comment. The
    run then moves `REVIEWING → PR_OPEN`. If the job is retried, it reuses the open PR instead of opening a
    second one.
  - The **PR body** (§8.2) has:
    - the approved plan and who approved it;
    - a table of acceptance criteria and the tests that cover them;
    - ground truth: baseline, fail-first, and build/tests/static checks after the change;
    - the Reviewer's verdict and issues;
    - the fixes requested on the PR;
    - the cost per stage;
    - the Asana link ("none (CLI run)" until M6).

    Agent and task text in it cannot @-mention anyone.
  - **`/agent fix`**:
    1. The run moves `PR_OPEN → CODING`.
    2. The workspace syncs with the remote branch.
    3. The Coder gets the instruction as a delimited `<fix_request>` block, then the build, tests and static
       checks run. The Reviewer also sees the instruction, and the change it asked for counts as in scope.
    4. The branch is published, the PR body is updated, and a comment is posted.
    5. The run moves back to `PR_OPEN`.

    Each fix gets its own round limit (`1 + max_review_rounds`), and the run budget still caps the total.
    The changed-path guard checks only the Coder's changes from where the fix started, so commits a person
    pushed are not blamed on the Coder.
  - A job whose run was moved by someone else while it ran now ends cleanly instead of crashing the runner.
    For example, the PR is merged during an `/agent fix`: the stage results are kept and the job finishes
    as failed with the reason. This bug was found by a test during M5 and fixed.
- **Webhooks** (`api/github_webhooks.py`, `api/app.py`): `POST /webhooks/github`, served by `serve` on
  `github.webhook_host:webhook_port` (127.0.0.1:8788).
  - **Checks:** the body is at most 5 MiB (413 otherwise) and the signature must match (401 otherwise).
    Repos not in `github.repos` are ignored. Each `X-GitHub-Delivery` is processed once; if processing
    fails, the delivery is forgotten so GitHub's redelivery can retry it.
  - **`pull_request` closed** on an agent PR: merged → `DONE`, closed → `CANCELLED`, and the workspace is
    removed (only from inside `workspaces_dir`). If an `/agent fix` is running, the run goes to
    `NEEDS_HUMAN` and the workspace is kept.
  - **`issue_comment` created** on an agent PR:
    - `/agent fix <instruction>` and `/remember <rule>` are recognised only at the start of the comment.
    - Only logins in `github.allowed_users` may use them; anyone else gets a polite reply and nothing
      happens.
    - Comments from bots, including this App, are ignored.
    - An empty, too long (over 4,000 characters) or badly timed command gets a reply explaining why.
- **`/remember`** saves a row in `rule_proposals` with status `new`. Reviewing proposals is M8.
- Migration `0003`: `webhook_deliveries`, `rule_proposals`, and an index on `runs(repo, pr_number)`.
- **CLI:**
  - `run`/`resume`/`plan` publish GitHub runs. `run` exits 0 at `PR_OPEN` and prints the PR link.
  - `serve` also serves the webhook endpoint.
  - The GitHub App's credentials are checked **before** any run is created.
  - `show` and the summaries say "pushed; PR #n".
- Log redaction now also covers the newer `ghs_<app id>_<JWT>` installation-token format, JWTs and
  `Authorization: Basic` headers.
- New direct dependency: `pyjwt[crypto]` (approved). PyJWT 2.15.1 and cryptography were already in
  `uv.lock` as indirect dependencies, so nothing new is installed.
- Prompts: `coder.md` and `reviewer.md` now describe `<fix_request>` as untrusted data.

### How to run
Settings (environment or `--config` YAML). **No secrets in them:**
```bash
export REZERV_GITHUB__APP_ID=...                       # TODO(human): the App's ID (or client ID)
export REZERV_GITHUB__REPOS='["<org>/<sandbox-repo>"]'  # TODO(human): §17 item 5
export REZERV_GITHUB__ALLOWED_USERS='["<login>"]'      # TODO(human): who may use /agent fix, /remember
```
Secrets, in your shell only:
```bash
export GITHUB_APP_PRIVATE_KEY_FILE=/path/outside/the/repo/app.private-key.pem
export GITHUB_WEBHOOK_SECRET=...                       # any long random string
export ANTHROPIC_API_KEY=...
```
Then:
```bash
uv run rezerv-agents db upgrade                         # applies 0003
uv run rezerv-agents run --repo <org>/<sandbox-repo> --task-file tests/fixtures/tasks/midnight-bug.md --type bug
uv run rezerv-agents serve                              # in another terminal: webhooks + jobs
gh extension install cli/gh-webhook                     # once
gh webhook forward --repo=<org>/<sandbox-repo> --events=issue_comment,pull_request \
  --url=http://127.0.0.1:8788/webhooks/github --secret="$GITHUB_WEBHOOK_SECRET"
```
GitHub's docs page for `gh webhook forward` doesn't list `--secret`. Check `gh webhook forward --help`.
Unsigned deliveries are refused with 401 by design. Only one person at a time can forward a repo's webhooks.

### Manual sandbox test (`TODO(human)`, §17 item 5): not run yet
1. Create a GitHub App:
   - Repository permissions: Contents read/write, Pull requests read/write, Issues read/write, Checks read
     (Metadata read is automatic).
   - Events: Issue comment, Pull request.
   - The App's own webhook can stay inactive while `gh webhook forward` is used.
2. Install the App on the sandbox repo only, and generate a private key. Keep the `.pem` outside every repo.
3. Push the contents of `tests/fixtures/sample-dotnet-repo` (including `.agents/`) to the sandbox repo's
   `main`.
4. Run the commands above. Then check:
   - a draft PR `[Agent] … (R-x)` appears with the body described above;
   - commenting `/agent fix add a comment explaining the midnight rollover` gives a reply, then a new commit
     and an updated body;
   - merging the PR moves the run to `DONE` (`rezerv-agents show R-x`);
   - a comment from a login not on the allowlist gets the polite refusal.
5. Branch protection on the sandbox (`TODO(human)`, §8.2): require CI and 1 human approval, and don't let
   the App bypass it.

### Tests (767 total, all passing; no network)
- `test_github_client.py` (27):
  - the JWT's claims and lifetime;
  - installation tokens are limited to one repo and its permissions, cached, refreshed in time, and refused
    for repos not in the list;
  - the draft PR request; body truncation; finding an open PR;
  - errors carry GitHub's message without a token; network errors;
  - credentials: loading and every missing case, and secrets don't appear in `repr`;
  - the allowlist is case-insensitive; repo names are validated;
  - the git auth header; GitHub's signature example and bad signatures;
  - the new token format is redacted.
- `test_workspace_remote.py` (18):
  - push and fast-forward push; credentials never land in `.git/config`;
  - **the push is never forced** when the remote moved, and the remote is unchanged;
  - **only the run's own branch is pushed** (6 forged names refused), and nothing is pushed when another
    branch is checked out;
  - sync takes in a person's commit, and refuses a diverged branch or a dirty workspace;
  - `clone_branch`; named base branch; clone errors.
- `test_github_webhooks.py` (35), using the payloads in `tests/fixtures/github/`:
  - bad, missing and tampered signatures; ping; other repos; missing headers and bad JSON; 413;
  - redelivery; a failed delivery can be retried;
  - merged, closed, merged during a fix, and an already-finished run;
  - other PRs, other actions, and a workspace outside `workspaces_dir` that must not be removed;
  - `/agent fix`: allowed, not allowed, bots, busy, empty, too long; fix numbers and rounds continue across
    fixes;
  - `/remember`: allowed and not allowed; no command; other PRs, issues and edited comments;
  - a failed reply doesn't undo the fix; command parsing; the HTTP endpoint.
- `test_github_pipeline.py` (11), against a local bare remote:
  - the whole path: draft PR → a person pushes to the branch → `/agent fix` → PR updated → merged;
  - a lost workspace is re-created;
  - the push is rejected and never forced; a GitHub API failure → `NEEDS_HUMAN` with the work pushed;
  - a retried publish reuses the open PR; GitHub not set up → `FAILED`;
  - a manual-only task leaves no workspace; the base branch comes from the repo config;
  - each fix gets its own round limit; a PR merged while a fix runs doesn't crash the runner; cycle
    payloads.
- `test_cli_github.py` (5):
  - `run --repo owner/name` → draft PR (real `GitHubClient` with a mock transport, real JWT);
  - missing credentials stop before any run is created;
  - an unknown repo name is explained;
  - `serve`'s webhook endpoint answers a signed ping with 200 and an unsigned one with 401;
  - no GitHub client without GitHub.
- `test_github_reporting.py` (7): no @-mentions or table breaks from agent text; title format; `PR_OPEN`
  exits 0; `<fix_request>` is delimited and a closing tag inside it is neutralised; the Reviewer treats the
  fix as in scope.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` (58 files) and pytest (767) all pass, with Docker present.
- The real CLI's `run --help` shows the new `--repo` text. Settings load from the `REZERV_GITHUB__*`
  variables.

### Assumptions and decisions (please review)
- **Only `serve` receives webhooks.** `run`/`resume`/`plan` publish the PR and stop at `PR_OPEN`, and
  `serve` handles `/agent fix`, `/remember` and the merge.
- **The Tester doesn't run again for `/agent fix`.** The service re-runs build, tests and static checks
  (I read "TESTS re-run" in §5 as the ground-truth tests). The Coder can't change tests, so a fix that
  needs new tests is explained in the Coder's notes instead.
- **A PR merged or closed while a fix runs** moves the run to `NEEDS_HUMAN` (§5 doesn't cover this case).
  The workspace is kept.
- **The PR stays a draft.** A person marks it ready for review, and nothing merges automatically.
- **Commits a person pushes to the agent branch are kept** (fast-forward). If the branch is rewritten
  (force-pushed), the run goes to `NEEDS_HUMAN`.
- Installation tokens ask for contents, pull requests and issues (write). If the App lacks one of these
  permissions, token creation fails with GitHub's message.
- The webhook fixtures are hand-built from GitHub's documented payloads. Replace them with recordings from
  the sandbox once the App exists.
- `/remember` doesn't run the Rule Drafter or evals yet. It only saves the proposal (M8).
- Webhook replies are posted as the App, so they appear as `<app-name>[bot]`.

### Open questions
- Should `/agent fix` also be allowed on a run in `NEEDS_HUMAN` whose PR is still open (for example after a
  push was rejected)? Today it is refused, so a person continues by hand.
- Should a fix that adds behaviour get new tests from the Tester first, as the original run did?
- Still open from M4a: the Coder-round counting question and regression-guard tests.
- The `dotnet format` CI flake from M4a (`DOTNET_ROOT`) is still waiting for your decision.

---

## M4b: LLM gateway, budgets, kill switch, worker isolation (2026-12-07)

From M4b, **agents never hold the Claude API key**. Only the control service holds it, and only its LLM gateway
uses it. Each agent attempt runs in a separate worker process that can reach Claude only through the gateway,
using a token that is valid for one job.

### What was built
- **Why a worker process.** The Claude Agent SDK starts the CLI with the *whole* parent environment
  (checked in SDK 0.2.190), so an in-process agent would inherit the service's API key and database URL.
  - The retry/validation loop and the output validators stay in the service (`runtime/subprocess.py`).
  - Each attempt runs in `python -I -m rezerv_agents.worker`: JSON request on stdin, JSON reply on stdout
    (`runtime/protocol.py`).
  - The worker's environment is built from nothing (`worker_env`):
    - `PATH`, `LANG`, `LC_ALL`, `TMPDIR` and `NUGET_PACKAGES` are passed through;
    - `HOME` is a fresh temporary directory, deleted afterwards;
    - `ANTHROPIC_BASE_URL` is the gateway and `ANTHROPIC_API_KEY` is the job's gateway token;
    - the CLI's own small-model calls use the intake model, which has a price;
    - telemetry, auto-update and error reporting are off.
  - The in-process `ClaudeSdkRuntime` was **removed**, so nothing can run the SDK inside the service by
    mistake. `SubprocessRuntime` refuses to run until it is bound to a gateway token.
- **LLM gateway** (`gateway/`, FastAPI on localhost; §11):
  - `POST /v1/messages`, streaming and non-streaming. `count_tokens` is forwarded but not recorded. Every
    other path returns 404.
  - Checks before each call, in order:
    1. the token is known, not revoked, and its run is not finished;
    2. the kill switch is off;
    3. the model has a price;
    4. the run, daily and monthly budgets are not reached.
  - Then it forwards the request with the real key and records the call in `llm_calls`: tokens by kind,
    cost, status and duration. For streams, usage is read from the SSE events.
  - A refusal is returned as **403 `permission_error`** with a plain reason, and the reason is saved on the
    token. The pipeline then moves the run to `NEEDS_HUMAN` with that reason. A non-priced model gets a 400;
    an unreachable upstream gets a 502.
- **Per-job tokens** (`run_tokens`): `rzg_…`, stored only as a SHA-256 hash. Each one is issued when a stage
  job starts and revoked when the job ends, including on Ctrl-C. Tokens are redacted in logs.
- **Budgets** (§10), computed from `llm_calls` (no counter table):
  - per run: `max_cost_usd_per_run` from the repo's `.agents/config.yaml` ($8 in the sample);
  - per UTC day: `gateway.daily_usd` ($50);
  - per UTC month: `gateway.monthly_usd` ($500).

  A run's cost shown by `show`/`runs` now comes from the gateway's records, so it includes every call the CLI
  made.
- **Kill switch** (stored in `settings`, with who and when):
  - `rezerv-agents kill-switch on|off|status`;
  - when on, the gateway refuses every call and no stage job starts. Working runs move to `NEEDS_HUMAN`;
    runs waiting for approval keep waiting.
- **CLI**:
  - `run`, `resume` and `plan` start a gateway on a free localhost port for as long as they run; `serve` uses
    `gateway.port` (8787).
  - `plan` now goes through the database too. It stops at `AWAITING_APPROVAL` and prints how to approve.
  - `show R-x` adds "Model calls (gateway)": the count and cost per stage.
- Migration `0002`: `run_tokens`, `llm_calls`.

### How to run
```bash
uv run rezerv-agents db upgrade                 # applies 0002
export ANTHROPIC_API_KEY=...                    # read by the gateway only; never reaches a worker
uv run rezerv-agents run --repo var/sample-repo --task-file tests/fixtures/tasks/midnight-bug.md --type bug
uv run rezerv-agents show R-0005                # "Model calls (gateway)" per stage
uv run rezerv-agents kill-switch on             # stop all model calls; `off` / `status`
```

### Prices used by the gateway (please confirm)
From the official pricing page, checked 2026-12-07. USD per million tokens. They are in `config.py`
(`DEFAULT_PRICES`). `REZERV_GATEWAY__PRICES` (JSON) replaces the whole table; it does not merge.

| Model | Input | Output | Cache write 5 min | Cache write 1 h | Cache read |
|---|---|---|---|---|---|
| `claude-opus-5-5` | 4 | 20 | 5 | 8 | 0.20 |
| `claude-sonnet-5-5` | 2 | 10 | 2.50 | 4 | 0.10 |
| `claude-haiku-5-5`, prompt ≤ 100K tokens | 0.10 | 0.50 | 0.125 | 0.20 | 0.01 |
| `claude-haiku-5-5`, prompt > 100K tokens | 0.50 | 2.50 | 0.625 | 1 | 0.05 |

The prompt length counts input, cache reads and cache writes. Dated model IDs use their base ID's price. A model
with no price is refused.

### Tests (664 total, all passing; no network)
- `test_gateway.py` (23):
  - forwarding with the real key in place of the token; streaming; Bearer tokens; dated IDs;
  - upstream errors passed back, and a 502 when the upstream is unreachable; `count_tokens`;
  - **refusals**: an unknown, revoked or finished-run token; the kill switch; an unpriced model; a bad body;
  - **budgets**: run, daily and monthly limits; last month's spending is not counted; other endpoints → 404.
- `test_gateway_pricing.py` (24):
  - usage parsing: the 5 min / 1 h split, streaming merge, bad values;
  - price lookup: dated IDs, longest prefix, unknown models;
  - cost, including the Haiku long-prompt threshold at exactly 100K tokens and one token over;
  - every budget refusal message, and the exact-limit boundary.
- `test_gateway_pipeline.py` (7):
  - one token per job, revoked afterwards, and every call recorded with its stage;
  - a budget refusal and a kill-switch refusal → `NEEDS_HUMAN` with the reason;
  - the kill switch before a stage starts, and while a run waits for approval;
  - real agents with no gateway → `FAILED`.
- `tests/integration/test_gateway_cli.py` (5): the **real bundled CLI** in a real worker, through the real
  gateway, against a fake Claude API:
  - the structured answer comes back;
  - the upstream sees only the real key and never the token;
  - the cost equals the sum of `llm_calls`;
  - a kill-switch refusal stops the CLI in about 1 s with nothing sent upstream;
  - a revoked token gets nothing;
  - the worker's environment holds no API key, database URL or other credentials;
  - an unbound runtime refuses to run.
- CLI: `plan` stops at the plan; the `kill-switch` command; `run` with the kill switch on starts nothing; real
  agents need the key for the gateway only; `_agent_services` starts a gateway that answers a bad token with
  403; fake agents get no gateway.

### Verified locally
- ruff, `ruff format --check`, mypy `--strict` and pytest all pass (664 tests), with Docker present.
- Earlier in M4b, the real CLI was traced through the gateway. It made exactly one streaming `/v1/messages`
  call per attempt and no background Haiku call.

### Manual smoke test with the real model: TO DO
Please run the "How to run" commands above. Check that:
- the run ends `DONE`;
- `show R-x` → "Model calls (gateway)" total equals the run cost;
- `kill-switch on` during a second run moves it to `NEEDS_HUMAN` within seconds.

### Assumptions and decisions (please review)
- **Bad tokens get 403, not 401.** The CLI retries a 401 for about 3 minutes but stops at once on a 403.
- **Tokens are per job, not per run.** A leaked token is useless once its stage ends.
- **Budgets are checked before each call.** Calls already in flight can go slightly over a limit (approved).
- Budget days and months are UTC calendar periods.
- The worker's `HOME` is temporary, so it cannot read anyone's Claude login or settings. `NUGET_PACKAGES`
  points to the real `~/.nuget/packages` so restores stay fast.
- Not modelled in prices: the `inference_geo: "us"` 1.1× multiplier, fast mode, batch. The CLI uses none of them.
- Workers are local processes for now; a container per run comes with the deployment work. The API key comes
  from the environment until the secret store (open item 3) is set up.

### Open questions
- Still open from M4a: the Coder-round counting question and regression-guard tests (see M4a below).
- The `dotnet format` "Unable to locate dotnet CLI" CI failure seen on M4a passed on a re-run. It may be flaky.
  The fix options (passing `DOTNET_ROOT` through the command runner) touch the allowlist environment, so they
  need your approval.

---

## M4a: Persistence, state machine, resumable jobs (2026-12-07)

M4 is split in two PRs (approved): **M4a** (this one) adds the database, the state machine, stages as resumable
jobs and the new CLI commands; agents still get the API key directly. **M4b** adds the LLM gateway, per-run
tokens, `llm_calls`, global budgets, the kill switch and worker isolation.

### What was built
- **PostgreSQL 16** via SQLAlchemy 2 (async, asyncpg) and Alembic (`db/`):
  - Tables: `runs`, `run_events`, `stage_results`, `plans`, `settings`, `jobs` (migration `0001`).
  - `run_events` is **append-only**: a trigger rejects UPDATE and DELETE.
  - `runs.state` has a CHECK constraint with the valid states.
  - Run numbers (`R-NNNN`) come from the database, under an advisory lock. They start above any run folders
    left by the M2/M3 CLI.
  - Local database: `docker/compose.dev.yml` (bound to 127.0.0.1:5433, no password, dev only).
    `REZERV_DATABASE_URL` sets another one.
- **State machine** (`statemachine.py`): all allowed transitions are in one table (§5). Any other transition
  raises `InvalidTransitionError`. Every transition is written to `run_events` with actor and reason.
- **Job queue** (`jobs` table, our own; no new service):
  - Workers claim jobs with `FOR UPDATE SKIP LOCKED`.
  - A partial unique index allows at most one queued or running job per run.
- **Stages as jobs** (`pipeline.py`): `intake`, `plan`, `test`, `code n`, `review n`.
  - Each job reads what it needs from the database and the run's workspace.
  - Each job ends with **one atomic change**: stage results, plan, transitions and the next job, all in one
    transaction.
  - Nothing waits in memory. A run can sit at `AWAITING_APPROVAL` for days and continue in a new process.
  - The M3 behaviour is unchanged: baseline, fail-first with one retry, guard, rounds, early stop, remaining
    budget per agent, and structured hand-offs.
  - Errors:
    - budget, early stop, rounds exhausted or guard → `NEEDS_HUMAN`;
    - agent, workspace or repo-config errors → `FAILED`;
    - an unexpected exception → `FAILED` with "internal error", traceback in the log; the runner keeps going.
  - A job whose run is no longer in the expected state is marked failed and ignored.
- **Job runner** (`jobs.py`):
  - `serve` loop: at start it recovers jobs left `running` by a dead process (older than
    `jobs.stale_after_seconds`, default 3 h); those runs go to `NEEDS_HUMAN`.
  - `run_until_idle` and `drive`, used by the interactive commands.
- **Interruption**: Ctrl-C during a stage records the stage as interrupted, fails the job and moves the run to
  `NEEDS_HUMAN` ("the workspace may contain partial changes"). Ctrl-C at the approval prompt leaves the run
  waiting.
- **CLI**:

  | Command | What it does |
  |---|---|
  | `db upgrade` | Apply migrations (safe to repeat). |
  | `submit --repo … --task-file …` | Queue a task. |
  | `serve` | Run queued jobs. Ctrl-C once: finish the current stage; twice: interrupt it. |
  | `run --repo … --task-file …` | As in M3 (approval in the terminal), now through the database. |
  | `resume R-x` | Continue a run here: ask for approval if it is waiting, run its queued stages. |
  | `runs` | Recent runs with state and cost. |
  | `show R-x` | Summary, state history, stage results and, if waiting, the plan. |
  | `approve R-x` / `revise R-x --feedback …` / `stop R-x` | Answer a plan from any terminal. |

  If the database cannot be reached, commands say so (password hidden) and print how to start the local one.
  `run`/`resume` still save `var/runs/R-NNNN/run.json` and `plan.md` when a run stops.
- `reporting.py`: summary, history and `run.json` built from the database.
- `store.decide` refuses any decision unless the run is `AWAITING_APPROVAL`. This bug was found by a test
  during M4a and fixed.

### How to run
```bash
docker compose -f docker/compose.dev.yml up -d --wait
uv run rezerv-agents db upgrade
export ANTHROPIC_API_KEY=...            # from M4b: read by the gateway only
uv run rezerv-agents run --repo <repo> --task-file task.md --type bug     # all in one terminal
# or, split across terminals:
uv run rezerv-agents serve
uv run rezerv-agents submit --repo <repo> --task-file task.md --type bug
uv run rezerv-agents show R-0001 && uv run rezerv-agents approve R-0001
```

### Tests (599 total, all passing; no network)
- Database tests use a throwaway `postgres:16` container (testcontainers). Without Docker they are skipped,
  but in CI `REZERV_REQUIRE_DOCKER=1` makes them fail instead (added to `ci.yml`).
- **M4 done-when, part 1** (`test_jobs.py::test_run_survives_a_restart_at_plan_approval`):
  1. Process 1 runs to `AWAITING_APPROVAL` and its engine is disposed.
  2. Process 2 has a new engine, store, runtime and checks. It approves and runs the run to `DONE` using the
     baseline and plan recorded by process 1.
  3. The full event history is checked.
- All 22 M3 pipeline tests now run through the store and job runner. The real-`dotnet` integration tests do too.
- Jobs:
  - revise from another process;
  - Ctrl-C mid-stage → `NEEDS_HUMAN` with nothing left running;
  - a dead worker's job is recovered, a recent one is left alone;
  - a stale job is dropped;
  - a crash in a stage → `FAILED` with the runner alive;
  - `serve` processes the queue and stops.
- Store:
  - sequential and concurrent run numbers;
  - an invalid transition rolls back the whole change;
  - terminal runs cannot move;
  - unknown run fields are refused;
  - approve/revise/stop are refused outside `AWAITING_APPROVAL`;
  - approve without a plan is refused;
  - approval records who approved and queues the Tester;
  - only one of 5 concurrent workers gets a job;
  - `run_after` is respected.
- Schema:
  - migrations match the models;
  - `run_events` is append-only;
  - invalid states are rejected;
  - one active job per run.
- State machine: the happy path, the escapes, terminal states never move, shortcuts refused (skipping
  approval, intake or review).
- CLI: `submit` → `resume` (stops at the prompt) → `show` → `approve` → `resume` → `DONE` → `runs`; then
  `revise` and `stop`, an unknown run, and an unreachable database (password not printed).

### Verified locally
- ruff, mypy `--strict` and pytest all pass, with Docker present (0 skipped).
- The real CLI against `compose.dev.yml`:
  - `db upgrade` run twice;
  - `submit` a manual-only task;
  - `approve` refused in `RECEIVED`;
  - `serve` picked the job up (→ `MANUAL_ONLY`) and stopped cleanly on Ctrl-C;
  - `show` printed the history.

  No model was called; the scratch database was removed afterwards.

### Manual smoke test with the real model: PASSED (2026-12-07, run R-0004)
- `run` through the database on `var/sample-repo` with `tests/fixtures/tasks/midnight-bug.md`, approved at the
  prompt. The run ended **DONE** for **$0.2096**: planning $0.0767, testing $0.0356, coding $0.0285,
  reviewing $0.0689.
- The event history in `show R-0004` is complete: RECEIVED → … → AWAITING_APPROVAL → APPROVED (by the engineer)
  → TESTING → CODING → REVIEWING → DONE.
- Checked by hand:
  - there are two commits (Tester, Coder) and the working tree is clean;
  - `dotnet test` gives 6/6 passed;
  - `dotnet format --verify-no-changes` is clean.
- The Reviewer made one minor comment: nothing tests that a same-time window (20:00–20:00) is still rejected.
  See the open question below.

### Assumptions and decisions (please review)
- **A plan that touches manual-only paths now ends in `NEEDS_HUMAN`**, not `MANUAL_ONLY` as in M3, because §5
  allows `MANUAL_ONLY` only from `INTAKE`. The plan is saved so the engineer can read it.
- Intake loads `.agents/config.yaml` from the source repo, as M3 did. Later stages load it from the run's
  workspace, which has the same commit.
- The context step is not built yet (M9). The run passes through `CONTEXT` to `PLANNING` straight away, so the
  history already has the right shape.
- `stale_after_seconds` defaults to 3 h, longer than any stage should take. If it is too short, a slow but live
  stage could be recovered by another `serve` process.
- The approver's name is the OS user name, until Asana/GitHub identities arrive (M5/M6).
- A local run ends `REVIEWING → DONE` (approved for M4 until PRs exist in M5).

### Open questions
- Still open from M3: should a Coder round started because **checks failed** count against
  `max_review_rounds`? Today every Coder round counts (at most `1 + max_review_rounds` rounds), as in M3.
- The fail-first check rejects any new test that already passes before the change. So the Tester can never add
  **regression guards** for behaviour that must not change (R-0004: same-time windows must still be rejected).
  Should the Tester be allowed to mark some tests as "guard" tests?
  - Guard tests would be exempt from fail-first.
  - They would still have to pass after the change.
  - At least one test must still fail first.

---

## M3: Tester, Coder, Reviewer and the loop (CLI) (2026-12-07)

### What was built
- **`rezerv-agents run --repo <path> --task-file task.md [--type bug|feature|chore] [--title ...]`**
  1. Intake (rules only).
  2. Baseline: the base branch must build and its tests must pass.
  3. Planner, then you answer `Approve? [y/N/revise]` in the terminal.
  4. Tester, then the fail-first check (one retry), then a commit.
  5. Coder, then the guard and a commit, then build, the full test suite and static checks.
  6. Reviewer. If it requests changes, the Coder runs again.

  The result is a **local** `agent/R-NNNN-<slug>` branch with one commit per writing stage. Nothing is pushed.
  The command prints a summary: outcome, branch, commits, tests added, the review, cost per stage and tokens.
  It saves `var/runs/R-NNNN/run.json` and `plan.md`.
  Exit codes: 0 done or cancelled, 1 failed, 3 needs a human (manual-only, checks or review not passing).
- `pipeline.py`: the orchestration.
  - Each agent gets **what is left of `max_cost_usd_per_run`**.
  - Hand-offs between agents are structured outputs only (§12.2):
    - The Coder gets the plan, the test list and the current failures. On later rounds it also gets the review
      issues and/or check failures, but never an earlier conversation.
    - The Reviewer gets the plan, the diff against `base_sha` and the check results, never the Coder's notes.
  - Early stop (§12.4): the same failing tests and the same first error line 3 times leads to `needs_human`.
- `checks.py`: the ground-truth checks (§7.4), run by the service.
  - `RepoCheckRunner` runs the repo's configured `build` / `test` / `static_checks` through the safe command
    runner.
  - Test runs add a **TRX logger**, so each test case's outcome is known exactly. That includes theory cases
    and new-versus-existing tests (compared with the baseline run). The TRX files are deleted after parsing.
  - Pure verdict functions: `baseline_verdict`, `fail_first_verdict`, `pass_verdict`, and
    `guard_changed_paths` (defence in depth: every changed file must be writable by the role and must not be a
    `manual_only` path).
- Agents:
  - `agents/tester.py` validates every AC is covered, that reported tests exist in test-writable files, and that
    the method name is in the file.
  - `agents/coder.py`.
  - `agents/reviewer.py`: read-only; may run only the repo's `static_checks` commands.
  - `agents/intake.py`: the deterministic §7.5 rules, applied to paths in the task text and again to the plan's
    files before approval.
- Prompts: `prompts/tester.md`, `coder.md` and `reviewer.md`. `planner.md` now says not to plan new tests for
  behaviour that already works, because the fail-first check rejects them.
- Schemas: `domain/results.py`.
  - `IntakeResult`, `TestResult`, `CodeResult`, `Review`.
  - A review cannot `approve` with blocker or major issues, and `request_changes` needs at least one issue.
- `domain/run.py`: `RunReport` and `StageRecord`.
- Workspace:
  - `changed_files(since=...)`.
  - `bin/`, `obj/`, `TestResults/` and `.rezerv-results/` go into each clone's `.git/info/exclude`, so build
    output is never committed even if a repo's `.gitignore` misses it.
- `plan` cost line now also shows cache-write tokens. M2's open question is answered: the SDK's usage covers
  the whole session.

### Tests (540 total, all passing; no network)
- **Pipeline (FakeRuntime + scripted checks on a real git workspace)**, covering the §15 list:
  - happy path (two commits, cost per stage, remaining budget passed to each agent)
  - hand-offs, not transcripts
  - plan revise
  - stop leading to cancelled
  - **fail-first rejecting a passing test, then a successful retry**
  - fail-first failing twice leading to needs_human
  - **review rounds exhausted leading to needs_human**
  - request changes, then approve
  - failed checks going back to the Coder (no review of failing code)
  - static-check failure
  - **early stop after the same failure 3 times**
  - **blocked writes refused** (Tester writing source; Coder writing tests, `.env` or `global.json`; Reviewer
    writing, or running non-static commands)
  - **the changed-path guard stopping a run even if a write bypassed the tools**
  - a manual-only task never reaching an agent
  - a plan touching manual-only paths stopping before approval
  - a red base branch stopping before planning
  - **budget exceeded**, both during a call and before the next one
  - invalid output leading to failed
  - an uncovered AC being rejected
- **Checks:** parsing of real TRX output (recorded fixture, cleaned of machine names and paths), build-error
  parsing, test-name matching, and every verdict branch, including the approved compile-error rule
  (bug: rejected; feature: accepted only when every error is in a Tester file).
- **Real dotnet + FakeRuntime** (`tests/integration/test_pipeline_dotnet.py`, runs in CI too):
  - the real fail-first check rejects a test that already passes, then the retry and the fix end `done` on a
    green branch;
  - a bug test that doesn't compile is rejected;
  - a feature test that doesn't compile yet is accepted, and the real `CS1061` error is handed to the Coder.
- **CLI `run`:** approve end-to-end with run.json; Enter/`n`/anything else means stop; revise flow; needs-human
  exit code 3; a missing key fails before anything is created.
- **Agents and schemas:** Tester validation refusals, delimiting of untrusted text, Coder retry inputs, Reviewer
  diff truncation, and all role prompts present.

### Verified locally
- A wiring check of the real CLI with a dummy key went through Intake, then the real baseline (`dotnet build` +
  `dotnet test`: 4 passed), then stopped cleanly at the Planner with "Invalid API key". run.json was saved.
- The worker image builds; `rezerv-agents run --help` works inside it, and all four role prompts are in it.

### Manual smoke test with the real model: PASSED (2026-12-07, run R-0003)
Setup:
```bash
rm -rf var/sample-repo && mkdir -p var
rsync -a --exclude bin --exclude obj tests/fixtures/sample-dotnet-repo/ var/sample-repo/
(cd var/sample-repo && git init -q -b main && git add -A && git -c user.name=dev -c user.email=dev@localhost commit -qm init)
read -s ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY     # never commit or paste the key
REZERV_LOG_LEVEL=WARNING uv run rezerv-agents run --repo var/sample-repo \
  --task-file tests/fixtures/tasks/midnight-bug.md --type bug     # answer y
```
Result: **DONE**. Every stage passed on its first attempt.

**Cost: $0.1923** total, about 1.5 minutes.

| Stage | Cost | Turns | Time | Result |
|---|---|---|---|---|
| Intake | | | | proceed |
| Baseline | | | 2.1 s | 4/4 tests pass |
| Planning (Opus) | $0.0546 | 4 | 20.9 s | 3 acceptance criteria; no regression tests that already pass |
| Testing (Sonnet) | $0.0396 | 6 | 12.1 s | 3 tests, one per AC |
| Fail-first check | | | 1.2 s | 3 new test cases, all failing before the change |
| Coding (Sonnet) | $0.0295 | 5 | 9.2 s | |
| Checks | | | 5.3 s | build OK; 7/7 tests pass; `dotnet format` clean |
| Review (Opus) | $0.0686 | 4 | 12.6 s | approved, no issues |

Tokens: input 20, cache write 29,868, cache read 45,667, output 5,032.

The result on branch `agent/R-0003-…` has two commits: `[agent:tester] … add tests for AC1, AC2, AC3` and
`[agent:coder] … FromLocalTimes rolls the end to the next day when end time is earlier than start`.
- The fix is `var endDate = end < start ? date.AddDays(1) : date;`. It uses a strict `<`, as planned, so a
  window whose end equals its start is still rejected. The XML doc comment was updated and the constructor is
  unchanged.
- I reran `dotnet test` (7/7) and `dotnet format --verify-no-changes` on the branch myself: both pass, and the
  working tree is clean.

**Smoke-test attempt 1 (R-0002, $0.09): cancelled by a bug, now fixed.** The plan was good, and it
deliberately avoided regression tests that already pass. But an Enter pressed while the Planner was working
stayed buffered in the terminal. The approval prompt read it as an empty answer ("N") 3 ms after showing it.
The CLI now discards keys typed while waiting before it asks (`_discard_typeahead`, with regression tests).

### Assumptions and decisions (please review)
1. **Compile errors in fail-first** (approved): bugs must compile and fail at run time; features may fail to
   compile only in the Tester's files.
2. **"Every new test must fail" applies per test case.** A theory with one passing case is rejected. New tests
   are found by comparing with the baseline run, not by trusting the Tester's list, so an unreported passing
   test is still caught.
3. **Baseline before planning:** if the base branch doesn't build or has failing tests, the run stops at
   `needs_human` before any model call, so no money is spent and the Coder isn't blamed for old failures.
4. **Rounds:** at most `1 + max_review_rounds` Coder runs per run (4 with the default 3). A review requesting
   changes and a failed check both use a round. Pending review issues carry over a failed-check round until the
   next review.
5. **Outcomes:** budget, early stop, exhausted rounds, fail-first failing twice and guard violations lead to
   `needs_human`. Agent or SDK errors and invalid output lead to `failed`. Intake `manual_only` and `split`
   both end as `manual_only` (§5).
6. **The Coder commits after every round**, even when checks then fail, so the branch history shows each
   round. Reviews and diffs are always against `base_sha`.
7. **Agent `notes` go to the engineer** (in run.json), not to the next agent, following §6.4 (Coder gets plan +
   failures; Reviewer never gets the Coder's reasoning).
8. **The Reviewer doesn't get the task text** (§6.4 lists plan, diff and check results). The task text is used
   only to choose which rules to load.
9. **Rules for Tester, Coder and Reviewer** come from the areas of the plan's files plus area names in the task
   text.
10. **TRX logging is dotnet-specific.** The frontend (React) milestone will need its own test-result parser.
11. **Cost of a call that hits its budget** is not added to the run total (the SDK raises without a result).
    The M4 gateway meters every call exactly.

### Open questions
- `max_review_rounds` semantics (assumption 4): is counting failed-check rounds against the same limit what
  you want, or should check retries have their own limit?

---

## M2: Runtime and Planner (CLI) (2026-12-07)

### What was built
- **Dependency:** `claude-agent-sdk==0.2.190` (approved). It bundles the Claude Code CLI 2.1.337 (~400 MB). The
  worker image is now ~2 GB in total, including the .NET SDK and Node.
- **`runtime/base.py`:**
  - the `AgentRuntime` protocol, with the §6.1 signature plus two keyword arguments:
    - `command_allowlist`, so the runtime can enforce the allowlist (§6.1 says it must);
    - an optional `validator` for checks beyond the schema;
  - `AgentResult` (output, usage, cost, turns, attempts, transcript paths), `RunBudget`, `Usage`;
  - errors: `AgentRuntimeError`, `AgentOutputError`, `BudgetExceededError`;
  - `validated_run()`: the single implementation of "validate; on invalid output retry once with the validation
    error; then fail". Both runtimes use it, and the cost of both attempts is counted.
- **`runtime/tools.py`:** the only tools agents get: `read_file`, `list_files`, `search_code`, `write_file`,
  `edit_file`, `run_command`.
  - Each enforces the M1 `WritePolicy` or `CommandRunner` in our code.
  - Search and listing skip blocked files, build output and symlinks, so nothing in `.env`, `secrets*` or `.git`
    can leak through a search.
  - Refusals come back to the agent as error results and are recorded.
  - Default per-role tool sets:
    - Planner, Context: read tools only;
    - Reviewer: read tools + `run_command`;
    - Tester, Coder: all six.
- **`runtime/claude_sdk.py`:** `ClaudeSdkRuntime`, the only module that imports the SDK. Enforcement layers:
  1. `tools=[]` disables all built-in tools;
  2. our tools are served through an in-process MCP server, limited to the role;
  3. `allowed_tools` + `permission_mode="dontAsk"`;
  4. a blocking `PreToolUse` hook denies anything outside the role (the SDK's own `StructuredOutput` tool is
     allowed);
  5. `setting_sources=[]`, so a target repo's `.claude/` settings can't add hooks or instructions.

  It also:
  - passes structured output via `output_format` (JSON schema with `$ref`s inlined);
  - takes model, max turns and `max_budget_usd` from config and budget;
  - maps a budget/turn-limit stop to `BudgetExceededError`;
  - saves transcripts as `.jsonl.gz` in `transcripts_dir`, with secrets redacted.
- **`runtime/fake.py`:** `FakeRuntime` with scripted attempts. Scripted tool calls run through the **same**
  `execute_tool`, so refusals are real. It also enforces cost and turn budgets.
- **`domain/plan.py`, `domain/task.py`:** the §6.3 `Plan` schema (unknown keys rejected, unique step and AC IDs,
  at least one step and one AC) and `Task`.
- **`rules.py`:** §9.3 loader. `general.md` is always loaded; an area file only when the task touches that area;
  only `Status: active` rules are kept. Each rule has a `rules/<area>.md#<anchor>` ref.
- **`agents/prompting.py`:**
  - system prompt = role prompt → `AGENTS.md` → rules → repo map (§12.1). It never contains task text, so it is
    byte-identical across tasks (cacheable) and untrusted text can't reach it;
  - untrusted text is wrapped in `<task>` / `<engineer_feedback>` blocks, and closing tags inside it are
    neutralised.
- **`agents/planner.py`:**
  - checks beyond the schema: bugs require `root_cause` with evidence; at least one AC;
  - supports revision (previous plan + feedback) for M3/M4;
  - renders the plan as Markdown.
- **`prompts/planner.md`:** the Planner role prompt.
- **CLI:** `rezerv-agents plan --repo <git repo> --task-file task.md [--type bug|feature|chore] [--title ...]`.
  - Clones a workspace `var/workspaces/R-NNNN` and runs the Planner.
  - Prints Markdown to stdout and a cost/token summary to stderr.
  - Saves `var/runs/R-NNNN/plan.json` and `plan.md`.
  - Requires `ANTHROPIC_API_KEY` (§4, before the M4 gateway) and fails cleanly before creating anything if it's
    missing.
- `tests/fixtures/tasks/midnight-bug.md`: a realistic bug task for the sample repo.

### Tests (439 total, all passing; no network)
- **Planner with FakeRuntime (spec done-when):**
  - a valid `Plan` is produced, and its tool calls really read the workspace;
  - **the Planner cannot write**: `write_file`, `edit_file`, a new file and `run_command` are all refused, the
    file is unchanged, and `git` shows no changes;
  - the Planner can't read `.env`;
  - invalid output → retry with feedback → success; two invalid outputs → `AgentOutputError`;
  - a bug plan without `root_cause` is rejected; a feature plan without it is fine;
  - exceeding the budget raises `BudgetExceededError`;
  - prompt structure: §12.1 order, a proposed rule is excluded, the system prompt is identical across tasks, and
    a hostile task can't close its `<task>` block.
- **Tools:**
  - reads of `.env`, `secrets*`, `.git`, `..` and absolute paths are refused;
  - search never returns blocked content, including through symlinks;
  - the Planner can't write even if a write tool were mistakenly offered;
  - Tester and Coder write rules apply;
  - `edit_file` requires a unique match;
  - extra arguments are rejected;
  - `run_command` is allowlisted.
- **ClaudeSdkRuntime (no API calls):**
  - options: `tools=[]`, `setting_sources=[]`, `dontAsk`, only the role's tools, model, budget, `cwd`, schema;
  - the hook denies `Bash`, `Read`, `Write`, `Edit`, `Grep`, `WebFetch` and other servers' tools, and allows
    the role's tools and `StructuredOutput`;
  - `ResultMessage` → cost, usage and cache tokens; budget subtypes → `BudgetExceededError`;
  - transcripts are gzipped and redacted.
- **CLI:** `plan` with an injected FakeRuntime writes `plan.json`/`plan.md` and keeps the workspace; a missing
  key fails cleanly; a non-git repo is refused.

### Verified against the real SDK/CLI (no model call)
Running `plan` with a deliberately invalid key started the bundled CLI with all our options and got the API's
"Invalid API key" error, which we reported cleanly. The saved transcript's init message shows the agent's tools
were exactly `StructuredOutput, mcp__rezerv__list_files, mcp__rezerv__read_file, mcp__rezerv__search_code`,
with `permissionMode: dontAsk` and model `claude-opus-5-5`.

### Manual smoke test with the real model: PASSED (2026-12-07)
Setup (the fixture folder itself is not a git repo):
```bash
rm -rf var/sample-repo && mkdir -p var
rsync -a --exclude bin --exclude obj tests/fixtures/sample-dotnet-repo/ var/sample-repo/
(cd var/sample-repo && git init -q -b main && git add -A && git -c user.name=dev -c user.email=dev@localhost commit -qm init)
export ANTHROPIC_API_KEY=...        # set in your shell only; never commit or paste it
uv run rezerv-agents plan --repo var/sample-repo --task-file tests/fixtures/tasks/midnight-bug.md --type bug
```
Result (run `R-0001`, `claude-opus-5-5`): **$0.0860**, 4 turns, 1 attempt, 2 tool calls, 0 refusals, 28 s.
Reported usage: input 4 (cache read 4,650) / output 2,671 tokens.

Plan quality was good:
- The root cause correctly names `FromLocalTimes` (same `date` for start and end), with line-level evidence.
- The fix uses a strict `<`, so equal start and end times are still rejected.
- The acceptance criteria cover 23:00–01:00 (ends the next day), a duration of 2 h, and overlap/touching after
  midnight. Regression tests cover equal times and same-day windows.
- Risks (`<=` vs `<`, no windows of 24 h or more, DST) and out-of-scope items are sensible.

**Bug found by the smoke test and fixed:** with the default relative `workspaces_dir` (`var/workspaces`),
`git clone` ran inside that folder with a relative target, so the clone was nested at
`var/workspaces/var/workspaces/R-NNNN` and the run crashed. `Workspace.create` now resolves the workspaces
folder and local source paths to absolute paths first. There is a regression test
(`test_create_with_relative_paths`).

### Assumptions and decisions (please review)
1. **Our own tools instead of the SDK's built-ins** (approved). Enforcement is in our code plus the hook, never
   the prompt.
2. **Interface extension:** `AgentRuntime.run` takes `command_allowlist` and `validator` in addition to the §6.1
   parameters.
3. **Rules before the Context agent exists (M9):** areas are chosen from paths mentioned in the task text and
   from the area name appearing in it (e.g. "reservation" → `reservations`). This is a stopgap.
4. **`similar_patterns` completeness** ("must list every match the context step found") can only be checked once
   the Context step exists (M9). For now the prompt asks the Planner to search for the same pattern itself.
5. **Retries start a fresh agent session** with the validation feedback appended (no conversation carry-over),
   consistent with "hand-offs, not transcripts".
6. **Effort level** is left at the SDK/CLI default; a per-role setting can be added if needed.
7. **Run IDs** are the next free `R-NNNN` in `var/workspaces` / `var/runs` until M4 adds the database.

### Open questions
- Reported token usage looks like it may cover only the final turn (input 4 / cache read 4,650 across 4 turns).
  `cost_usd` comes from the SDK and drives budgets, so it is unaffected. I'll check whether `ResultMessage.usage`
  is cumulative in M3 before we rely on token counts for reporting.
- The bundled CLI loads a user's claude.ai connectors when no API key is set. Our CLI always requires
  `ANTHROPIC_API_KEY`, and the hook denies any non-role tool anyway, but from M4 the gateway token setup should
  keep this in mind.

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
