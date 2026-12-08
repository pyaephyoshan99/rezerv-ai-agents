# Setting up rezerv-agents for a pilot

This guide connects rezerv-agents to a product repo, GitHub and Asana. Everything is configured through
environment variables (or a YAML file passed with `--config`). **No code changes are needed.**

Start with a **sandbox** GitHub repo and a **sandbox** Asana project. Switch to `rezerv-backend` only after the
sandbox test (step 6) passes.

Setting names below are environment variables: `REZERV_` + section + `__` + key. In a YAML settings file the
same keys are nested, for example `github: {app_id: ...}`. Secrets are **only** environment variables (or your
secret store). Never put them in a settings file, the code, a ticket or a chat.

## 0. Requirements

On the machine that runs the service:
- Python 3.12 and [uv](https://docs.astral.sh/uv/);
- .NET 8 SDK, for the target's builds and tests and for the Roslyn indexer;
- PostgreSQL 16. For local use: `docker compose -f docker/compose.dev.yml up -d`;
- network access to the Claude API, GitHub, Asana and NuGet.

```bash
uv sync
uv run rezerv-agents db upgrade
```

## 1. Prepare the product repo

Each target repo needs an `.agents/` folder on its base branch:

```
.agents/
  AGENTS.md         # what the repo is, its layout and conventions (written for the agents)
  config.yaml       # commands, path rules, risk rules, budgets, areas
  rules/general.md  # team rules; can start almost empty
  evals/tasks.yaml  # past tasks for evals; start with "tasks: []"
```

Copy `tests/fixtures/sample-dotnet-repo/.agents/` as a starting point and adjust `config.yaml`:

| Key | What to set |
|---|---|
| `base_branch` | the branch PRs target, for example `main` |
| `build`, `test`, `static_checks` | your real commands, for example `[["dotnet", "build", "--nologo"]]` |
| `commands.allowed` | the only commands agents may run (prefixes) |
| `paths.tester_can_write` | where tests live |
| `paths.coder_cannot_write` | usually the test folders |
| `paths.blocked` | anything agents must never read |
| `risk.manual_only` | paths that always need a human, for example payments, auth, migrations |
| `risk.max_files_changed` | larger tasks are asked to be split |
| `budget` | max cost per run (USD), review rounds, turns per agent |
| `areas` | one entry per main folder, used to pick which rules apply |

Check it from a local clone:

```bash
uv run rezerv-agents validate-config --repo ../rezerv-backend
uv run rezerv-agents index --repo ../rezerv-backend   # optional: builds the symbol index once
```

Commit and push `.agents/` to the repo's base branch.

## 2. Connect GitHub

### 2.1 Create the GitHub App
1. In the organisation settings, create a GitHub App with:
   - **Repository permissions:** Contents read/write, Pull requests read/write, Issues read/write, Checks read.
     Metadata read is added automatically.
   - **Events:** Issue comment, Pull request.
2. Install it **only** on the pilot repo(s).
3. Generate a private key (`.pem`). Keep it **outside** every repository, readable only by the service user.

### 2.2 Protect the branch
On each pilot repo's base branch: require CI to pass and 1 human approval, and do **not** let the App bypass
these rules. Agents open draft PRs only; a person always merges.

### 2.3 Settings
```bash
export REZERV_GITHUB__APP_ID=123456                             # the App's ID
export REZERV_GITHUB__REPOS='["rezerv/rezerv-backend-sandbox"]'  # owner/name of every pilot repo
export REZERV_GITHUB__ALLOWED_USERS='["alice", "bob"]'           # GitHub logins allowed to use /agent fix, /remember
```

### 2.4 Secrets
```bash
export GITHUB_APP_PRIVATE_KEY_FILE=/secure/path/app.private-key.pem
export GITHUB_WEBHOOK_SECRET=<a long random string>
read -s ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY             # used only by the LLM gateway
```

### 2.5 Webhooks
GitHub must be able to reach the service.

- **Hosted:** set the App's webhook URL to `https://<your-host>/webhooks/github` with the same secret as
  `GITHUB_WEBHOOK_SECRET`.
- **Local testing:** forward the events with the GitHub CLI while `serve` runs:

```bash
gh extension install cli/gh-webhook   # once
gh webhook forward --repo=rezerv/rezerv-backend-sandbox --events=issue_comment,pull_request \
  --url=http://127.0.0.1:8788/webhooks/github --secret="$GITHUB_WEBHOOK_SECRET"
```

Unsigned deliveries are refused (401) by design. Only one person at a time can forward a repo's webhooks.

## 3. Connect Asana

### 3.1 Bot user
Create a dedicated Asana user (for example "Rezerv Agents"), add it to the pilot project, and create its
personal access token.

### 3.2 Custom fields
Create these fields and add them to the project:

| Field | Type | Options |
|---|---|---|
| **Agent status** | single-select | exactly: `Ready for agent`, `Planning`, `Plan ready`, `Testing & coding`, `In review`, `PR open`, `Done`, `Needs human`, `Cancelled` |
| **Repo** | single-select | one option per repo, for example `Backend` |
| **Risk** | single-select | `Low`, `Medium`, `High` |
| **Run ID** | text | |
| **Task type** (optional) | single-select | `Bug`, `Feature`, `Chore` |

### 3.3 IDs
Collect the GIDs of:
- the workspace and the project;
- each field. Find them in the project's "Customize" menu, or with
  `GET /projects/<project gid>?opt_fields=custom_field_settings.custom_field.name`;
- the pilot users. Only they can start runs, approve, revise, stop and `/remember`.

### 3.4 Settings
```bash
export REZERV_ASANA__WORKSPACE_GID=...
export REZERV_ASANA__PROJECT_GID=...
export REZERV_ASANA__FIELDS='{"agent_status": "<gid>", "repo": "<gid>", "risk": "<gid>", "run_id": "<gid>"}'
#   add "task_type": "<gid>" if you created the optional field
export REZERV_ASANA__ALLOWED_USERS='["<user gid>", "<user gid>"]'
export REZERV_ASANA__REPOS='{"Backend": "rezerv/rezerv-backend-sandbox"}'   # Repo option -> GitHub repo
```
Every repo in `asana.repos` must also be in `github.repos`.

### 3.5 Secret
```bash
export ASANA_ACCESS_TOKEN=...   # the bot user's token
```

## 4. Start the service

```bash
uv run rezerv-agents db upgrade
uv run rezerv-agents asana check     # fix every PROBLEM line before going on
uv run rezerv-agents serve           # jobs, LLM gateway, GitHub and Asana webhooks, Asana sync
```

Asana sends webhooks only to a **public HTTPS** address:

- **With a public address** (a reverse proxy or tunnel in front of `127.0.0.1:8788`), while `serve` runs:
  ```bash
  uv run rezerv-agents asana webhook create --target https://<public-host>/webhooks/asana
  ```
- **Without one,** poll Asana instead. No webhook is needed:
  ```bash
  uv run rezerv-agents serve --asana-poll
  ```

The Agent Console (approvals, runs, rules, kill switch) runs on the same machine. It is localhost only until
SSO is set up:

```bash
cd console && npm ci && npm run build && cd ..   # once, and again after pulling Console changes
uv run rezerv-agents console                     # http://127.0.0.1:8790/
```

Plans waiting for approval are in the Approvals queue, beside the selected plan. Each plan has its own link
(`#/approvals/R-0042`) that you can share with the other approvers.

## 5. Budgets and the kill switch

- **Per run:** `budget.max_cost_usd_per_run` in the repo's `.agents/config.yaml`.
- **Daily and monthly limits** for all runs together: `REZERV_GATEWAY__DAILY_USD` (default 50) and
  `REZERV_GATEWAY__MONTHLY_USD` (default 500).
- **How the cap works:** before each model call, the gateway reserves the most the call could cost (its prompt
  estimated from the request size, plus `max_tokens` of output). If that doesn't fit in what is left of the run,
  daily or monthly budget, the call is refused. Calls in flight count until they finish, so parallel calls
  can't overspend together. The agents ask for at most 32,000 output tokens a call
  (`REZERV_GATEWAY__WORKER_MAX_OUTPUT_TOKENS`), so an Opus call reserves about $0.70. Near the end of a
  budget, a call can be refused even though its real cost would have fit.
- **Stop every model call immediately:** `uv run rezerv-agents kill-switch on`, or the button in the Console.
  Turn it off with `kill-switch off`.

## 6. Sandbox test (do this before the real repo)

1. In Asana, open a task in the sandbox project. Set **Repo** to `Backend`, then set **Agent status** to
   **Ready for agent**. Expect:
   - the status moves to Planning, then Plan ready;
   - **Run ID** is filled in;
   - a comment with the plan summary appears.
2. Comment `/approve v1` (the plan comment shows the version to use). Expect Testing & coding, In review, then
   **PR open**, with the PR link as a comment. After a `/revise`, approving needs the new version
   (`/approve v2`); an older version is refused and nothing happens.
3. On the draft PR:
   - comment `/agent fix <instruction>`. Expect a reply, a new commit and an updated PR description;
   - comment `/remember <rule>`. Expect a rule proposal on the Console's Rules page.
4. Merge the PR. Expect **Done** in Asana.
5. From a user who is not on the allowlists, set **Ready for agent** on another task, or comment `/approve`.
   Expect a polite refusal, and nothing else happens.

When all of this works, add the real repo:
1. push `.agents/` to it;
2. install the App on it;
3. add it to `github.repos` and as a **Repo** option in `asana.repos`;
4. restart `serve`.

## Troubleshooting

| Symptom | Check |
|---|---|
| Nothing happens in Asana | Does `asana check` show problems? Is the user on `asana.allowed_users`? Is the webhook created, or is `--asana-poll` on? |
| "not a directory (to use a GitHub repo, list it in github.repos)" | The repo name must match `owner/name` exactly in both `github.repos` and `asana.repos` |
| Webhook 401s | `GITHUB_WEBHOOK_SECRET` must match the secret set on the App or in `gh webhook forward` |
| Run stops with "base branch is not green" | The repo's own build or tests fail on the base branch. Fix those first |
| Run stops with `NEEDS_HUMAN` "budget exceeded" | Raise the run budget in `.agents/config.yaml`, or check the daily limit |
| Setting **Ready for agent** again does nothing | A task has at most one active run. Finish or `stop` the active run first |
| Webhook 413s | The body was over 5 MB; GitHub and Asana events are far smaller, so check what is sending it |
| The Console says "The Console UI is not built" | Build it first: `cd console && npm ci && npm run build` |
| A run reports no symbol index | The .NET SDK or NuGet isn't reachable from the service. The run still plans, without context |

More detail on each part: `PROGRESS.md` (sections M4b, M5, M6, M7, M9a) and `BUILD_SPEC.md` (sections 8, 9
and 11).
