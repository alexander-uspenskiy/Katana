# Katana

An SDLC factory of autonomous AI agents built on Claude: requirements in, a designed, built, tested, reviewed
and security-audited project out. Phase 0 runs on your own computer with your Claude subscription only: natively
on macOS and Windows, and on Linux on a best-effort basis (see [Platform support](#platform-support)).

- Architecture, options and scaling plan: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## How it works

Katana works on **projects**. A project is a folder holding `input/` (requirement files),
`katana.config.json` (that project's settings, JSON, safe to commit) and `.katana/runs/` (everything a run
generates; keep it out of git). Its logs and a small usage record per run are kept at user level in
`~/.katana/projects/<key>/`, so the token spend of every project can be totalled in one place (the **All projects**
page). Each requirement `.md` file in `input/` becomes a
run that follows the project's **plan**: a list of **phases**, each holding one or more stages
that run at the same time. What starts a run is the project's **trigger**:

| Trigger | What starts a run |
|---|---|
| `folder-interval` | The service scans `input/` every N minutes (10 by default, set in Settings). |
| `folder-watch` | On macOS, launchd starts a scan as soon as `input/` changes, through `WatchPaths`. On Windows the service checks every minute, so a new file is picked up within a minute. The service still rescans every N minutes as a fallback, which also resumes runs paused by a usage limit. |
| `once` | No service. **Run now** in the dashboard, or `orchestrator.py run`, processes what is in `input/` and stops. A requirement submitted in the dashboard starts straight away. |
| `manual` | Nothing starts by itself, not even a submitted requirement. Press **Run now**, or run the CLI. |

The service runs every registered project whose trigger is `folder-interval` or `folder-watch`, each with
its own settings. A scheduled scan leaves a file alone until it has been unchanged for 60 seconds (5 seconds
for `folder-watch`); **Run now** and `run` take files as they are. Files starting with `.` or `_` are drafts
and are never picked up.

The default plan:

```
1 Write TDD (BA) → 2 Refine TDD (Architect) → 3 Validate TDD security (Security) ⟲2 → 4 Build (Developer)
  → 5 { Test (Tester) ∥ Security audit (Security) ∥ Code review (Reviewer) }
  → 6 ◆ Quality gate ⟲4 → done
```

`⟲n` marks a gate: if it doesn't pass, the work goes back to phase n and runs on from there, up to the rework
limit. The next phase starts only when every stage of the current one has finished.

There are two SDLC modes, chosen in Settings:
- **Deterministic:** the classic pipeline. Phases run in plan order, and failed gates loop back.
- **Full auto:** before every step, the Orchestrator agent reads the history and the documents and
  chooses the next stage or stages (several at once, if at most one of them changes code), or `done`.
  Katana refuses `done` until every required gate, including gate steps, has passed after the latest build.

The plan and mode are frozen when a run starts, so editing settings never breaks a run in flight. Old flat
plans, in older project settings or in runs started before phases existed, still load: each stage becomes
its own phase.

### Parallel stages

- Stages of one phase run in threads, each as its own `claude -p` call, at most **Max stages at once**
  (`max_parallel`, default 2) at a time. Every concurrent stage draws on the same subscription usage window,
  so raise it with care.
- Agents are marked in their frontmatter: `writes_code: yes` for the Developer and the Tester, `no` for the
  others, which only write their own report. A phase may hold at most one code-writing stage, and its
  stages need different output documents. Settings refuses a plan that breaks either rule.
- **Worktrees (off by default):** report-only stages normally read the shared workspace while the phase's
  code-writing stage changes it. That is fine for reviews of a finished build, and it keeps one copy of the
  code. With `worktrees` on, each report-only stage in a parallel phase gets a `git worktree` snapshot of the
  workspace (HEAD plus uncommitted changes) taken when the phase starts, and Katana copies its report back.
  Turn it on if reviewers get confused by tests appearing mid-review.
- If one stage hits a usage limit or errors, the others finish, and the next scan reruns only the stages of
  the phase that did not finish.

### Git

With `git.mode` **auto** (the default), a project folder that is already a git repository with at least one
commit (or the folder named in `git.repo`) is the starting point of every run: the workspace is a local clone of it
on the branch `katana/<run-id>`. The clone has no `origin`, so nothing in the workspace can touch your repository.
When the run ends (done, failed or blocked), Katana commits what the agents left uncommitted and fetches the
branch into your repository. Your checkout, current branch and uncommitted files are not touched. The run sees
committed code only; Katana warns in the log when the repository has uncommitted changes. `.katana/` is added to
the repository's local `.git/info/exclude`.

Katana then publishes the branch itself, in your repository and with your own git and gh credentials (agents
never can: the clone has no `origin`). `git.publish` chooses how:

| `git.publish` | What happens to `katana/<run-id>` |
|---|---|
| **pr** (default) | Pushed to `origin`, and a pull request is opened with `gh pr create` (against the host of your `origin`, so GitHub Enterprise works once `gh auth login` is done). Without `gh` the branch is pushed and you open the pull request. |
| **push** | Pushed to `origin`; you open the pull request. |
| **merge** | Merged into the base branch on `origin` (a fast-forward, or a merge commit made in a throwaway worktree) and pushed; your checkout is not touched. Only a run that ends `done` is merged. If the push is refused or there is a conflict, a pull request is opened instead. |
| **local** | Nothing leaves your machine; review the branch and merge it yourself. |

The base branch is your current branch when `origin` has it, else origin's default branch. A run that ends
`failed` or `blocked` gets a draft pull request at most. If the repository has no `origin`, the branch stays
local. The choice is frozen when the run starts, and the result is in the run's summary and log.

`git.publish` can be set for the user (Settings → Git → *My default for all projects*, kept in
`~/.katana/settings.json`) and for a project (`git.publish` in `katana.config.json`). A project's own value always
wins; an empty one ("Use my default") follows the user's, and with neither the default is **pr**. The project's
choice is selectable once the project is a git repository with an `origin`.
Without a repository, or with `git.mode` **off**, a run starts from an empty repository as before.

### Gateways

A **gateway** is a gate step or a stage with pass verdicts: the plan's decision points. Each has a type:

| Type | When its criteria are not met |
|---|---|
| `autonomous` (default) | The work goes back to the gateway's `on fail` stage by itself, up to its rework limit. |
| `manual` | The run stops with the status **needs approval** and waits. In the dashboard you **send it back** (as autonomous would), **approve it anyway** and carry on, or **reject** it, which fails the run, each with an optional note. A gateway that passes never stops. |

The decision is saved in the run's state, and the dashboard starts a scan at once. If one is already running,
the run resumes on the next scan (**Run now**, or the service). A scan never touches a run that is still
waiting, and a notification, with its own toggle, says when one is. Set the type in the graph editor, or
`"gateway": "manual"` on the stage.

### Artifacts

An **artifact** is a document that stages read and write: `{id, title, path, description}` in the project's
`artifacts` list, plus two built in: `requirements` (what Katana took from the trigger) and `code` (the
workspace). A stage lists the artifacts it reads in `inputs` and writes in `outputs`; the document at its own
`output` path is always one of them. Katana tells the agent to read its inputs first and which other documents
to write, and records any input that did not exist yet and any promised output that was not written. In full
auto, the Orchestrator sees each stage's inputs and outputs. The editor warns when a stage reads an artifact
that nothing earlier writes, and refuses stages in one phase that write the same artifact.

### Custom agents

Besides the standard agents in [factory/agents/](factory/agents/), a project can define its own, in
`custom_agents` of its `katana.config.json`: `{title, role, prompt, writes_code, tools}`. Their model and
effort are set like any agent's, and they can be used for any stage. The tool allowlist follows the same
safety rules, and a custom agent's prompt is edited from Settings → Agents → Prompt.

### Quality gates

A **gate step** (`"kind": "gate"`) is a plan step that Katana measures itself, with no LLM call and no
tokens. Each condition has a metric, an operator, a threshold and a severity (`block` or `warn`):

| Metric | Measured from |
|---|---|
| `test_pass_rate` | Runs the test command and reads the result in any language's form: JUnit XML, the runner's summary line, or its exit code |
| `coverage` | A coverage report the test run wrote (coverage.py JSON, istanbul, lcov, Cobertura, JaCoCo, Go profile) or the total the runner printed |
| `security_findings` | Findings at or above a severity: bandit, semgrep or pip-audit when installed, otherwise the Security Engineer's findings table |
| `acceptance_pass` | The share of acceptance criteria the Tester's report marks PASS |
| `review_must_fix` | The Code Reviewer's `MUST_FIX: n` line (or the numbered must-fix items) |
| `review_should_fix` | The Code Reviewer's `SHOULD_FIX: n` line (or the numbered should-fix items) |
| `run_tokens` | Tokens the run has spent so far |

- The default quality gate blocks unless the test pass rate is 100%, coverage is at least 80%, there are no
  high or critical security findings, and the review has no must-fix items.
- **Test and coverage commands** come from Settings. Empty means detect the stack: Python (`pytest --junitxml`, else
  Katana's stdlib runner [factory/tools/unittest_junit.py](factory/tools/unittest_junit.py), under coverage.py when
  installed), Node (`npm test`, or `node --test` with the JUnit and lcov reporters), Go (`go test -coverprofile`),
  Rust (`cargo test`), Java (`mvn test`, `gradle test`), .NET (`dotnet test`), Ruby (rspec), PHP, Elixir, Swift, a
  `scripts/test` script or a Makefile `test` target. Commands may use `{junit}` and `{coverage}` placeholders for files
  to write, but need not: Katana also finds JUnit XML and coverage reports a runner writes on its own (surefire,
  gradle, jest-junit, cobertura.xml, lcov.info ...), reads the summary line of the common runners, and falls back to the
  exit code. A project with a `coverage` script (`npm run coverage`) or a Makefile `coverage` target gets it run.
- A metric that can't be measured, such as coverage with no report, is **unavailable**. The
  **When a gate tool is missing** setting decides whether that warns (default), blocks or is ignored; the gate
  report and `SUMMARY.md` list every unmeasured condition ("Not measured") so a pass is never read as more than it
  measured. The exception is the test pass rate: a gate that cannot tell whether the tests pass fails
  (`gates.require_tests`, on by default). A report that predates the latest build counts as a failure, so a gate
  never passes on stale results.
- **Preflight** (`gates.preflight`, on by default): after a build stage Katana runs the test command once. If it cannot
  run (no command, tool not installed, no tests, failed before reporting) the Developer gets up to two short focused
  calls to fix that before the Test, Security and Review stages start; the Tester is then told the suite already
  ran and writes tests only for criteria that have none. Failing tests are not a preflight problem.
- **Agents run tests** (`gates.agents_run_tests`, on by default, needs `auto_approve_safe`): every agent may run the
  project's test command and the common runners (`npm test`, `pytest`, `go test`, `cargo test`, `mvn test`,
  `dotnet test`, `make test` ...), so a reviewer or auditor can check a claim instead of tracing it by hand.
- When a gate fails, the review's should-fix items are added to `docs/gate-report.md` as "Also fix", so the rework
  call settles them instead of the next review raising them again. A `review_should_fix` condition can also make
  them block.
- On failure, the gate writes `docs/gate-report.md`, every finding merged (failing tests, least-covered
  files, security findings, must-fix items), and sends the work to its `on fail` stage (default: the nearest
  earlier build stage). That stage is told to fix every finding in the report.
- Measurements are kept per gate run in `.katana/runs/<id>/gates/<gate>-run<n>/` (`gate.log`, `junit.xml`,
  `coverage.json`). Test commands run the generated project's code outside the CLI sandbox, with the same
  stripped environment as the agents.

| Path | What it is |
|---|---|
| [factory/orchestrator.py](factory/orchestrator.py) | State machine for both modes; one headless `claude -p` call per stage, phases in parallel threads |
| [factory/gates.py](factory/gates.py) | Gate steps: measures each condition and writes the gate report |
| [factory/agents/](factory/agents/) | One role prompt per agent: BA, Architect, Security, Developer, Tester, Reviewer, Orchestrator |
| [factory/triggers/](factory/triggers/) | Requirement sources: the connector interface and `FolderTrigger` |
| [factory/projects.py](factory/projects.py) | The project registry |
| [factory/dashboard/](factory/dashboard/) | The dashboard page (`index.html`) and the plan graph and its editor (`graph.js`, `graph.css`) |
| [factory/dispatch.py](factory/dispatch.py) | Which projects are due, the background workers that scan them, and the launchd plist |
| [factory/service.py](factory/service.py) | The background service: the launchd agent on macOS, the Task Scheduler task on Windows |
| [factory/plat.py](factory/plat.py) | The platform differences: file locks, the API key store, notifications, the folder dialog, process checks and background workers |
| [factory/budget.py](factory/budget.py) | Token counting for the per-run and daily caps |
| [factory/notify.py](factory/notify.py) | Desktop and Teams notifications |
| [config/defaults.json](config/defaults.json) | Default trigger, mode, limits, parallelism, gate commands, agents, budgets, notifications and plan |
| `~/.katana/projects.json` | The registered projects and the active one |
| `<project>/katana.config.json` | That project's changes to the defaults, written by the setup wizard and Settings tab |
| `~/.katana/auth.json` | How agents sign in: `subscription`, `api_key` or `atom` (plus Atom's address and model). The keys themselves are in the system secret store, not in any file |
| `~/.katana/agents/<name>.md` | Your edited agent prompts, written by Settings → Agents → Prompt. Shared by all projects |
| `<project>/.katana/runs/<id>/` | Per run: `workspace/` (the generated project, its own git repo), `reports/`, `logs/`, `gates/`, `state.json`, `SUMMARY.md` |
| `~/.katana/projects/<key>/logs/` | That project's `factory.log` and `worker.log` (`<key>` is the project folder's name plus a short hash of its path) |
| `~/.katana/projects/<key>/usage/<run id>.json` | The usage ledger: a compact copy of each run's status and per-call tokens, cost, model and agent, rewritten whenever the run is saved. The Usage page is built from it, so it survives a removed or deleted project; it can be rebuilt from `state.json`, and Katana never reads it back |
| `~/.katana/projects/<key>/project.json` | Which folder the key belongs to, so the All projects page can name a project that was since removed from the list |

**User-level state** lives in `~/.katana/` (set `KATANA_USER_DIR` to move it). The first time Katana starts, it
moves `config/projects.json`, `config/auth.json` and `config/agents/` there from the repository.

**Upgrading:** settings used to live in `config/settings.json`. On the first start, Katana moves that file
to `<project>/katana.config.json` for the project folder it named (or this repository), registers that
project, and renames the old file to `settings.json.migrated`.

Projects from before `katana.config.json` are upgraded the first time Katana opens them: `.katana/settings.json`
becomes `katana.config.json`, the `runs/` folder Katana wrote moves into `.katana/`, and the logs (from `logs/` or
`.katana/logs/`) move into `~/.katana/projects/<key>/logs/`. A project's own `runs/` or `logs/` folder is left
alone, and nothing moves while a scan holds the project's lock. Runs from before the usage ledger are added to it
the next time the dashboard or a scan starts.

**Authentication:** Settings → Authentication shows whether the agents can sign in, and how. By default they
use your Claude subscription: before every scan the orchestrator checks `claude auth status` for a subscription
login, and it removes `ANTHROPIC_API_KEY` and other API or provider variables from the agents' environment.
Switch to **Anthropic API key** there and the agents get the saved key instead, billed per token. API keys
(Anthropic, OpenAI, Google Gemini) are saved in your system's secret store under the service `katana`, never in a
file: the macOS login keychain, Windows Credential Manager, or the Linux keyring through `secret-tool` (from the
libsecret-tools package). The dashboard shows only their last four characters. Only the Anthropic key reaches agents, and only in
API key mode. The choice is shared by all projects and saved in `~/.katana/auth.json`.

**Atom (local model):** the third option, **Atom (local model)**, runs the same agents on the model served by your
[Atom](../Atom) project. Katana still launches `claude -p`, but points it at Atom's llama-server through the
Anthropic-compatible `/v1/messages` API (`ANTHROPIC_BASE_URL`, default `http://127.0.0.1:8080`) and maps every Claude
model name to the one local model (default `qwen3.8-27b`). Set the address and model name in Settings → Authentication.
Start Atom first (`ops/start.sh`); before each scan Katana checks `/v1/models` and stops with a clear message if it is
down. No per-token cost, and nothing leaves your machine, but tool use, the `--json-schema` router and long agent runs
are only as good as the local model. Switching back is one click and applies from the next stage.
**Providers, tiers and effort:** the plan keeps Claude's names (`opus`, `sonnet`, `haiku`, effort `low`..`max`), and
[factory/providers.py](factory/providers.py) says what they mean for the sign-in method in use. Under Atom every tier runs
the model chosen in Settings → Authentication (optionally a different running model per tier), the plan and roster show
the real model ("Opus → qwen4-35b-a3b-unc…"), and the Authentication card lists the models Atom can serve, found
through Atom's API (`/api/models`, `/api/llm/context`) or, if that is down, the model server's `/v1/models`, with each
model's context window. **Effort** only has an effect through **Atom's adapter** (`{Atom API}/anthropic`, on by default),
which turns the CLI's `thinking` and `output_config.effort` into the model's `reasoning_effort`; llama-server's own
Messages endpoint ignores them. With the adapter off, Katana does not send `--effort` and the effort controls say so.
`GET /api/provider` returns the current provider description with fresh model discovery.
**Stall guard.** Besides the stage time limit, Katana stops a call that has hung: no assistant or tool message for
`stall_timeout_min` minutes (default 30, scaled like the stage limit, 0 = off), or 10 context-compaction events in a
row with no message between them (a model stuck re-compacting a full context). The stage fails with `stalled: ...`
and is retried, instead of burning the whole stage limit. Gate test output of the form `N passed, M failed` is read as a
summary when a runner writes no JUnit XML.
**Sleep and dropped connections.** While a call runs, Katana holds a sleep assertion (`caffeinate` / SetThreadExecutionState),
and time the machine slept anyway is not counted against the stage limit or the stall guard. A call that fails on a
connection error, or is stopped while the CLI was still retrying the API or after a sleep, is retried after a short wait
without using an attempt (at most `KATANA_TRANSIENT_RETRIES`, default 5, per run); real failures still count toward
`KATANA_MAX_ATTEMPTS`.

A local model is slower and reasons longer, so under Atom Katana makes three changes: a stage may run **3× the configured
stage time limit** (a model at ~40 tokens/s needs it; the Settings card says so), one reply may be up to **64,000
tokens** (`CLAUDE_CODE_MAX_OUTPUT_TOKENS`, at most a third of the slot's window; the CLI's 32k default cut a long
`Write` call off as unparseable JSON, which lost the whole file), and Atom's adapter bounds thinking by effort level
(see Atom's `docs/VERSIONS.md`, 0.36.2).

Katana also tells the CLI the server's real window (`CLAUDE_CODE_MAX_CONTEXT_TOKENS`, read from Atom's `/slots`, 32768 by default): the CLI otherwise assumes 200k for an unknown model and would send prompts a slot cannot hold. Claude Code's own prompt is large, so a stage takes a couple of minutes on a local model; give Atom's server bigger slots (see Atom's `docs/LLM_SERVICE.md`) for long stages.

**Recovery:**
- If a usage limit is hit, the run pauses and resumes on the next scan.
- A stage that errors is retried on the next scan, up to 3 times.
- After a crash, a run resumes from the last finished stage; in a parallel phase, only the unfinished stages rerun.

**Guardrails:** agents run in `acceptEdits` mode inside their workspace. Shell commands are limited to each
agent's tool allowlist, and anything else is denied automatically. An allowlist you edit in Settings is
checked against a safe pattern: built-in tools such as `Read` or `Edit`, or `Bash(command *)` for one named
command. Bare `Bash`, `Bash(*)`, shells, and network or system commands such as `curl`, `ssh`, `rm`, `sudo`, and on Windows
`cmd`, `powershell` or `schtasks`, are refused.

**Agents:** each agent can be switched off in Settings.
- Deterministic mode skips a disabled agent's stages.
- Full auto never offers them to the Orchestrator, and their required gates are waived.
- Settings warns when a gate depends on a disabled agent. You can't disable the Orchestrator in full auto,
  or every agent in the plan.
- **Approve read-only commands** (on by default, `auto_approve_safe`): agents run unattended, so a command outside an
  agent's allowlist is denied with no one to ask. With this on every agent also gets `which`, `command -v`, `ls`, `pwd`,
  `wc`, `git status/diff/log/show/branch` and the interpreters' `--version`, nothing that writes or runs code
  (`SAFE_COMMANDS` in [settings.py](factory/settings.py)). The developer and tester also have `which` and `command -v`
  in their own allowlists.
- Three presets set every agent's model and effort in one click, and you can adjust each agent afterwards:
  - **Fast:** Sonnet and Haiku at low effort.
  - **Balanced:** the shipped defaults: Opus for design and review and Sonnet for building and testing, every agent at high effort.
  - **Max quality:** Opus at high or xhigh effort.

**Budgets** (off by default) count every token type, as the Overview's Spent tokens does:
- **Token cap per run:** a run that reaches it fails, with the reason in its details.
- **Daily token cap:** when all runs together reach it, the factory pauses until midnight. Raising the cap
  lifts the pause on the next scan.
- A stage that crosses either cap is stopped within a few seconds, rather than when it finishes.
- **Pause when usage is near the limit:** when the CLI warns that the subscription window is nearly used up,
  the run pauses after the current stage and resumes after the window resets.

**Notifications:** a desktop notification (macOS Notification Center, a Windows toast, or `notify-send` on Linux) when a
run is done, failed, blocked, paused or needs approval, with a toggle for each event. If you add a Teams incoming-webhook URL, which must be an https URL on `webhook.office.com`,
`logic.azure.com` or `powerplatform.com`, Katana also posts a card there. Nothing is sent to Teams
without one.

**Telegram:** create a bot with @BotFather, send it a message, then enter your chat id (a number, or `@channel`) and
the bot token under Settings → Notifications. The token is kept in the system secret store, never in
`katana.config.json`. Run events (done, failed, blocked, paused, approval) arrive as messages, using the same toggles as
above. With "live step-by-step status" on (the default), Katana also keeps **one silent message per run** and edits it
as stages start, finish, fail or send work back: ⏳ running, ✅ done, ↩️ gate sent work back, ❌ error, ⏭ skipped, ⬜ not
started. Each stage shows how long it took (a build's tasks added together; the running stage as of the last update;
time the machine slept excluded) and the header shows the run's total working time. Nothing is sent to Telegram until both the chat id and the token are set.

## Local model speed and stability

On the local (Atom) model decode speed is the limit, so Katana avoids waste:

- **Build one task at a time:** with `build_per_task` on (Auto: local model only), the Build stage runs one call per
  task of `docs/tasks.md`, each with a fresh context, then a short wrap-up call that writes the dev notes. A run that
  stops partway resumes at the first unticked task. A task that is still unticked after two calls fails the stage.
- **Parallel build tasks:** with `build_parallel` on (default off; Settings → "Build independent tasks of the task plan in
  parallel") and `build_per_task` active, the Build stage runs up to `max_parallel` tasks at once. The Architect marks
  dependencies in `docs/tasks.md` with an indented `- depends: T1, T2` line (`- depends: none` for no dependency); a task
  without the line waits for every task before it, so old plans stay sequential. Each running task gets its own git
  worktree and branch (`katana-task/<id>`) of the workspace, started from the merged tree. When a task finishes, Katana
  merges its branch into the workspace branch (in task order when several finish together), ticks the task in
  `docs/tasks.md` itself (agents are told not to edit it) and starts the tasks that were waiting. A merge conflict is
  undone and that one task gets a single focused redo on the merged tree; it is never overwritten silently. A failed
  task lets the running ones finish and merge, then ends the stage; a resumed run discards unmerged task worktrees and
  redoes those tasks. The wrap-up call and one code-writing stage per phase are unchanged. Proof with a scripted agent:
  `python3 factory/tools/check_parallel_build.py`.
- **Thinking budget:** each agent in a local plan has a thinking budget (tokens per reply, 0 = off), set in
  Settings → Agents. Defaults: Developer and Tester 3072, BA 4096, Architect, Security and Reviewer 6144.
- **Stall guard:** a context compaction streams its summary in many progress lines. Those count as progress, and only
  compactions that start again and again with no message in between (4) count as a loop.

## Plans

A **plan** is a named set of stages (the pipeline), the model and effort of every agent, and the provider that serves
those models. Plans belong to the project (`plans` and `active_plan` in `katana.config.json`), so each project can keep
several and switch between them in Settings → Plans.

- **Anthropic** runs on Claude (alias models such as Opus and Sonnet, with effort) by your subscription or API key.
- **Qwen4 (local)** runs every agent on the local Qwen model through Atom, at high effort, except the reviewer and security
  agents (low). Test, security audit and code review run one after another, and the quality gate blocks only on failing
  tests, low coverage and high security findings (open review must-fix items warn), with one rework loop.
- **Qwen Small Tasks** (`qwen-small`) is the local plan for a small job: no separate TDD security round (the audit after
  the build covers it), at most 4 coarse build tasks, concise task text, medium effort and thinking budgets of 2-4k
  tokens. Use it when the requirement fits one small app; keep Qwen4 (local) for larger work.
- The active plan decides the provider for new runs, whatever the global sign-in method is (a Claude plan never uses
  Atom, a local plan always does). Atom's address and model are still set under Authentication.
- **Add** copies the current plan, **edit** by changing its name, provider, stages and agents and pressing Save, and
  **delete** removes the plan (one always stays). A project from before plans gets the plans above, made from its
  current stages and agents.

## Dashboard

```bash
python3 factory/dashboard.py
```

Then open http://127.0.0.1:8787. With no project selected it opens on the **start screen**: your recent
projects, a path field with **Browse…** (the native folder dialog), **Open project**, and
**Create new project**, which makes the folder with `input/` and `.katana/` inside.
`--home DIR` opens a folder directly. On Windows, use `python` in place of `python3`.

Once a project is open, the project name in the top bar switches between recent projects, and every tab
follows the project you pick. The top bar also has:
- **+ Requirement:** paste a title and markdown, and it is saved as `input/<title>.md`.
- **Run now:** starts a scan of this project in the background. The project's lock prevents a second scan
  while one is running.

When a project is opened for the first time, a **setup wizard** walks you through its settings: Mode,
Agents preset, Budgets, Service and Done. Nothing is saved until you press Finish, and Skip setup keeps
the defaults. Run it again from Settings → Run setup again.

The project's tabs refresh every 5 seconds:
- **Overview:**
  - Factory status and key figures, including today's token use against the daily cap.
  - **Spent tokens** over time, filterable by model, effort, project and time range, and stacked by token
    type or by model.
  - Live agents (one card per stage running now, including a gate being measured), the agent roster and the
    runs table, with a pipeline track per run: parallel stages share a dashed group, gates are diamonds.
  - The activity timeline, with a sub-lane per concurrent stage, tokens by model and by agent, models and
    effort, the queue and the log.
  - Run details include a **Gates** tab: every gate run with each condition's measured value and result.
- **All projects:** the token spend of your whole account, across every project, including projects since removed from
  the list. Totals (tokens by type, today, API-equivalent value) always cover all projects. The **Projects** table
  has a checkbox per project (and **Only** to look at one alone); the chart, the by-model and by-agent
  breakdowns, and the run list below it follow that selection, with the same model, effort and time-range
  filters as the Overview. The selection is remembered in the browser. Reachable without an open project.
  The Overview itself stays per project; with two or more projects it shows a one-line all-projects summary at
  the top that links here.
- **Plan:** the plan as a graph: one column per phase, stages stacked when they run together, gateways as
  diamonds, and every **feedback loop** drawn as a line back to the stage it returns to, labelled with its type
  and limit (`used/max` for a run). Each stage shows the artifacts it reads (↓) and writes (↑); click one to
  highlight who writes and who reads it. Pick a run to see its live progress, and in full-auto mode the path
  the Orchestrator took. A run waiting at a manual gateway shows a banner with **Review…** on every tab. Below,
  every stage's agent, model, effort, task, output and gate, grouped by phase.
  - **Edit plan** opens the graph editor on the current plan (a run's plan is frozen). The **+** in each gap
    inserts a step or an autonomous or manual gateway there; **+ step in parallel** adds to a phase. Select a
    node or click a loop label to edit it in the side panel: title, agent (standard or your own), task,
    reads and writes, the gateway type, passing verdicts or criteria, **where failed work goes back to**
    (a list, or **Pick on the graph**), max loops, phase and order. The **Artifacts** tab manages the documents and
    the **Agents** tab creates agents. Every change is checked by the server as you edit, so a loop that goes
    forward, an unknown artifact, or a stage reading something nothing earlier writes is flagged on its node and
    in the problem list. Undo and redo are available, and **Save plan** applies it to new runs.
- **Settings:** grouped sections with a side navigation (a scrolling row on phones), and one save bar for
  all of them:
  - **Project:** the project name and folder, **Switch project**, the **trigger** (with the scan interval
    for `folder-interval` and the fallback interval for `folder-watch`), the SDLC mode, and the limits on
    rework loops, stages per run, stage time and stages at once.
  - **Agents & plan:**
    - Presets, and for each agent its model, effort, an on/off switch and its tool allowlist.
    - Each agent's prompt can be viewed and edited. A saved prompt is written to `~/.katana/agents/<name>.md`
      and takes effect immediately; **Reset to default** deletes it.
    - Gate settings: test and coverage commands, what a missing tool means, where security findings come
      from, and per-stage worktrees.
    - The plan editor (also as forms; the graph editor above is the richer one): add phases, add a parallel stage to a phase, move a stage to another phase, reorder
      phases and stages, change each stage's agent, task, output and verdict gate, and edit a quality gate's
      conditions.
  - **Limits & alerts:** budgets and notifications, with a test button.
  - **System:**
    - Whether the service is installed and running, with Install, Start, Stop and Uninstall buttons. These
      act immediately. The service is a launchd agent on macOS and a Task Scheduler task on Windows; Linux has none.
    - The last 20 lines of `~/.katana/logs/launchd.log`.

The server listens on localhost only. Every change, including settings, prompts, service actions and test
notifications, needs a JSON POST with a custom header, so other web pages can't make them. The dollar figures are the API-equivalent list price; your subscription is what
is billed.

## Platform support

Katana runs natively on macOS and Windows. Linux works on a best-effort basis. The platform differences live in
[factory/plat.py](factory/plat.py) (file locks, API key store, notifications, folder dialog, background workers)
and [factory/service.py](factory/service.py) (the background service).

| | macOS | Windows | Linux (best effort) |
|---|---|---|---|
| Background service | launchd agent (`scripts/install-service.sh`) | Task Scheduler task `Katana` (`scripts\install-service.ps1`) | None: run `watch` instead |
| Folder-watch trigger | Starts a scan as soon as `input/` changes | Picked up within a minute | Only while `watch` runs |
| API key store | Login keychain | Windows Credential Manager | Keyring through `secret-tool` |
| Notifications | Notification Center | Windows toast | `notify-send` |
| Folder dialog | Native macOS dialog | Windows folder picker | `zenity`, or type the path |

On every platform you need Python 3.8 or newer (Katana uses only the standard library, so there is nothing to
install with `pip`), git, and the `claude` CLI signed in with your subscription.

**Running on Windows:**

```powershell
python factory\dashboard.py
python factory\orchestrator.py run --project C:\Users\you\Projects\my-app
scripts\install-service.ps1
```

- The CLI: install the native Claude Code build, so that `claude.exe` exists. Katana looks for `claude.exe` on
  `PATH` and in `~/.local/bin` first. If it finds an npm `claude.cmd` shim, it runs the `claude.exe` in that
  package's `node_modules` folder instead, so prompts never pass through `cmd.exe`.
- The service is a Task Scheduler task called `Katana`. It runs `orchestrator.py dispatch` every minute through
  `pythonw`, so no console window opens. It runs only while you are logged in, and scans missed while the PC
  sleeps run once when it wakes. If PowerShell won't run the script, `python factory\service.py install` does
  the same. Run the install again if you move the Katana folder.
- `~/.katana` means `C:\Users\<you>\.katana`.

**Running on Linux:** there is no background service yet, so run `python3 factory/orchestrator.py watch` in a
terminal. Install `secret-tool` (libsecret-tools) to store API keys, `notify-send` for desktop notifications, and
`zenity` for the folder dialog.

**Agent shell tools on each platform:**

- Agents get shell access only through narrow `Bash(command *)` entries in the `tools:` line of each agent file in [factory/agents](factory/agents). The tool check in [factory/settings.py](factory/settings.py) (`tool_problem`) rejects bare `Bash`, `Bash(*)`, shells and `PowerShell(...)` entries on every platform, and `powershell` and `pwsh` are on its unsafe-command list. So agents have no PowerShell tool on any platform; they use Bash entries.
- On Windows, Claude Code runs those Bash commands in Git Bash, which comes with Git for Windows (install it first). Write agent prompts and allowlists in POSIX syntax.
- `python3` is often not on `PATH` on Windows, where the interpreter is `python`, so `Bash(python3 *)` entries do not match there. The architect allows both `Bash(python3 --version)` and `Bash(python --version)`. The developer, tester and general agents list only `Bash(python3 *)`. On Windows, add `Bash(python *)` to that agent's tool allowlist in Settings → Agents & plan in the dashboard. Katana does not add it for you. A `tools:` line in `~/.katana/agents/<name>.md` has no effect on the allowlist, because that file only overrides the prompt.
- Commands the allowlist does not cover, such as `sed -i`, are denied automatically in headless runs, because nobody can answer a permission prompt. So are compound commands with an unlisted part, such as `cat > file <<EOF`. The developer agent is told to create and change files with the Write and Edit tools instead. A command that uses a shell variable, such as `$LOCALAPPDATA`, also needs approval and is denied.
- The architect, which does not write code, may run only version probes (`node --version`, `npm --version`, `python3 --version`, `python --version`) and `ls`, so it can check the toolchain before it writes the design.
- Katana's own code is platform-neutral Python that uses `pathlib` and UTF-8 explicitly. The platform differences stay in [factory/plat.py](factory/plat.py) and [factory/service.py](factory/service.py).

## Service

```bash
python3 factory/orchestrator.py run --project ~/Projects/my-app
```

processes that project's current input now and exits. Without `--project` it uses the active project.
This works for every trigger and is how `once` and `manual` projects run from a terminal or a script.

```bash
python3 factory/orchestrator.py tick
```

scans every `folder-interval` and `folder-watch` project now, one after another.

```bash
python3 factory/orchestrator.py watch
```

does the same in the foreground, scanning each project when it is due.

```bash
python3 factory/orchestrator.py status --project ~/Projects/my-app
```

lists a project's runs and where each one is.

```bash
scripts/install-service.sh
```

installs the background service on macOS, a launchd agent that runs while you are logged in. It generates the
plist from `~/.katana/projects.json`:
- Every minute, launchd runs `orchestrator.py dispatch`, which starts a background worker for each project
  that is due. A long run in one project never holds up another.
- `WatchPaths` lists the `input/` folder of every `folder-watch` project, so a new file starts a scan
  straight away.

Run the script again after adding a `folder-watch` project. When the service is installed, the dashboard
does this for you whenever the watched folders change. `scripts/uninstall-service.sh` removes the service.
Settings → Service runs the same scripts, and starts or stops the agent with `launchctl`.

On Windows, run this in PowerShell instead:

```powershell
scripts\install-service.ps1
```

installs a Task Scheduler task named `Katana` that does the same job every minute. Windows has no `WatchPaths`,
and each check reads the project list itself, so a new project needs no re-install. `scripts\uninstall-service.ps1`
removes the task; runs and input files are kept. Settings → Service runs the same install and uninstall, and
starts or stops the task with `schtasks`.

`python3 factory/service.py install|uninstall|start|stop|status` does the same from the command line on macOS
(`python` on Windows).

Environment variables: `KATANA_DISPATCH_INTERVAL` (60 s; on Windows it is rounded to whole minutes),
`KATANA_MAX_ATTEMPTS` (3), `KATANA_BUDGET_POLL` (how often a running stage is checked against the token caps,
5 s), `KATANA_CLAUDE_BIN` (path to the CLI), and `KATANA_HOME`, which pins the dashboard and the orchestrator to
one project folder for testing.

The orchestrator finds the CLI on `PATH`, then in `~/.local/bin`, then uses the copy bundled with the
Claude desktop app (macOS). A standalone install is more stable for the service:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

On Windows, see [Platform support](#platform-support) for the native build.

The laptop or PC must be awake for scans to run, and on Windows you must be logged in. Scans missed while it sleeps
run once when it wakes.

## Connectors

A trigger's connector is where requirements come from and where results go back to. The orchestrator
talks to a source only through four calls on a `Trigger` subclass, defined in
[factory/triggers/base.py](factory/triggers/base.py):

| Call | What it does |
|---|---|
| `fetch()` | Lists the items waiting, without taking them. |
| `claim(item, run_dir)` | Takes one item so no other scan gets it, and writes `requirements.md`. |
| `ack(item, run)` | Confirms to the source that the run has started. |
| `report(run, summary)` | Sends the outcome back once the run is done, failed or blocked. |

Each run records where it came from in `state.json` as `origin`, so `report()` still works after a
restart. `FolderTrigger` is the only connector today: it claims by moving the file out of `input/`, and
its report is the run's `SUMMARY.md`.

Planned connectors would plug in like this; they are not built yet:
- **Jira:** `fetch()` polls a JQL query such as `status = "Ready for Katana"`. `claim()` transitions the
  issue to *In Progress*, and only a successful transition counts as a claim. `ack()` comments the run
  id. `report()` comments the summary and transitions the issue to *Done*, or to a status such as
  *Needs input* for a failed or blocked run.
- **Confluence:** `fetch()` runs a CQL search for pages labelled `katana-ready`. `claim()` swaps the label
  for `katana-claimed` and exports the page as markdown. `report()` adds a page comment and labels the
  page `katana-done` or `katana-failed`.

A new connector registers its trigger type in `CONNECTORS` in
[factory/triggers/__init__.py](factory/triggers/__init__.py) and adds its fields to `settings.validate()`.
Credentials belong in the system secret store (see [factory/plat.py](factory/plat.py)), not in a settings file.
