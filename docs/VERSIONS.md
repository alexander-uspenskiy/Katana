# Katana versions

Newest first. Bump `VERSION` in [factory/version.py](../factory/version.py) with every committed change (patch for
fixes, minor for features); the dashboard header shows it as `vX.Y.Z`.

## 0.8.1
- The Qwen4 (local) plan runs on one local model more cheaply: test, security audit and code review run one after another
  instead of together, the reviewer and security agents use low effort, and the quality gate blocks only on failing tests,
  low coverage and high security findings (open review must-fix items warn) and sends work back to Build once.
  New projects get this plan; existing ones keep their saved plan until changed (`settings.tune_qwen_plan`).

## 0.8.0
- The "create new project" form has a model provider and a plan picker (current project's by default); the new project starts on that
  plan and gets the current project's plans. Removed the "Next scan" and "Updated just now" header pills; the dashboard
  still refreshes in the background every 5 s (Pause stays).

## 0.7.1
- A project with no saved plan starts on the local Qwen plan when the sign-in method is Atom (before, it started on the
  Anthropic plan and every scan aborted with "Not logged in", so the input folder was never read).

## 0.7.0
- Parallel build tasks (`build_parallel`, default off): independent tasks of `docs/tasks.md`, marked by the Architect with
  an indented `- depends: T1, T2` line, are built at the same time (up to `max_parallel`), each in its own git worktree
  and branch of the run workspace. Katana merges the branches in task order and ticks the tasks; a merge conflict sends
  that one task to a single focused redo on the merged tree. Tasks without a `depends` line stay sequential.
- `factory/tools/check_parallel_build.py` exercises the merge, conflict-redo and failure paths with a scripted agent.

## 0.6.0
- Quality gates are language independent: the test command is detected for Python, Node, Go, Rust, Java (maven, gradle),
  .NET, Ruby, PHP, Elixir, Swift, `scripts/test` and Makefile projects; results are read from JUnit XML (written or
  found in the workspace), the summary line of pytest, unittest, node (TAP and spec), jest, mocha, go, cargo, maven,
  dotnet, rspec, phpunit, ctest and xctest, or the exit code. Coverage is read from coverage.py, istanbul, lcov,
  Cobertura, JaCoCo, Go profiles or a printed total, and `npm run coverage` / `make coverage` are run when present.
  A custom test command no longer needs to write JUnit XML.
- Fail closed: a gate fails when the test pass rate cannot be measured (`gates.require_tests`); every unmeasured
  condition is listed under "Not measured" in the gate report and `SUMMARY.md`.
- Preflight after a build (`gates.preflight`): the test command must run before the Test, Security and Review stages
  start, else the Developer gets a short focused fix call; the Tester is told the suite already ran.
- Agents may run the project's test command and the common runners (`gates.agents_run_tests`), which stops the
  permission denials that sent reviewers to hand-tracing code.
- New metric `review_should_fix` (the Reviewer writes `SHOULD_FIX: n`); a failing gate carries the review's
  should-fix items into `docs/gate-report.md` so the rework call fixes them too.
- The Architect's T1 and the Developer's first task must leave a working test command (manifest plus one test).

## 0.5.1
- The Telegram status message shows how long each stage took (build tasks added together, the running stage live as of the
  last update, sleep excluded) and the run's total working time.

## 0.5.0
- New plan **Qwen Small Tasks** (`qwen-small`) for small jobs on the local model: no separate TDD security round, at most
  4 coarse build tasks, concise task text for every stage, medium effort and smaller thinking budgets (2-4k tokens per
  reply). New projects get it with the other plans; `settings.add_small_plan(conf, activate=True)` adds or refreshes it.

## 0.4.4
- Sleep-proof stages: the machine is kept awake while a CLI call runs (`caffeinate` on macOS, SetThreadExecutionState on
  Windows), and any time it still slept is added back to the stage time limit and the stall timer (it used to count
  against both, killing stages after a laptop sleep).
- Dropped model connections are retried without using an attempt: a call that dies on a connection error, or is stopped
  while the CLI was still retrying the API or after the machine slept, waits (30 s, 60 s, ... up to 3 min) and reruns the
  unfinished stages, up to `KATANA_TRANSIENT_RETRIES` (default 5) times per run. History entries get `transient: true`
  and `slept_seconds`; `seconds` no longer includes sleep.

## 0.4.3
- Architect and Developer prompts: Node tests run as bare `node --test` or a quoted glob, never `node --test tests/`, which
  fails with "Cannot find module" on Node 22+.

## 0.4.2
- Chains of commands (`a; b`, `a && b`, `a || b`, pipes) now get through for every agent: the CLI allows a chain when
  every command in it is allowed, so `cat`, `grep`, `echo`, `printf`, `test`, `true` and `git --version` join the
  shared harmless list (redirects outside the workspace stay refused).

## 0.4.1
- The agent model is a free-form field with a dropdown of models used before (this project's plans and runs, the
  aliases and the local model), so any model id can be typed. Replaces the fixed list that showed `Opus → qwen4…`.

## 0.4.0
- Fix: the stall guard no longer kills a long context compaction. Progress lines of one compaction count as progress;
  only repeated compaction starts with no message between them (4) count as a loop.
- Per-agent thinking budget on local plans (Settings → Agents), with defaults that cut reasoning time.
- Build one task at a time (`build_per_task`: auto, on, off): one fresh-context call per task of `docs/tasks.md`,
  then a wrap-up call. Task calls don't count against the stage limit.

## 0.3.2
- Plans are easier to find and manage: a Plan pill in the header (click to open Settings → Plans) and a list of all
  plans with their stages, models and effort, each with Use and edit and Delete, plus New plan.

## 0.3.1
- The dashboard's auth status follows the active plan's provider straight away after a plan switch.

## 0.3.0
- Plans: a project keeps named plans (stages, model and effort per agent, provider). Shipped: Anthropic (Claude with
  effort) and Qwen4 (local, high effort). Add, rename, switch, edit and delete them in Settings → Plans; the active
  plan picks Claude or local Qwen for new runs.

## 0.2.3
- The usage overview no longer counts runs as running when their folder was deleted mid-run: those records show as
  `removed` (their history and tokens stay).

## 0.2.2
- The Architect compares two or three options for the stack and the riskiest parts, picks one with a fallback, and
  writes small tasks (walking skeleton first, a spike next, a `verify` command per task). The Developer builds one
  task at a time, verifies each, and switches to the fallback after two failed attempts.

## 0.2.1
- Local (Atom) model runs no longer loop on context compaction: replies are capped at 24k tokens, compaction starts
  at 60% of the window and thinking is capped at 8192 tokens per reply at the requested effort. Tunable with
  `KATANA_ATOM_MAX_OUTPUT`, `KATANA_ATOM_AUTOCOMPACT_PCT` and `KATANA_ATOM_THINKING_TOKENS`.
- Atom calls send only the agent's own tools (no Cron/Worktree/Workflow tools, skills or MCP servers).
- `head`, `tail` and `sed -n` are allowed for every agent; the developer's allowlist and prompt say so.

## 0.2.0
- Telegram notifications: run events, plus one live status message per run edited as stages start, finish, fail or
  send work back. Bot token in the system secret store.
- Version shown in the dashboard header.

## 0.1.0
- Baseline: BA → Architect → Security → Developer → Tester/Security/Reviewer → quality gate pipeline, deterministic and
  full-auto modes, gates, git publishing, budgets, desktop and Teams notifications, dashboard, background service.
