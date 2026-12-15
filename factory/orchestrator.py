#!/usr/bin/env python3
"""Katana orchestrator.

Takes requirements from each registered project's trigger (its input/ folder today; see factory/triggers/)
and drives each one through the plan in that project's katana.config.json, calling the Claude Code CLI
headless on the user's subscription.

- deterministic mode: runs the plan's phases in order. The stages of a phase run at the same time (up to
  max_parallel); the next phase starts when all of them have finished. A failed gate sends the work back
  to its 'on fail' stage.
- auto mode: the Orchestrator agent picks the next stage(s) each time; required gates must pass before done.
- disabled agents: their stages are skipped (deterministic) or never offered to the Orchestrator (auto).
- budgets: a token cap per run fails the run; a daily token cap pauses the factory until midnight.

Gate steps (`"kind": "gate"`) are measured by Katana itself, with no LLM call: see gates.py.

A gate step or a stage with pass verdicts is a gateway. An autonomous gateway sends failed work back by
itself; a manual one stops the run in the `approval` status and waits for a person to approve, send back or
reject (the dashboard records the answer in the run's state, and the next scan carries on).

    python3 factory/orchestrator.py run [--project PATH]   # process the current input now, then exit
    python3 factory/orchestrator.py tick      # scan every folder-interval and folder-watch project now
    python3 factory/orchestrator.py watch     # scan those projects when due, in the foreground
    python3 factory/orchestrator.py dispatch  # what the service runs: a background worker per due project
    python3 factory/orchestrator.py status [--project PATH]   # list runs
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import auth
import budget
import dispatch
import gates
import gitrepo
import ledger
import notify
import plat
import projects
import settings
import streamlog
import triggers

MAX_ATTEMPTS = int(os.environ.get("KATANA_MAX_ATTEMPTS", "3"))
WATCH_SETTLE_SECONDS = 5  # folder-watch: a new file must be unchanged this long before it is claimed
WATCH_WAIT_SECONDS = 30   # ...and a watch scan waits at most this long for it
SETTING_SOURCES = os.environ.get("KATANA_SETTING_SOURCES", "project")

LIMIT_PATTERN = re.compile(
    r"usage limit|rate limit|limit reached|hit your limit|quota|overloaded|\b429\b", re.I)
# Warnings that the subscription window is nearly used up (CLI stderr; rate_limit_event status in stream-json).
NEAR_LIMIT_PATTERN = re.compile(
    r"approaching (your |the )?(usage |rate )?limit|close to (your |the )?(usage )?limit|allowed_warning", re.I)
NEAR_LIMIT_UTILIZATION = 0.9
BUDGET_POLL = float(os.environ.get("KATANA_BUDGET_POLL", "5"))  # seconds between token checks during a call
STALL_COMPACTIONS = 4  # compactions started in a row with no new message between them = a compaction loop
COMPACT_CHARS = re.compile(r'"compact_output_chars":\s*(\d+)')
SLEEP_GAP = 30  # seconds: a poll that took this much longer than BUDGET_POLL means the machine was asleep
TRANSIENT_RETRIES = int(os.environ.get("KATANA_TRANSIENT_RETRIES", "5"))  # connection drops retried per run, not counted as attempts
TRANSIENT_PATTERN = re.compile(
    r"ECONNREFUSED|ECONNRESET|ETIMEDOUT|EPIPE|socket hang up|unable to connect|connection (error|refused|reset|closed)|"
    r"fetch failed|network (error|is unreachable)|\bapi error: (5\d\d|unknown)", re.I)
BUDGET_CODE = -9  # exit code call_claude reports when it stopped a call at a token cap
HUMAN = {"approve": "approved", "rework": "rework", "reject": "rejected"}  # a person's answer at a manual gateway

COMMON_RULES = """
You are one stage in an unattended software pipeline. Nobody is watching and nobody will answer
questions: make reasonable decisions, record them in your output file, and finish the job.
Work only inside the current directory. Do the work yourself; do not delegate to subagents.
Your output file must end with the VERDICT line your instructions define.
"""

# Set by configure() before each project is scanned, from that project's settings.
ROOT = INPUT_DIR = RUNS_DIR = LOG_FILE = TRIGGER = None
CONF: dict = {}
LOCK = threading.RLock()  # stages of one phase run in threads; they share the run dict and its state file


def configure(project: Path, settle: int = triggers.SETTLE_SECONDS) -> None:
    global ROOT, INPUT_DIR, RUNS_DIR, LOG_FILE, CONF, TRIGGER
    ROOT = Path(project).expanduser().resolve()
    CONF = settings.load(ROOT)
    auth.set_plan_provider(settings.plan_provider(CONF))  # the active plan decides Claude or local Qwen for this scan
    projects.upgrade_layout(ROOT)
    INPUT_DIR, RUNS_DIR = ROOT / "input", projects.runs_dir(ROOT)
    LOG_FILE = projects.logs_dir(ROOT) / "factory.log"
    for d in (INPUT_DIR, RUNS_DIR, LOG_FILE.parent):
        d.mkdir(parents=True, exist_ok=True)
    projects.write_meta(ROOT)
    ledger.backfill(ROOT)
    TRIGGER = triggers.for_project(ROOT, CONF, log=log, settle=settle)


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with LOCK:
        print(line, flush=True)
        if LOG_FILE:
            with open(LOG_FILE, "a") as f:
                f.write(line + "\n")


# ---------------------------------------------------------------- claude CLI

def read_beat() -> dict:
    try:
        return json.loads((RUNS_DIR / ".factory.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def heartbeat(**fields) -> None:
    """Records what the factory is doing, for the dashboard."""
    path = RUNS_DIR / ".factory.json"
    beat = read_beat()
    trig = settings.trigger(CONF)
    beat.update(fields, pid=os.getpid(), interval=trig["interval_min"] * 60, trigger=trig["type"],
                mode=CONF.get("mode"), updated=datetime.now().isoformat())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(beat, indent=2))
    tmp.replace(path)


# Test runners of the common stacks. Agents may run these (and the project's own test command) so that a reviewer or
# auditor can check a claim by running the suite instead of tracing it by hand; `gates.agents_run_tests` switches it off.
TEST_RUNNERS = ["npm test*", "npm run test*", "npm run coverage*", "yarn test*", "pnpm test*", "bun test*", "deno test*",
                "node --test*", "pytest*", "python -m pytest*", "python3 -m pytest*", "python3 -m unittest*",
                "python -m unittest*", "go test*", "cargo test*", "mvn test*", "mvn -q test*", "mvn -B -q test*",
                "gradle test*", "./gradlew test*", "dotnet test*", "bundle exec rspec*", "rspec*", "phpunit*",
                "composer test*", "mix test*", "swift test*", "ctest*", "make test*", "make check*", "make coverage*",
                "./scripts/test*", "./test.sh*"]


def test_tools() -> list:
    """Bash allowlist entries for running the project's tests: the common runners plus the configured test and
    coverage commands (with their {junit} / {coverage} placeholders widened to a wildcard)."""
    g = CONF.get("gates") or {}
    if g.get("agents_run_tests", True) is False:
        return []
    own = [re.sub(r"\{(junit|coverage)\}", "*", c).strip() for c in (g.get("test_command"), g.get("coverage_command")) if c]
    safe = lambda c: c.split()[0].split("/")[-1].lower() not in settings.UNSAFE_COMMANDS
    return [f"Bash({c})" for c in own + TEST_RUNNERS if c and safe(c)]


def allowed_tools(agent: dict) -> list:
    """The agent's tool allowlist plus, when `auto_approve_safe` is on, the read-only commands it would otherwise be
    denied with no one to ask (which, ls, git status ...) and the project's test runners (see TEST_RUNNERS). Nothing
    else that writes or runs code is added."""
    tools = list(agent["tools"])
    if CONF.get("auto_approve_safe", True):
        tools += [t for t in settings.SAFE_COMMANDS + test_tools() if t not in tools]
    return tools


def lean_args(agent: dict) -> list:
    """On a local model every call pays for the tool definitions, so send only the agent's own tools (Cron, Worktree,
    Workflow ... stay out), no skills and no MCP servers. Other providers keep the CLI's defaults."""
    if auth.method() != "atom":
        return []
    names = list(dict.fromkeys(t.split("(")[0].strip() for t in allowed_tools(agent))) or ["Read"]
    return ["--tools", ",".join(names), "--disable-slash-commands", "--strict-mcp-config"]


class StallGuard:
    """Watches a call's stream-json log for a hung model: no assistant/user message for `idle` seconds, or a
    compaction loop (STALL_COMPACTIONS compactions started in a row with no message between them).
    A compaction streams many "compacting" status lines while its summary is written, each with a growing
    `compact_output_chars`: those are progress of one compaction, not new compactions, so a long summary on a slow
    local model is never mistaken for a loop. Thinking is not progress, so a model that only reasons is caught."""

    def __init__(self, idle: int):
        self.idle, self.pos, self.tail = idle, 0, ""
        self.last_progress, self.compactions, self.chars = time.time(), 0, None

    def shift(self, seconds: float) -> None:
        """The machine slept this long: that time was not the model's silence."""
        self.last_progress += seconds

    def __call__(self, log_path: Path) -> str | None:
        try:
            with open(log_path, "rb") as f:
                f.seek(self.pos)
                chunk = f.read()
        except OSError:
            return None
        self.pos += len(chunk)
        lines = (self.tail + chunk.decode("utf-8", "replace")).split("\n")
        self.tail = lines.pop()  # a partial last line waits for the next poll
        for line in lines:
            if '"type":"assistant"' in line or '"type":"user"' in line:
                self.last_progress, self.compactions, self.chars = time.time(), 0, None
            elif '"status":"compacting"' in line:
                m = COMPACT_CHARS.search(line)
                chars = int(m.group(1)) if m else 0
                if self.chars is None or chars < self.chars:  # a compaction began (the counter starts again at 0)
                    self.compactions += 1
                elif chars > self.chars:  # the summary is growing: the model is working
                    self.last_progress = time.time()
                self.chars = chars
        if self.compactions >= STALL_COMPACTIONS:
            return f"stalled: {self.compactions} context compactions in a row with no progress"
        if self.idle and time.time() - self.last_progress > self.idle:
            return f"stalled: no model message for {self.idle // 60} min"
        return None


def stage_env(agent: dict) -> dict:
    """The call's environment. On the local model the agent's thinking budget (tokens per reply) caps its reasoning,
    which is most of the generated text; on Claude the effort level alone decides."""
    env = auth.agent_env()
    if auth.method() == "atom" and agent.get("thinking") is not None:
        env["MAX_THINKING_TOKENS"] = str(int(agent["thinking"]))
    return env


def call_claude(cmd: list, prompt: str, cwd: Path, log_path: Path, watch=None, env: dict | None = None,
                info: dict | None = None) -> tuple:
    """Runs one CLI call, writing its stdout to log_path. Returns (exit code, stderr).
    `watch(log_path)` runs every few seconds while the call is in flight; if it returns a reason, the call is
    stopped and the exit code is BUDGET_CODE. A built-in StallGuard also stops a hung call (exit code -1).
    The machine is kept awake during the call, and time it spent asleep is added back to the stage limit and the
    stall timer. `info["slept"]` reports the seconds lost to sleep."""
    info = info if info is not None else {}
    info["slept"] = 0
    timeout = int(CONF.get("station_timeout_min", 60)) * 60 * auth.timeout_factor()
    stall = StallGuard(int(CONF.get("stall_timeout_min", 30)) * 60 * auth.timeout_factor())
    err_path = log_path.with_name(log_path.name + ".err")
    deadline, stop, tick = time.time() + timeout, None, time.time()
    with plat.keep_awake(), open(log_path, "w") as out, open(err_path, "w+") as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                cwd=cwd, text=True, env=env or auth.agent_env())
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        while True:
            try:
                proc.wait(timeout=BUDGET_POLL)
                break
            except subprocess.TimeoutExpired:
                now = time.time()
                gap = now - tick - BUDGET_POLL
                tick = now
                if gap > SLEEP_GAP:  # the machine slept: that time counts for neither the stage limit nor the stall timer
                    deadline += gap
                    stall.shift(gap)
                    info["slept"] += round(gap)
                reason = watch(log_path) if watch else None
                hung = stall(log_path)
                if time.time() > deadline:
                    stop = (-1, f"timeout after {timeout}s")
                elif reason:
                    stop = (BUDGET_CODE, reason)
                elif hung:
                    stop = (-1, hung)
                if stop:
                    proc.kill()
                    proc.wait()
                    break
        err.seek(0)
        stderr = err.read()
    err_path.unlink(missing_ok=True)
    return stop if stop else (proc.returncode, stderr)


def failure(code: int, result: dict, stderr: str) -> str | None:
    """None if the call succeeded, else 'budget', 'limit' or 'error'."""
    if code == BUDGET_CODE:
        return "budget"
    if code == 0 and result and not result.get("is_error"):
        return None
    return "limit" if LIMIT_PATTERN.search(f"{result.get('result', '')} {stderr}") else "error"


def transient(code: int, result: dict, stderr: str, log_path: Path, slept: int) -> bool:
    """Did the call fail because the model connection dropped (machine slept, server restarted) rather than
    because of the work? Worth retrying without counting an attempt."""
    text = f"{result.get('result', '')} {stderr}"
    if TRANSIENT_PATTERN.search(text):
        return True
    if code == -1 and slept:  # killed (stall or timeout) after the machine had slept in the call
        return True
    try:  # killed while the CLI was still retrying the API: the last stream events are api_retry, no message after them
        with open(log_path, "rb") as f:
            f.seek(max(0, log_path.stat().st_size - 6000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return False
    last = next((l for l in reversed(tail) if '"type":"assistant"' in l or '"type":"user"' in l or '"api_retry"' in l), "")
    return code == -1 and '"api_retry"' in last


# ---------------------------------------------------------------- runs

def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "req"


def save(run: dict) -> None:
    with LOCK:
        path = RUNS_DIR / run["id"] / "state.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(run, indent=2))
        tmp.replace(path)
        ledger.record(ROOT, run, path.parent)


def migrate(run: dict) -> dict:
    """Upgrades state from before phases: a flat plan, one `stage` and one `current`."""
    run["pipeline"] = settings.phases(run["pipeline"])
    if "phase" not in run:
        stage = run.pop("stage", None)
        idx = next((i for i, ph in enumerate(run["pipeline"]) if any(s["id"] == stage for s in ph)), 0)
        run["phase"] = idx if run["mode"] == "deterministic" else None
        run["next"] = [stage] if stage and run["mode"] == "auto" else []
    run.setdefault("next", [])
    run.setdefault("finished", [])
    current = run.get("current")
    run["current"] = [current] if isinstance(current, dict) else current or []
    return run


def load_runs() -> list:
    return [migrate(json.loads(p.read_text())) for p in sorted(RUNS_DIR.glob("*/state.json"))]


def git(workspace: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)


def start_workspace(run_dir: Path, workspace: Path, run_id: str) -> dict | None:
    """Fills a new run's workspace: a clone of the project's git repository on the branch katana/<run-id> when
    there is one (see gitrepo.py), else an empty git repository. Either way it holds the requirements, committed.
    Returns the clone's details for the run's state, or None for a fresh repository."""
    info = None
    repo, why = gitrepo.detect(ROOT, CONF)
    if repo:
        try:
            shutil.rmtree(workspace)
            info = gitrepo.clone(repo, ROOT, workspace, run_id)
            info["publish"] = (CONF.get("git") or {}).get("publish") or gitrepo.DEFAULT_PUBLISH  # frozen per run
            log(f"{run_id}: workspace cloned from {repo} on branch {info['branch']}"
                + (" (the repository has uncommitted changes, which the run does not see)" if info["dirty"] else ""))
        except (RuntimeError, OSError) as e:
            log(f"{run_id}: could not clone {repo} ({e}); starting from an empty repository")
            shutil.rmtree(workspace, ignore_errors=True)
            info = None
    elif (CONF.get("git") or {}).get("mode", "auto") != "off":
        log(f"{run_id}: starting from an empty repository ({why})")
    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy(run_dir / "requirements.md", workspace / "docs/00-requirements.md")
    if not info:
        git(workspace, "init", "-q", "-b", "main")
        git(workspace, "config", "user.name", "Katana")
        git(workspace, "config", "user.email", "katana@localhost")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-q", "--allow-empty", "-m", "Add requirements")
    return info


def claim_new_inputs() -> list:
    runs = []
    for item in TRIGGER.fetch():
        if item.waiting:
            log(f"skip {item.key}: modified less than {TRIGGER.settle}s ago")
            continue
        run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{slugify(item.title)}"
        run_dir = RUNS_DIR / run_id
        workspace = run_dir / "workspace"
        (workspace / "docs").mkdir(parents=True)
        (run_dir / "logs").mkdir()
        (run_dir / "reports").mkdir()
        if not TRIGGER.claim(item, run_dir):
            shutil.rmtree(run_dir)
            continue
        repo_git = start_workspace(run_dir, workspace, run_id)
        # The plan and mode are frozen per run, so editing settings never breaks a run in flight.
        run = {"id": run_id, "source": item.key, "status": "running", "mode": CONF["mode"],
               "plan": CONF.get("active_plan"), "provider": settings.plan_provider(CONF),
               "origin": {"trigger": TRIGGER.name, "key": item.key, "ref": item.ref},
               "pipeline": CONF["pipeline"], "artifacts": CONF.get("artifacts") or [],
               "custom_agents": CONF.get("custom_agents") or {}, "git": repo_git,
               "phase": 0 if CONF["mode"] == "deterministic" else None,
               "next": [], "finished": [], "current": [],
               "visits": {}, "loops": {}, "attempts": 0, "created": datetime.now().isoformat(),
               "history": [], "decisions": []}
        save(run)
        TRIGGER.ack(item, run)
        log(f"claimed {item.key} as run {run_id} ({CONF['mode']} mode)")
        runs.append(run)
    return runs


# ---------------------------------------------------------------- plan logic

def flat(run: dict) -> list:
    return settings.stages(run["pipeline"])


def stage_def(run: dict, stage_id: str) -> dict:
    return next(s for s in flat(run) if s["id"] == stage_id)


def phase_of(run: dict, stage_id: str) -> int:
    return next(i for i, phase in enumerate(run["pipeline"]) if any(s["id"] == stage_id for s in phase))


def latest(run: dict, stage_id: str) -> dict | None:
    return next((h for h in reversed(run["history"]) if h["stage"] == stage_id and h["outcome"] == "ok"), None)


def catalog_for(run: dict) -> dict:
    """Standard agents plus the project's custom ones. A custom agent deleted since the run started still works."""
    custom = dict(run.get("custom_agents") or {})
    custom.update(CONF.get("custom_agents") or {})
    return settings.agent_catalog({"custom_agents": custom})


def table_for(run: dict) -> dict:
    """The artifacts of a run, as they were when it started."""
    return settings.artifact_table({"artifacts": run.get("artifacts", CONF.get("artifacts"))})


def gated(stage: dict) -> bool:
    """A gate step, or an agent stage with pass verdicts."""
    return settings.is_gate(stage) or bool(stage.get("pass"))


def passed(stage: dict, entry: dict | None) -> bool:
    if not entry:
        return False
    if entry.get("human") == "approved":  # a person accepted the work although the criteria were not met
        return True
    if settings.is_gate(stage):
        return entry.get("verdict") == "PASS"
    return entry.get("verdict") in stage.get("pass", [])


def failed_gates(run: dict) -> list:
    """Gates whose latest finished run did not pass."""
    return [s for s in flat(run) if gated(s) and latest(run, s["id"]) and not passed(s, latest(run, s["id"]))]


def is_build(stage: dict) -> bool:
    return stage.get("agent") == "developer"


def fail_target(run: dict, stage: dict) -> str:
    """Where a failed gate sends the work: its 'on fail' stage, else the nearest earlier build stage."""
    if stage.get("on_fail"):
        return stage["on_fail"]
    order = [s["id"] for s in flat(run)]
    earlier = order[:order.index(stage["id"])]
    return next((i for i in reversed(earlier) if is_build(stage_def(run, i))), earlier[-1] if earlier else stage["id"])


def last_build(run: dict) -> int:
    return max((i for i, h in enumerate(run["history"]) if h["outcome"] == "ok" and h.get("agent") == "developer"),
               default=-1)


def unmet_gates(run: dict) -> list:
    """Required gates that block 'done' in auto mode. A gate placed after a build stage in the plan must
    have passed after the latest build."""
    order = [s["id"] for s in flat(run)]
    plan = enabled_stages(run)  # gates of disabled agents are waived
    builds = [s for s in plan if is_build(s)]
    first_build = order.index(builds[0]["id"]) if builds else len(order)
    built = last_build(run)
    unmet = []
    if builds and built < 0:
        unmet.append(builds[0])
    for s in plan:
        if not s.get("required"):
            continue
        idx = max((i for i, h in enumerate(run["history"]) if h["stage"] == s["id"] and h["outcome"] == "ok"),
                  default=-1)
        stale = order.index(s["id"]) > first_build and idx < built
        if idx < 0 or stale or not passed(s, run["history"][idx]):
            unmet.append(s)
    return unmet


def enabled_stages(run: dict) -> list:
    """The plan's stages whose agent is enabled in settings (gate steps have no agent and always count)."""
    off = settings.disabled_agents(CONF)
    return [s for s in flat(run) if settings.is_gate(s) or s.get("agent") not in off]


def skip_disabled(run: dict, batch: list) -> list:
    """Deterministic mode: drops the stages of disabled agents from a phase, recording each as skipped."""
    off = settings.disabled_agents(CONF)
    keep = []
    for s in batch:
        if settings.is_gate(s) or s.get("agent") not in off:
            keep.append(s)
        elif s["id"] not in run.setdefault("skipped", []):
            run["skipped"].append(s["id"])
            log(f"{run['id']}: skipped {s['title']} ({s['agent']} is disabled)")
    return keep


def count_loop(run: dict, stage: dict, verdict: str) -> bool:
    """Counts a gate failure. Returns False (and fails the run) past the rework limit."""
    run["loops"][stage["id"]] = run["loops"].get(stage["id"], 0) + 1
    limit = int(stage.get("max_loops") or CONF.get("max_iterations", 3))
    if run["loops"][stage["id"]] > limit:
        run["status"] = "failed"
        run["reason"] = f"{stage['title']} still says {verdict} after {limit} rework loops"
        return False
    return True


def needs_approval(run: dict, stage: dict) -> bool:
    """A manual gateway whose latest run failed and that nobody has decided on yet."""
    entry = latest(run, stage["id"])
    return (settings.gateway(stage) == "manual" and entry is not None and entry.get("verdict") != "BLOCKED"
            and not passed(stage, entry) and not entry.get("human"))


def request_approval(run: dict, stage: dict) -> None:
    """Stops the run at a manual gateway until a person decides (see apply_decision)."""
    entry = latest(run, stage["id"])
    target = stage_def(run, fail_target(run, stage))
    if settings.is_gate(stage):
        reasons = [f"{r['label']} {gates.fmt_value(r)} (needs {r['op']} {r['threshold']})"
                   for r in entry.get("results") or [] if r["outcome"] == "block"]
    else:
        reasons = [f"verdict {entry.get('verdict') or 'missing'}; passes on {', '.join(stage['pass'])}"]
    run["status"] = "approval"
    run["reason"] = f"{stage['title']} didn't pass and waits for your decision"
    run["approval"] = {"stage": stage["id"], "title": stage["title"], "verdict": entry.get("verdict"),
                       "visit": entry["visit"], "report": stage["output"], "reasons": reasons,
                       "target": target["id"], "target_title": target["title"],
                       "loops_used": run["loops"].get(stage["id"], 0),
                       "loops_max": int(stage.get("max_loops") or CONF.get("max_iterations", 3)),
                       "since": datetime.now().isoformat()}
    log(f"{run['id']}: {stage['title']} didn't pass; waiting for a person to approve, send back or reject")


def apply_decision(run: dict) -> None:
    """A run waiting at a manual gateway carries on once the dashboard has recorded a decision: the gateway's
    latest entry gets `human` = approved | rework | rejected, which settle() then acts on."""
    ap = run.get("approval") or {}
    human = HUMAN.get(ap.get("decision"))
    if not human:
        return
    entry = latest(run, ap["stage"])
    if entry:
        entry.update(human=human, human_at=datetime.now().isoformat(), human_note=ap.get("note") or "")
    run.setdefault("approvals", []).append(dict(ap, human=human, resolved=datetime.now().isoformat()))
    run.pop("approval", None)
    run.pop("notified", None)  # the next approval request notifies again
    log(f"{run['id']}: {ap.get('title')} {human} by a person" + (f": {ap['note']}" if ap.get("note") else ""))


def settle(run: dict, batch: list) -> list | None:
    """After a phase or batch has finished: stops at a manual gateway that failed, blocks the run on BLOCKED
    and counts failed gates. Returns the failed gates, or None if the run stopped."""
    waiting = [s for s in batch if needs_approval(run, s)]
    if waiting:  # `finished` stays, so the run carries on from here instead of repeating the phase
        request_approval(run, waiting[0])
        return None
    run["finished"], run["next"] = [], []
    for s in batch:
        if (latest(run, s["id"]) or {}).get("verdict") == "BLOCKED":
            run["status"], run["reason"] = "blocked", f"{s['title']} could not continue"
            return None
    failed = [s for s in batch if gated(s) and not passed(s, latest(run, s["id"]))]
    for s in failed:
        entry = latest(run, s["id"])
        if entry.get("human") == "rejected":
            run["status"] = "failed"
            run["reason"] = f"{s['title']} was rejected by a person" + (f": {entry['human_note']}" if entry.get("human_note") else "")
            return None
    for s in failed:
        if not count_loop(run, s, latest(run, s["id"]).get("verdict")):
            return None
    return failed


def advance_phase(run: dict) -> None:
    """Deterministic mode, once every stage of the current phase has finished."""
    failed = settle(run, skip_disabled(run, run["pipeline"][run["phase"]]))
    if failed is None:
        return
    if failed:  # go back to the earliest phase any failed gate points at, and run on from there
        run["phase"] = min(phase_of(run, fail_target(run, s)) for s in failed)
    elif run["phase"] + 1 < len(run["pipeline"]):
        run["phase"] += 1
    else:
        run["status"] = "done"


def describe(run: dict, s: dict, catalog: dict) -> str:
    io = "".join(f" {label}: {', '.join(s[key])}." for key, label in (("inputs", "Reads"), ("outputs", "Writes"))
                 if s.get(key))
    manual = " A person decides when it fails." if settings.gateway(s) == "manual" else ""
    if settings.is_gate(s):
        conds = "; ".join(gates.describe(c) for c in s.get("conditions") or [])
        return (f"{s['id']}: {s['title']}, a gate step Katana measures itself (no agent, no tokens): {conds}. "
                f"On fail the Developer gets {s['output']}.{manual}{io}{' Required.' if s.get('required') else ''}")
    gate = f" Gate: passes on {', '.join(s['pass'])}." if s.get("pass") else ""
    code = " Changes code." if settings.writes_code(catalog, s) else " Writes only its report."
    return (f"{s['id']}: {s['title']} by {catalog[s['agent']].get('title', s['agent'])}. "
            f"{s['task']}{gate}{manual}{code}{io}{' Required.' if s.get('required') else ''}")


def decide(claude: str, run: dict):
    """Auto mode: asks the Orchestrator agent what runs next. Returns a list of stage ids, ['done'],
    or an outcome ('limit' / 'error') if the call failed."""
    run_dir = RUNS_DIR / run["id"]
    workspace = run_dir / "workspace"
    catalog = catalog_for(run)
    router = settings.effective_agent(CONF, catalog, settings.ROUTER)
    plan = enabled_stages(run)  # the Orchestrator never sees stages of disabled agents
    allowed = {s["id"] for s in plan}
    ids = [s["id"] for s in plan]
    unmet = unmet_gates(run)

    lines = [f"Requirement: {run['source']}", "", "Stage catalogue, by plan phase (stages in one phase may run together):"]
    for p, phase in enumerate(run["pipeline"], 1):
        lines += [f"- [phase {p}] {describe(run, s, catalog)}" for s in phase if s["id"] in allowed]
    lines += ["", "History so far:"]
    for i, h in enumerate(run["history"], 1):
        misses = [f"{r['label']} {gates.fmt_value(r)} (needs {r['op']} {r['threshold']})"
                  for r in h.get("results") or [] if r["outcome"] == "block"]
        lines.append(f"{i}. {h['stage']} → {h['outcome']}{' ' + h['verdict'] if h.get('verdict') else ''}"
                     + (f": {'; '.join(misses)}" if misses else ""))
    if not run["history"]:
        lines.append("(nothing has run yet)")
    docs = sorted(str(p.relative_to(workspace)) for p in (workspace / "docs").glob("*.md"))
    lines += ["", f"Documents present: {', '.join(docs)}",
              f"Required gates not yet satisfied: {', '.join(s['id'] for s in unmet) or 'none'}",
              f"Stages used: {sum(h.get('kind') not in ('gate', 'task') for h in run['history'])} of {CONF.get('max_stations', 20)}",
              "", "Which stage or stages run next? Choose several only if at most one of them changes code. "
              "Answer [\"done\"] only if every required gate is satisfied."]
    schema = {"type": "object", "required": ["next", "reason"], "additionalProperties": False,
              "properties": {"next": {"type": "array", "minItems": 1,
                                      "items": {"type": "string", "enum": ids + ["done"]}},
                             "reason": {"type": "string"}}}
    visit = len(run["decisions"]) + 1
    cmd = [claude, "-p", "--append-system-prompt", router["prompt"], "--model", router["model"],
           *auth.effort_args(router["effort"]), "--tools", "", "--permission-prompts", "none",
           "--setting-sources", SETTING_SOURCES, "--output-format", "json",
           "--json-schema", json.dumps(schema), "--name", f"katana-{run['id']}-orchestrator-{visit}"]

    started = time.time()
    log_path = run_dir / "logs" / f"orchestrator-{visit}-{datetime.now():%H%M%S}.json"
    cur = {"stage": None, "agent": settings.ROUTER, "title": "Choosing the next stage", "visit": visit,
           "model": router["model"], "effort": router["effort"],
           "started": datetime.now().isoformat(), "log": f"logs/{log_path.name}"}
    with LOCK:
        run["current"].append(cur)
        save(run)
    code, stderr = call_claude(cmd, "\n".join(lines), workspace, log_path, budget_watch(run), stage_env(router))
    with LOCK:
        run["current"] = [c for c in run["current"] if c is not cur]
    try:
        result = json.loads(log_path.read_text().strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        result = {}
    answer = result.get("structured_output") or {}
    picks = answer.get("next")
    picks = [picks] if isinstance(picks, str) else picks if isinstance(picks, list) else []
    decision = {"at": datetime.now().isoformat(), "started": datetime.fromtimestamp(started).isoformat(),
                "seconds": round(time.time() - started), "model": router["model"], "effort": router["effort"],
                "models": sorted(result.get("modelUsage") or {}),
                "tokens": streamlog.tokens_from_usage(result.get("usage") or {}),
                "cost_usd": result.get("total_cost_usd"), "next": picks, "reason": answer.get("reason", "")}
    problem = failure(code, result, stderr)
    if problem:
        decision.update(outcome=problem, error=f"{result.get('result', '')} {stderr}".strip()[:500])
        run["decisions"].append(decision)
        return problem
    decision["outcome"] = "ok"
    choice = list(dict.fromkeys(c for c in picks if c in ids + ["done"]))
    if "done" in choice and unmet:
        choice = [unmet[0]["id"]]
        decision["override"] = f"Required gates not met; running {choice[0]} instead."
    elif "done" in choice:
        choice = ["done"]
    elif not choice:
        choice = [unmet[0]["id"] if unmet else "done"]
        decision["override"] = f"Invalid answer; running {choice[0]} instead."
    coders = [c for c in choice if c != "done" and settings.writes_code(catalog, stage_def(run, c))]
    if len(coders) > 1:
        choice = [c for c in choice if c not in coders[1:]]
        decision["override"] = f"Only one stage that changes code can run at a time; {', '.join(coders[1:])} waits."
    decision["chosen"] = choice
    run["decisions"].append(decision)
    log(f"{run['id']}: orchestrator chose {', '.join(choice)}: {decision['reason'][:120]}")
    return choice


# ---------------------------------------------------------------- stations

def make_snapshot(run_dir: Path, workspace: Path, name: str) -> Path | None:
    """A git worktree of the workspace (HEAD plus uncommitted changes) for one report-only stage, so it
    reads a stable copy while the phase's code-writing stage keeps changing the shared workspace."""
    path = run_dir / "worktrees" / name
    try:
        with LOCK:  # git locks .git/worktrees; add them one at a time
            git(workspace, "worktree", "add", "--detach", "-f", str(path), "HEAD")
        changed = subprocess.run(["git", "ls-files", "-z", "-m", "-o", "--exclude-standard"], cwd=workspace,
                                 capture_output=True, text=True, check=True).stdout.split("\0")
        for rel in filter(None, changed):
            if (workspace / rel).is_file():
                (path / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(workspace / rel, path / rel)
        return path
    except (subprocess.CalledProcessError, OSError) as e:
        log(f"{run_dir.name}: no worktree for {name} ({e}); it shares the workspace")
        return None


def drop_snapshot(workspace: Path, path: Path) -> None:
    with LOCK:
        subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=workspace, capture_output=True)
        subprocess.run(["git", "worktree", "prune"], cwd=workspace, capture_output=True)
    shutil.rmtree(path, ignore_errors=True)


TASK_LINE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(T\d+)[:.)]?\s*(.*)$")
DEPENDS_LINE = re.compile(r"^[-*]\s*depends(?:\s+on)?\s*:\s*(.*)$", re.I)
MAX_TASK_TRIES = 2  # calls for one task before the Build stage gives up on it


def build_tasks(workspace: Path) -> list:
    """The tasks of docs/tasks.md as [{id, done, text, detail}]: `detail` is the indented lines under a task
    (its verify and fallback) and `deps` the ids of an indented `- depends: T1, T2` line (`- depends: none` is an empty
    list), or None when the task has no such line: it then waits for every task before it, so old plans stay sequential."""
    try:
        lines = (workspace / "docs" / "tasks.md").read_text().splitlines()
    except OSError:
        return []
    tasks = []
    for line in lines:
        m = TASK_LINE.match(line)
        if m:
            tasks.append({"id": m.group(2), "done": m.group(1) in "xX", "text": m.group(3).strip(), "detail": [],
                          "deps": None})
        elif tasks and line.startswith((" ", "\t")) and line.strip():
            d = DEPENDS_LINE.match(line.strip())
            if d:
                tasks[-1]["deps"] = [x.upper() for x in re.findall(r"T\d+", d.group(1), re.I)]
            else:
                tasks[-1]["detail"].append(line.strip())
    return tasks


def per_task_build(run: dict, stage: dict) -> bool:
    """Build one task per call, each with a fresh context? Always for the local model unless switched off: its context
    fills and compacts slowly, and a small call is easier to verify and to resume."""
    mode = CONF.get("build_per_task", "auto")
    if mode == "off" or not is_build(stage):
        return False
    if mode == "auto" and auth.method() != "atom":
        return False
    feedback = [g for g in failed_gates(run) if g["id"] != stage["id"]
                and (fail_target(run, g) == stage["id"] or (run["mode"] == "auto" and is_build(stage)))]
    return not feedback  # fixing a gate's findings is one focused call


def run_station(claude: str, run: dict, stage: dict, alongside: list, snapshot: Path | None = None) -> tuple:
    """Runs one agent stage (in its own thread when a phase has several). Returns (outcome, verdict) with
    outcome ok|limit|error. A build stage on the local model goes through the tasks one call at a time."""
    if not per_task_build(run, stage) or snapshot:
        return run_station_call(claude, run, stage, alongside, snapshot)
    workspace = RUNS_DIR / run["id"] / "workspace"
    if parallel_width(run, stage) > 1 and any(t["deps"] is not None for t in build_tasks(workspace)):
        return run_parallel_build(claude, run, stage, alongside)
    tries = collections.Counter()
    while True:
        tasks = build_tasks(workspace)
        todo = next((t for t in tasks if not t["done"]), None)
        if todo is None:
            break
        tries[todo["id"]] += 1
        if tries[todo["id"]] > MAX_TASK_TRIES:
            log(f"{run['id']}: {todo['id']} was not finished after {MAX_TASK_TRIES} calls")
            handle = "error"
            run["history"].append({"stage": stage["id"], "agent": stage["agent"], "title": f"{stage['title']} · {todo['id']}",
                                   "kind": "task", "visit": 0, "outcome": handle, "model": None, "effort": None,
                                   "tokens": {}, "tools": {}, "started": datetime.now().isoformat(),
                                   "finished": datetime.now().isoformat(), "seconds": 0,
                                   "error": f"{todo['id']} still not ticked after {MAX_TASK_TRIES} calls: {todo['text'][:200]}"})
            save(run)
            return "error", None
        left = sum(not t["done"] for t in tasks)
        note = (f"Build in small steps: this call is task {todo['id']} only ({left} task(s) left, {len(tasks) - left} done: "
                "see `git log` and docs/tasks.md). Start with a fresh mind: read only the parts of docs/tdd.md and the code "
                f"that this task needs.\nTask: {todo['id']}: {todo['text']}\n" + "\n".join(todo["detail"]) +
                f"\nDo this task and nothing else: write the code and its tests, run its `verify` check, fix what fails, commit, "
                f"and tick {todo['id']} in docs/tasks.md (`- [ ]` → `- [x]`). If `verify` still fails after two honest "
                f"attempts, use the task's `fallback`, or say why you could not finish. Do not write docs/dev-notes.md yet.")
        outcome, _ = run_station_call(claude, run, stage, alongside, None, task_note=note, label=todo["id"], final=False)
        if outcome != "ok":
            return outcome, None
    return wrap_up_call(claude, run, stage, alongside)


def wrap_up_call(claude: str, run: dict, stage: dict, alongside: list) -> tuple:
    note = ("Every task in docs/tasks.md is done. Do not build anything new. Run the full test command once, fix only what "
            "that run breaks, make sure README.md has the exact install, run and test commands, and write your output file "
            "summarising what was built, the decisions you took and any task you changed.")
    return run_station_call(claude, run, stage, alongside, None, task_note=note, label="wrap-up")


# ------------------------------------------------------ parallel build tasks
# Independent tasks (`- depends:` in docs/tasks.md) are built at the same time, each in its own git worktree on its own
# branch of the workspace. Katana alone merges the branches back, one at a time, in task order, and ticks docs/tasks.md.

TASK_BRANCH = "katana-task/"
GIT_IDENT = ["-c", "user.name=Katana", "-c", "user.email=katana@localhost"]


def parallel_width(run: dict, stage: dict) -> int:
    """How many build tasks may run at once: 1 unless `build_parallel` is on (and the stage builds per task)."""
    if not CONF.get("build_parallel") or not per_task_build(run, stage):
        return 1
    return max(1, int(CONF.get("max_parallel") or 1))


def effective_deps(tasks: list) -> dict:
    """{task id: set of earlier task ids it waits for}. No `depends` line = wait for every task before it."""
    out, seen = {}, []
    for t in tasks:
        out[t["id"]] = set(seen) if t["deps"] is None else {d for d in t["deps"] if d in seen}
        seen.append(t["id"])
    return out


def wgit(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *GIT_IDENT, *args], cwd=cwd, capture_output=True, text=True, check=check)


def commit_all(cwd: Path, message: str) -> bool:
    """Commits whatever is uncommitted in cwd. True when a commit was made."""
    if not wgit(cwd, "status", "--porcelain").stdout.strip():
        return False
    wgit(cwd, "add", "-A")
    wgit(cwd, "commit", "-q", "-m", message)
    return True


def drop_task_tree(workspace: Path, path: Path | None, tid: str) -> None:
    if path is not None:
        drop_snapshot(workspace, path)
    with LOCK:
        wgit(workspace, "branch", "-D", TASK_BRANCH + tid, check=False)


def clean_task_trees(workspace: Path, run_dir: Path) -> None:
    """After a crash: a half-done merge, and the worktrees and branches of tasks that were running. Their work is
    redone from the workspace's current commit."""
    wgit(workspace, "merge", "--abort", check=False)
    root = run_dir / "worktrees"
    for path in (sorted(root.glob("task-*")) if root.is_dir() else []):
        drop_snapshot(workspace, path)
    for br in wgit(workspace, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{TASK_BRANCH}", check=False).stdout.split():
        wgit(workspace, "branch", "-D", br, check=False)


def task_tree(run_dir: Path, workspace: Path, tid: str) -> tuple:
    """A worktree on a new branch for one task, started from the workspace's current commit. (path, base commit)."""
    path = run_dir / "worktrees" / f"task-{tid}"
    with LOCK:
        base = wgit(workspace, "rev-parse", "HEAD").stdout.strip()
        wgit(workspace, "worktree", "add", "-q", "-f", "-B", TASK_BRANCH + tid, str(path), base)
    return path, base


def finish_task_tree(path: Path, base: str, tid: str) -> int:
    """Commits what the agent left, puts docs/tasks.md back (Katana ticks it, so branches never conflict on it) and
    returns how many commits the branch is ahead of its base."""
    wgit(path, "checkout", base, "--", "docs/tasks.md", check=False)
    commit_all(path, f"Katana: remaining changes of {tid}")
    return int(wgit(path, "rev-list", "--count", f"{base}..HEAD").stdout.strip() or 0)


def merge_task(workspace: Path, tid: str, text: str) -> list:
    """Merges the task's branch into the workspace branch. Returns [] on success, else the conflicting files (the
    merge is undone, so the workspace is untouched)."""
    p = wgit(workspace, "merge", "--no-ff", "-q", "-m", f"Merge {tid}: {text[:60]}", TASK_BRANCH + tid, check=False)
    if p.returncode == 0:
        return []
    files = wgit(workspace, "diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
    wgit(workspace, "merge", "--abort", check=False)
    wgit(workspace, "reset", "-q", "--hard", "HEAD", check=False)
    return files or ["(unknown file)"]


def tick_task(workspace: Path, tid: str) -> None:
    path = workspace / "docs" / "tasks.md"
    text = path.read_text()
    new = re.sub(rf"^(\s*[-*]\s+\[)[ ](\]\s+{tid}\b)", r"\1x\2", text, count=1, flags=re.M)
    if new != text:
        path.write_text(new)
        commit_all(workspace, f"Katana: tick {tid}")


def parallel_note(task: dict, branch: str, others: list, redo: list | None = None) -> str:
    note = (f"This call is task {task['id']} only, built in its own git worktree on the branch {branch}"
            + (f", at the same time as {', '.join(others)}" if others else "") + ". Start with a fresh mind: read only the parts of "
            "docs/tdd.md and the code that this task needs.\n"
            f"Task: {task['id']}: {task['text']}\n" + "\n".join(task["detail"]) +
            f"\nDo this task and nothing else: write the code and its tests, run its `verify` check, fix what fails and "
            f"commit on this branch. Katana merges the branch and ticks the task: do NOT edit docs/tasks.md. Touch only the files "
            "this task needs (other tasks are being built beside you), and do not rewrite shared files wholesale. If `verify` still "
            "fails after two honest attempts, use the task's `fallback`, or say why you could not finish. Do not write docs/dev-notes.md yet.")
    if redo:
        note += (f"\nYour first attempt could not be merged: it conflicted with work already merged, in {', '.join(redo)}. This tree "
                 "already contains that work. Redo the task on top of it, keeping what the merged work added.")
    return note


def task_failure(run: dict, stage: dict, tid: str, text: str, message: str) -> None:
    now = datetime.now().isoformat()
    log(f"{run['id']}: {tid}: {message}")
    with LOCK:
        run["history"].append({"stage": stage["id"], "agent": stage["agent"], "title": f"{stage['title']} · {tid}",
                               "kind": "task", "visit": 0, "outcome": "error", "model": None, "effort": None,
                               "tokens": {}, "tools": {}, "started": now, "finished": now, "seconds": 0,
                               "error": f"{tid}: {message}: {text[:200]}"})
        save(run)


def run_parallel_build(claude: str, run: dict, stage: dict, alongside: list, call=None) -> tuple:
    """The per-task Build stage with independent tasks at the same time (at most max_parallel). A task starts when the
    tasks it depends on are merged. A finished task's branch is merged into the workspace; if it conflicts, that one
    task gets a single redo on the merged tree. Returns (outcome, verdict) like run_station."""
    from concurrent.futures import FIRST_COMPLETED, wait
    call = call or run_station_call
    run_dir = RUNS_DIR / run["id"]
    workspace = run_dir / "workspace"
    width = parallel_width(run, stage)
    clean_task_trees(workspace, run_dir)
    commit_all(workspace, "Katana: checkpoint before the parallel build")
    tries, redone, running = collections.Counter(), set(), {}  # running: future -> (task, path, base)
    failure = None

    def work(task, path, redo=None):
        others = [t["id"] for t, _, _ in running.values() if t["id"] != task["id"]]
        return call(claude, run, stage, alongside, path, task_note=parallel_note(task, TASK_BRANCH + task["id"], others, redo),
                    label=task["id"], final=False)[0]

    def settle(task, path, base, outcome):
        """A finished task call: merge it, redo it once on a conflict. Returns a failure outcome or None."""
        tid = task["id"]
        for attempt in (1, 2):
            if outcome != "ok":
                drop_task_tree(workspace, path, tid)
                return outcome
            if finish_task_tree(path, base, tid) == 0:
                drop_task_tree(workspace, path, tid)
                tries[tid] += 1
                if tries[tid] >= MAX_TASK_TRIES:
                    task_failure(run, stage, tid, task["text"], f"made no changes in {MAX_TASK_TRIES} calls")
                    return "error"
                return None  # it is not ticked, so the loop below starts it again
            conflicts = merge_task(workspace, tid, task["text"])
            if not conflicts:
                tick_task(workspace, tid)
                drop_task_tree(workspace, path, tid)
                log(f"{run['id']}: {tid} merged into the workspace")
                return None
            drop_task_tree(workspace, path, tid)
            if attempt == 2 or tid in redone:
                task_failure(run, stage, tid, task["text"], f"still conflicts after the redo ({', '.join(conflicts)})")
                return "error"
            redone.add(tid)
            log(f"{run['id']}: {tid} conflicts with merged work in {', '.join(conflicts)}; one focused redo on the merged tree")
            path, base = task_tree(run_dir, workspace, tid)
            outcome = work(task, path, redo=conflicts)
        return "error"

    pool = ThreadPoolExecutor(max_workers=width)
    try:
        while True:
            tasks = build_tasks(workspace)
            order = {t["id"]: i for i, t in enumerate(tasks)}
            done = {t["id"] for t in tasks if t["done"]}
            if failure is None:
                deps = effective_deps(tasks)
                busy = {t["id"] for t, _, _ in running.values()}
                for t in tasks:
                    if len(running) >= width:
                        break
                    if t["done"] or t["id"] in busy or not deps[t["id"]] <= done:
                        continue
                    path, base = task_tree(run_dir, workspace, t["id"])
                    running[pool.submit(work, t, path)] = (t, path, base)
                    busy.add(t["id"])
            if not running:
                break
            finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in sorted(finished, key=lambda f: order.get(running[f][0]["id"], 0)):
                task, path, base = running.pop(fut)
                try:
                    outcome = fut.result()
                except Exception as e:  # a crash in the call is a failed task, not a crashed stage
                    log(f"{run['id']}: {task['id']} crashed: {type(e).__name__}: {e}")
                    outcome = "error"
                problem = settle(task, path, base, outcome)
                failure = failure or problem
    finally:
        pool.shutdown(wait=True)
    if failure:
        return failure, None
    left = [t["id"] for t in build_tasks(workspace) if not t["done"]]
    if left:
        task_failure(run, stage, left[0], "", "could not start: its dependencies never finished")
        return "error", None
    return wrap_up_call(claude, run, stage, alongside)


def run_station_call(claude: str, run: dict, stage: dict, alongside: list, snapshot: Path | None = None,
                     task_note: str = "", label: str = "", final: bool = True) -> tuple:
    """One CLI call of a stage. With `label` and final=False it is one step of a stage done in several calls (no output
    file or verdict expected, and the stage is not finished until the last call)."""
    title = stage["title"] + (f" · {label}" if label else "")
    catalog = catalog_for(run)
    agent = settings.effective_agent(CONF, catalog, stage["agent"])
    coder = settings.writes_code(catalog, stage)
    run_dir = RUNS_DIR / run["id"]
    workspace = run_dir / "workspace"
    cwd = snapshot or workspace
    output = cwd / stage["output"]
    visit = run["visits"].get(stage["id"], 0) + 1

    task = [f"Phase {phase_of(run, stage['id']) + 1} of {len(run['pipeline'])}: {stage['title']} (run {visit}).",
            stage["task"]] + ([f"Write your output to {stage['output']}."] if final else [])
    if alongside:
        task.append(f"Running at the same time in this workspace: {', '.join(alongside)}. "
                    + ("You are the only one of them that may change code." if coder
                       else "Do not change any file except your output."))
    table = table_for(run)
    reads = [table[a] for a in stage.get("inputs") or [] if a in table]
    extra = [table[a] for a in stage.get("outputs") or [] if a in table and table[a].get("path")
             and table[a]["path"] != stage["output"]]
    absent = [a["path"] for a in reads if a.get("path") and not (cwd / a["path"]).exists()]
    if reads:
        task.append("Read first: " + "; ".join(f"{a['path']} ({a['title']})" if a.get("path") else
                                               f"the project code ({a['title']})" for a in reads) + "."
                    + (f" Not written yet: {', '.join(absent)}; say so in your output if you needed it." if absent else ""))
    if extra:
        task.append("Also write: " + "; ".join(f"{a['path']} ({a['title']})" for a in extra) + ".")
    feedback = [g["output"] for g in failed_gates(run) if g["id"] != stage["id"]
                and (fail_target(run, g) == stage["id"] or (run["mode"] == "auto" and is_build(stage)))]
    if feedback:
        task.append(f"Fix every finding in: {', '.join(feedback)}.")
    if task_note:
        task.append(task_note)
    pre = (run.get("preflights") or [None])[-1]
    if pre and stage.get("agent") == "tester" and pre["ok"] and pre.get("total"):
        task.append(f"Katana already ran the suite after the build ({pre['detail']}). Run it once to confirm, map its tests to "
                    "the acceptance criteria, and write a new test only for a criterion that has none: do not rewrite tests "
                    "that already cover one.")
    if run.get("git"):
        task.append(f"The workspace is a clone of an existing repository, on the branch {run['git']['branch']}. Treat its code as "
                    "the codebase to extend: follow its structure and conventions, leave unrelated files alone, and keep its git history.")
    cmd = [claude, "-p",
           "--append-system-prompt", COMMON_RULES + "\n" + agent["prompt"],
           "--model", agent["model"], *auth.effort_args(agent["effort"]),
           "--allowedTools", ", ".join(allowed_tools(agent)) or "Read",
           "--permission-mode", "acceptEdits", "--permission-prompts", "none",
           "--setting-sources", SETTING_SOURCES,
           "--output-format", "stream-json", "--verbose",
           "--name", f"katana-{run['id']}-{stage['id']}-{visit}", *lean_args(agent)]

    started = time.time()
    stamp = f"{stage['id']}{'-' + label.lower() if label else ''}-run{visit}-{datetime.now():%H%M%S}"
    log_path = run_dir / "logs" / f"{stamp}.jsonl"
    # The dashboard reads `current` and tails the log while the stage runs.
    cur = {"stage": stage["id"], "agent": stage["agent"], "title": title, "visit": visit,
           "model": agent["model"], "effort": agent["effort"], "alongside": alongside,
           "worktree": bool(snapshot), "started": datetime.now().isoformat(), "log": f"logs/{log_path.name}"}
    with LOCK:
        run["current"].append(cur)
        save(run)
    log(f"{run['id']}: {title} ({stage['agent']}, {agent['model']}/{agent['effort']}, run {visit}) started"
        + (f" alongside {', '.join(alongside)}" if alongside else ""))
    report_progress(run)
    info: dict = {}
    code, stderr = call_claude(cmd, "\n".join(task), cwd, log_path, budget_watch(run), stage_env(agent), info)
    if stderr:
        (run_dir / "logs" / f"{stamp}.stderr").write_text(stderr)

    summary = streamlog.summarize(log_path)
    result = summary["result"] or {}
    entry = {"stage": stage["id"], "agent": stage["agent"], "title": title, "visit": visit,
             **({"kind": "task"} if not final else {}),
             "model": agent["model"], "effort": agent["effort"],
             "models": sorted(result.get("modelUsage") or {}) or [m for m in [summary["model"]] if m],
             "started": datetime.fromtimestamp(started).isoformat(), "finished": datetime.now().isoformat(),
             "seconds": round(time.time() - started - info.get("slept", 0)),
             "api_seconds": round((result.get("duration_api_ms") or 0) / 1000),
             "turns": result.get("num_turns"), "tokens": summary["tokens"],
             "cost_usd": result.get("total_cost_usd"), "tools": summary["tools"],
             "denials": len(result.get("permission_denials") or []),
             "session_id": result.get("session_id"), "log": f"logs/{log_path.name}",
             "near_limit": near_limit(summary, stderr)}
    if alongside:
        entry["alongside"] = alongside
    if absent:
        entry["missing_inputs"] = absent

    problem = failure(code, result, stderr)
    verdict = None
    if problem:
        entry.update(outcome=problem, error=f"{result.get('result', '')} {stderr}".strip()[:500])
        if problem == "error" and transient(code, result, stderr, log_path, info.get("slept", 0)):
            problem = "transient"
            entry["transient"] = True
        if info.get("slept"):
            entry["slept_seconds"] = info["slept"]
    elif not final:  # one step of several: the output file and verdict come with the last call
        entry.update(outcome="ok")
    elif not output.exists() or output.stat().st_mtime < started:
        problem = "error"
        entry.update(outcome="error", error=f"{stage['output']} was not written")
    else:
        verdicts = re.findall(r"^\**VERDICT:\s*([A-Z_]+)", output.read_text(), re.M)
        verdict = verdicts[-1] if verdicts else None
        if snapshot:  # the report goes back to the shared workspace
            (workspace / stage["output"]).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(output, workspace / stage["output"])
        shutil.copy(output, run_dir / "reports" / f"{stage['id']}-run{visit}.md")
        entry.update(outcome="ok", verdict=verdict)
        unwritten = []
        for a in extra:  # the other artifacts the stage promised: noted, not fatal
            made = cwd / a["path"]
            if made.is_file() and made.stat().st_mtime >= started:
                if snapshot:
                    (workspace / a["path"]).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy(made, workspace / a["path"])
            else:
                unwritten.append(a["path"])
        if unwritten:
            entry["missing_outputs"] = unwritten
            log(f"{run['id']}: {stage['title']} did not write {', '.join(unwritten)}")
    with LOCK:
        run["current"] = [c for c in run["current"] if c is not cur]
        run["history"].append(entry)
        if not problem and final:
            run["visits"][stage["id"]] = visit
            run["finished"].append(stage["id"])
        save(run)
    log(f"{run['id']}: {title} " + (f"failed: {entry['error'][:160]}" if problem else f"finished, verdict {verdict}"))
    report_progress(run)
    return problem or "ok", verdict


def gate_context(run: dict, workspace: Path, out_dir: Path) -> dict:
    """What a gate step measures from: the latest report of each role, and whether it predates the build."""
    built = last_build(run)
    sources = {}
    for role in ("tester", "reviewer", "security"):
        idx = max((i for i, h in enumerate(run["history"]) if h.get("agent") == role and h["outcome"] == "ok"),
                  default=-1)
        if idx >= 0:
            stage = stage_def(run, run["history"][idx]["stage"])
            sources[role] = {"path": str(workspace / stage["output"]), "stage": stage["title"], "stale": idx < built}
    tokens = sum(sum((h.get("tokens") or {}).values()) for h in run["history"] + run["decisions"])
    return {"workspace": str(workspace), "out_dir": str(out_dir), "conf": CONF.get("gates") or {},
            "sources": sources, "run_tokens": tokens, "env": auth.subscription_env()}


def run_gate(run: dict, gate: dict) -> str:
    """Measures a gate step: Katana runs the checks itself, with no CLI call. Returns ok or error."""
    run_dir = RUNS_DIR / run["id"]
    workspace = run_dir / "workspace"
    visit = run["visits"].get(gate["id"], 0) + 1
    out_dir = run_dir / "gates" / f"{gate['id']}-run{visit}"
    started = time.time()
    cur = {"stage": gate["id"], "agent": None, "kind": "gate", "title": gate["title"], "visit": visit,
           "model": None, "effort": None, "started": datetime.now().isoformat(),
           "log": f"gates/{out_dir.name}/gate.log"}
    with LOCK:
        run["current"].append(cur)
        save(run)
    log(f"{run['id']}: {gate['title']} (gate, run {visit}) measuring")
    entry = {"stage": gate["id"], "kind": "gate", "agent": None, "title": gate["title"], "visit": visit,
             "model": None, "effort": None, "models": [], "started": cur["started"], "tokens": {}, "tools": {},
             "log": cur["log"]}
    try:
        result = gates.evaluate(gate, gate_context(run, workspace, out_dir))
    except Exception as e:  # a crash in a measurement is retried like a failed stage, not a gate failure
        result = None
        entry.update(outcome="error", error=f"{type(e).__name__}: {e}"[:500])
    if result:
        target = stage_def(run, fail_target(run, gate))["title"]
        report = gates.render_report(gate, result, visit, target)
        (workspace / gate["output"]).parent.mkdir(parents=True, exist_ok=True)
        (workspace / gate["output"]).write_text(report)
        (run_dir / "reports" / f"{gate['id']}-run{visit}.md").write_text(report)
        entry.update(outcome="ok", verdict=result["verdict"], results=result["results"], tests=result["tests"],
                     findings=len(result["findings"]), blocking=result["blocking"], warnings=result["warnings"],
                     unmeasured=result.get("unmeasured") or [])
    entry.update(finished=datetime.now().isoformat(), seconds=round(time.time() - started))
    with LOCK:
        run["current"] = [c for c in run["current"] if c is not cur]
        run["history"].append(entry)
        if result:
            run["visits"][gate["id"]] = visit
            run["finished"].append(gate["id"])
        save(run)
    if result:
        log(f"{run['id']}: {gate['title']} {result['verdict']}: " + ", ".join(
            f"{r['label']} {gates.fmt_value(r)} {r['status']}" for r in result["results"]))
    else:
        log(f"{run['id']}: {gate['title']} failed to measure: {entry['error']}")
    report_progress(run)
    return entry["outcome"]


PREFLIGHT_FIXES = 2  # focused Developer calls spent making the tests runnable before the checking stages start


def preflight_fix(claude: str, run: dict, agents: list) -> str | None:
    """After a build: can the tests run at all? If not, the Developer gets a short focused call to fix that before the
    Test, Security and Review stages spend their time on it. Returns None, or the problem of a failed call."""
    g = CONF.get("gates") or {}
    builds = [s for s in agents if is_build(s)]
    if not builds or g.get("preflight", True) is False:
        return None
    build = builds[0]
    run_dir = RUNS_DIR / run["id"]
    workspace = run_dir / "workspace"
    for attempt in range(PREFLIGHT_FIXES + 1):
        out_dir = run_dir / "gates" / f"preflight-{len(run.get('preflights', [])) + 1}"
        res = gates.preflight(gate_context(run, workspace, out_dir))
        run.setdefault("preflights", []).append({"at": datetime.now().isoformat(), "ok": res["ok"], "detail": res["detail"],
                                                  "total": res["total"], "command": res["command"]})
        save(run)
        log(f"{run['id']}: preflight after {build['title']}: " + ("tests run: " if res["ok"] else "tests cannot run: ") + res["detail"])
        if res["ok"] or attempt == PREFLIGHT_FIXES:
            return None
        findings = "\n".join(f"- {f}" for f in res["findings"][:6])
        note = ("Katana ran the project's test command after your build and the tests cannot run, so the checking stages "
                f"would be wasted. Fix only that: {res['detail']}\n{findings}\n"
                "Make a test command work from the repository root, using the standard entry point of this project's "
                "language (its manifest or build file, such as package.json, pyproject.toml, go.mod, Cargo.toml, pom.xml, "
                "a Makefile `test` target or scripts/test), with at least one real test in it. Run it, commit, and put the "
                "exact command in README.md. Change nothing else.")
        outcome, _ = run_station_call(claude, run, build, [], None, task_note=note, label=f"fix tests {attempt + 1}", final=False)
        if outcome != "ok":
            error = next((h.get("error", "") for h in reversed(run["history"]) if h["stage"] == build["id"]), "")
            if outcome == "budget":
                return "budget"
            handle_problem(run, "limit" if outcome == "limit" else "error", build["title"], error)
            return "limit" if outcome == "limit" else "error"
    return None


def run_batch(claude: str, run: dict, batch: list) -> str | None:
    """Runs stages together: agent stages in parallel threads (at most max_parallel at once), then gate
    steps. Returns None, or the problem ('limit' / 'error') after recording it."""
    agents = [s for s in batch if not settings.is_gate(s)]
    if agents:
        catalog = catalog_for(run)
        workspace = RUNS_DIR / run["id"] / "workspace"
        snapshots = {}
        if CONF.get("worktrees") and len(agents) > 1:  # snapshot before the code-writing stage starts
            for s in agents:
                if not settings.writes_code(catalog, s):
                    snapshots[s["id"]] = make_snapshot(RUNS_DIR / run["id"], workspace,
                                                       f"{s['id']}-run{run['visits'].get(s['id'], 0) + 1}")
        width = max(1, min(int(CONF.get("max_parallel") or 1), len(agents)))
        titles = [s["title"] for s in agents]
        try:
            with ThreadPoolExecutor(max_workers=width) as pool:
                outcomes = list(pool.map(lambda s: run_station(claude, run, s, [t for t in titles if t != s["title"]],
                                                               snapshots.get(s["id"])), agents))
        finally:
            for path in filter(None, snapshots.values()):
                drop_snapshot(workspace, path)
        bad = [s for s, (outcome, _) in zip(agents, outcomes) if outcome != "ok"]
        if any(o == "budget" for o, _ in outcomes):
            return "budget"
        if bad and not any(o in ("limit", "error") for o, _ in outcomes) and run.get("transient", 0) < TRANSIENT_RETRIES:
            run["transient"] = run.get("transient", 0) + 1  # only connection drops: wait, then rerun what is not finished
            wait = min(30 * run["transient"], 180)
            log(f"{run['id']}: model connection dropped in {', '.join(s['title'] for s in bad)}; retry "
                f"{run['transient']}/{TRANSIENT_RETRIES} in {wait}s (not counted as an attempt)")
            save(run)
            time.sleep(wait)
            return run_batch(claude, run, [s for s in batch if s["id"] not in run["finished"]])
        if bad:
            problem = "limit" if any(o == "limit" for o, _ in outcomes) else "error"
            errors = "; ".join(next(h.get("error", "") for h in reversed(run["history"]) if h["stage"] == s["id"])
                               for s in bad)
            handle_problem(run, problem, ", ".join(s["title"] for s in bad), errors)
            return problem
        problem = preflight_fix(claude, run, agents)
        if problem:
            return problem
    for g in [s for s in batch if settings.is_gate(s)]:
        if run_gate(run, g) != "ok":
            handle_problem(run, "error", g["title"], run["history"][-1].get("error", ""))
            return "error"
    run["attempts"] = 0
    run["transient"] = 0
    return None

def hand_back(run: dict) -> None:
    """Fetches the run's branch into the project's repository, once the run has ended, then publishes it as
    the run's `git.publish` setting says (pull request, push, merge or nothing)."""
    info = run["git"]
    if not (info.get("handed_back") or info.get("error")):
        gitrepo.hand_back(info, RUNS_DIR / run["id"] / "workspace")
        save(run)
        log(f"{run['id']}: " + (f"branch {info['branch']} handed back to {info['repo']} ({info['commits']} commits)" if info.get("handed_back")
                                else f"could not hand the branch back: {info['error']}" if info.get("error") else "no new commits to hand back"))
    if info.get("handed_back") and "published" not in info:
        slug = run["id"].split("-", 2)[-1].replace("-", " ")
        stages = "\n".join(f"- {h['title']}: {h.get('outcome') or '-'}" + (f" ({h['verdict']})" if h.get("verdict") else "") for h in run["history"])
        body = (f"Opened by Katana for run `{run['id']}` (status: {run['status']}), from `{run['source']}`.\n\n"
                f"{info['commits']} commit{'s' if info['commits'] != 1 else ''} on `{info['branch']}`.\n\n{stages}\n")
        gitrepo.publish(info, run["status"], f"Katana: {slug}", body)
        save(run)
        pub = info["published"]
        log(f"{run['id']}: " + (f"could not publish branch {info['branch']}: {pub['error']}" if pub.get("error")
                                else {"local": "branch kept local", "pushed": f"branch pushed to origin", "pr": f"pull request {pub.get('url')}",
                                      "merged": f"merged into {pub.get('base')} on origin"}[pub["result"]]
                                + (f" ({pub['note']})" if pub.get("note") else "")))


def publish_line(g: dict) -> str:
    p = g.get("published")
    if not p:
        return ""
    what = (f" Publishing failed: {p['error']}." if p.get("error")
            else {"local": " Kept local; merge it yourself.", "pushed": " Pushed to origin; open a pull request.",
                  "pr": f" Pull request: {p.get('url')}", "merged": f" Merged into `{p.get('base')}` on origin."}[p["result"]])
    return what + (f" Note: {p['note']}." if p.get("note") else "")


def write_summary(run: dict) -> None:
    lines = [f"# Run {run['id']}", "",
             f"- Source: `{run['source']}`",
             f"- Mode: {run['mode']}",
             f"- Status: **{run['status']}**" + (f" ({run['reason']})" if run.get("reason") else ""),
             f"- Rework loops: {sum(run['loops'].values())}",
             "- Code: `workspace/` (git repo), reports: `reports/`, raw logs: `logs/`, gate measurements: `gates/`"]
    g = run.get("git")
    if g:
        lines.append(f"- Branch: `{g['branch']}` from `{g['base'][:8]}` in `{g['repo']}`: " + (
            f"{g['commits']} commit{'s' if g['commits'] != 1 else ''} handed back; review with `git log {g['branch']}`." + publish_line(g) if g.get("handed_back")
            else f"could not be handed back ({g['error']}); the work is in `workspace/`" if g.get("error")
            else "no new commits" if "commits" in g else "work in progress"))
    lines += ["",
             "| # | Phase | Stage | Agent | Run | Outcome | Verdict | Model | Effort | Seconds |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for n, h in enumerate(run["history"], 1):
        lines.append(f"| {n} | {phase_of(run, h['stage']) + 1} | {h['title']} | {h.get('agent') or 'Katana'} | "
                     f"{h['visit']} | {h['outcome']} | {h.get('verdict') or ''} | {h.get('model') or '-'} | "
                     f"{h.get('effort') or '-'} | {h['seconds']} |")
    gate_runs = [h for h in run["history"] if h.get("kind") == "gate" and h.get("results")]
    if gate_runs:
        lines += ["", "## Quality gates", ""]
        for h in gate_runs:
            lines.append(f"- **{h['title']}** run {h['visit']}: {h['verdict']} · " + "; ".join(
                f"{gates.condition_text(r)} → {gates.fmt_value(r)} {r['status']}" for r in h["results"]))
    blind = [h for h in gate_runs if h.get("unmeasured")]
    if blind:
        lines += ["", "**Not measured:** " + "; ".join(f"{h['title']} run {h['visit']} could not measure "
                                                        f"{', '.join(h['unmeasured'])}" for h in blind) +
                  ". A pass there says nothing about those conditions."]
    pre = run.get("preflights")
    if pre:
        lines += ["", f"Preflight after Build: {len(pre)} check(s); last: {'ok' if pre[-1]['ok'] else 'FAILED'} · {pre[-1]['detail']}"]
    if run.get("approvals"):
        lines += ["", "## Manual gateways", ""]
        lines += [f"- **{a['title']}** run {a.get('visit')}: {a['human']}" + (f" ({a['note']})" if a.get("note") else "")
                  + (f"; {'; '.join(a['reasons'])}" if a.get("reasons") else "") for a in run["approvals"]]
    if run["decisions"]:
        lines += ["", "## Orchestrator decisions", ""]
        lines += [f"{n}. **{', '.join(d.get('chosen') or []) if isinstance(d.get('chosen'), list) else d.get('chosen') or d['outcome']}**: "
                  f"{d.get('reason', '')} {d.get('override', '')}".rstrip()
                  for n, d in enumerate(run["decisions"], 1)]
    (RUNS_DIR / run["id"] / "SUMMARY.md").write_text("\n".join(lines) + "\n")


def report_back(run: dict) -> None:
    """Sends a finished run's outcome to the source it came from (a no-op for the input folder)."""
    try:
        TRIGGER.report(run, (RUNS_DIR / run["id"] / "SUMMARY.md").read_text())
    except Exception as e:  # a source being down must not lose the run's result
        log(f"{run['id']}: could not report back to {TRIGGER.name}: {e}")


def handle_problem(run: dict, problem: str, what: str, error: str) -> None:
    """Pauses the run on a usage limit; otherwise counts a retry and fails the run past the limit."""
    if problem == "limit":
        run["status"] = "paused"
        log(f"{run['id']}: usage limit hit, pausing until the next tick")
        return
    run["attempts"] += 1
    log(f"{run['id']}: {what} failed (attempt {run['attempts']}/{MAX_ATTEMPTS}): {error}")
    if run["attempts"] >= MAX_ATTEMPTS:
        run["status"] = "failed"
        run["reason"] = f"{what} failed {MAX_ATTEMPTS} times"


# ---------------------------------------------------------------- budgets + notifications

def usage(run: dict) -> tuple:
    """(tokens this run has used, tokens all runs used today), counting the in-memory copy of this run."""
    others = [r for r in load_runs() if r["id"] != run["id"]]
    return budget.run_tokens(run), budget.day_tokens(others + [run])


def budget_watch(run: dict):
    """A check for call_claude: stops the call once the run cap or the daily cap is reached. None if no caps."""
    if not any(budget.caps(CONF)):
        return None
    run_used, day_used = usage(run)

    def check(log_path: Path) -> str | None:
        live = budget.total(streamlog.summarize(log_path)["tokens"])
        kind = budget.breach(CONF, run_used + live, day_used + live)
        return {"run": "token cap per run reached", "day": "daily token cap reached"}.get(kind)
    return check


def stop_for_budget(run: dict, kind: str) -> bool:
    """Fails the run at its token cap, or pauses it (and the factory) at the daily cap.
    Returns False when the factory should stop for the day."""
    (run_used, day_used), (run_cap, day_cap) = usage(run), budget.caps(CONF)
    if kind == "run":
        run["status"] = "failed"
        run["reason"] = f"token cap per run reached: {run_used:,} of {run_cap:,} tokens"
        log(f"{run['id']}: {run['reason']}")
        return True
    run["status"] = "paused"
    run["reason"] = f"daily token cap reached: {day_used:,} of {day_cap:,} tokens today; resumes tomorrow"
    heartbeat(budget_paused_until=budget.next_reset().isoformat(), budget_notified=date.today().isoformat())
    log(f"{run['id']}: {run['reason']}")
    return False


def near_limit(summary: dict, stderr: str) -> dict | None:
    """Whether the CLI warned that the subscription's usage window is nearly used up."""
    info = summary.get("rate_limit") or {}
    util = info.get("utilization")
    util = util / 100 if isinstance(util, (int, float)) and util > 1 else util
    warned = info.get("status") == "allowed_warning" or NEAR_LIMIT_PATTERN.search(stderr or "")
    if not warned and not (isinstance(util, (int, float)) and util >= NEAR_LIMIT_UTILIZATION):
        return None
    resets = info.get("resetsAt")
    return {"status": info.get("status") or "warning", "utilization": util,
            "resets_at": datetime.fromtimestamp(resets).isoformat() if isinstance(resets, (int, float)) else None}


def pause_near_limit(run: dict) -> bool:
    """With 'pause when usage is near the limit' on, pauses the run after a stage that got a warning."""
    warning = run["history"][-1].get("near_limit") if run["history"] else None
    if not warning or not (CONF.get("budgets") or {}).get("pause_near_limit") or run["status"] != "running":
        return False
    run["status"] = "paused"
    run["reason"] = "usage is near the subscription limit" + (
        f"; resumes after {warning['resets_at'][11:16]}" if warning.get("resets_at") else "; resumes on a later scan")
    heartbeat(near_limit_until=warning.get("resets_at"), limit_hit=datetime.now().isoformat())
    log(f"{run['id']}: {run['reason']}")
    return True


def duration(seconds: float) -> str:
    """45s, 12m, 1h05m."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    return f"{minutes}m" if minutes < 60 else f"{minutes // 60}h{minutes % 60:02d}m"


def stage_seconds(run: dict, stage_id: str) -> float:
    """Working time of a stage so far: every finished call of it (build tasks included; time the machine slept is not
    in `seconds`) plus the call in flight."""
    total = sum(h.get("seconds") or 0 for h in run["history"] if h["stage"] == stage_id)
    for c in run.get("current", []):
        if c["stage"] == stage_id:
            total += max(0, (datetime.now() - datetime.fromisoformat(c["started"])).total_seconds())
    return total


def progress_text(run: dict) -> str:
    """A checklist of the run's stages for the Telegram status message: done, running, failed or not started,
    each with the time it took."""
    running = {c["stage"] for c in run.get("current", [])}
    lines = [f"{CONF.get('project') or 'Katana'}: {run['source']}", f"Run {run['id']} · {run['status']}"]
    worked = 0.0
    for s in flat(run):
        took = stage_seconds(run, s["id"])
        worked += took
        last = next((h for h in reversed(run["history"]) if h["stage"] == s["id"]), None)
        if s["id"] in running:
            title = next((c["title"] for c in run["current"] if c["stage"] == s["id"]), "")
            mark, note = "⏳", title.split(" · ", 1)[1] if " · " in title else "running"
        elif s["id"] in run.get("skipped", []):
            mark, note = "⏭", "skipped"
        elif not last:
            mark, note = "⬜", ""
        elif last.get("outcome") != "ok":
            mark, note = "❌", "error"
        elif last.get("verdict") and s.get("pass") and last["verdict"] not in s["pass"]:
            mark, note = "↩️", last["verdict"]
        else:
            mark, note = "✅", last.get("verdict") or ""
        lines.append(f"{mark} {s['title']}" + (f" ({note})" if note else "") + (f" · {duration(took)}" if took >= 1 else ""))
    lines.insert(2, f"Working time {duration(worked)}")
    return "\n".join(lines)


def report_progress(run: dict) -> None:
    """Updates the run's Telegram status message (a no-op unless Telegram and step updates are set up)."""
    try:
        for problem in notify.telegram_progress(CONF, run, progress_text(run)):
            log(f"{run['id']}: {problem}")
        save(run)  # remembers the message id so a restart keeps editing the same message
    except Exception as e:  # status updates must never stop a run
        log(f"{run['id']}: status update failed: {e}")


def announce(run: dict) -> None:
    """Sends a notification when a run reaches done, failed, blocked or paused (once per status)."""
    status = run["status"]
    if status not in settings.NOTIFY_EVENTS or run.get("notified") == status:
        return
    run["notified"] = status
    text = run.get("reason") or {"done": "Every stage finished.",
                                 "paused": "Usage limit reached; it resumes on a later scan."}.get(status, status)
    for problem in notify.send(CONF, status, run["source"], text):
        log(f"{run['id']}: {problem}")
    report_progress(run)


def factory_paused() -> bool:
    """True while the daily token cap, or a near-limit warning, holds the factory until a later time."""
    beat, (_, day_cap) = read_beat(), budget.caps(CONF)
    used = budget.day_tokens(load_runs())
    if day_cap and used >= day_cap:
        until = budget.next_reset()
        heartbeat(budget_paused_until=until.isoformat())
        log(f"daily token cap reached ({used:,} of {day_cap:,} tokens); paused until {until:%Y-%m-%d %H:%M}")
        if beat.get("budget_notified") != date.today().isoformat():
            heartbeat(budget_notified=date.today().isoformat())
            for problem in notify.send(CONF, "paused", "Daily token cap reached",
                                       f"{used:,} of {day_cap:,} tokens used today. The factory resumes tomorrow."):
                log(problem)
        return True
    if beat.get("budget_paused_until"):
        heartbeat(budget_paused_until=None)
    until = beat.get("near_limit_until")
    if until and (CONF.get("budgets") or {}).get("pause_near_limit") and datetime.fromisoformat(until) > datetime.now():
        log(f"usage is near the subscription limit; paused until {until[11:16]}")
        return True
    return False


def process(claude: str, run: dict) -> bool:
    """Drives a run, then sends any notification. Returns False if the tick should stop (usage limit or
    daily token cap)."""
    keep_going = drive(claude, run)
    announce(run)
    save(run)
    return keep_going


def drive(claude: str, run: dict) -> bool:
    """Drives a run until it finishes or pauses. Returns False if a usage limit was hit."""
    if run["status"] == "approval":
        apply_decision(run)
    run["status"] = "running"
    run["current"] = []  # anything listed here was cut off when the factory last stopped
    run.pop("reason", None)
    while run["status"] == "running":
        used = sum(h.get("kind") not in ("gate", "task") for h in run["history"])
        if used >= int(CONF.get("max_stations", 20)):
            run["status"] = "failed"
            run["reason"] = f"stopped after {used} stages (limit {CONF.get('max_stations')})"
            break
        kind = budget.breach(CONF, *usage(run)) if any(budget.caps(CONF)) else None
        if kind:
            if not stop_for_budget(run, kind):
                save(run)
                return False
            break
        if run["mode"] == "auto" and not run["next"]:
            choice = decide(claude, run)
            if choice == "budget":
                continue
            if choice in ("limit", "error"):
                handle_problem(run, choice, "orchestrator", run["decisions"][-1].get("error", ""))
                save(run)
                if run["status"] != "failed":
                    return run["status"] != "paused"
                break
            run["attempts"] = 0
            if choice == ["done"]:
                run["status"] = "done"
                break
            run["next"] = choice
            save(run)
        if run["mode"] == "auto":
            batch = [stage_def(run, i) for i in run["next"]]
        else:
            batch = skip_disabled(run, run["pipeline"][run["phase"]])
        problem = run_batch(claude, run, [s for s in batch if s["id"] not in run["finished"]])
        if problem == "budget":
            if not stop_for_budget(run, budget.breach(CONF, *usage(run)) or "run"):
                save(run)
                return False
            break
        if problem:
            save(run)
            if run["status"] != "failed":
                return run["status"] != "paused"
            break
        if run.get("notified") == "paused":
            run.pop("notified")  # it made progress since the last pause notification
        if run["mode"] == "auto":
            settle(run, batch)
        else:
            advance_phase(run)
        if pause_near_limit(run):
            save(run)
            return False
        save(run)
    save(run)
    if run.get("git") and run["status"] in ("done", "failed", "blocked"):
        hand_back(run)
    write_summary(run)
    log(f"{run['id']}: {run['status']}")
    if run["status"] in ("done", "failed", "blocked"):
        report_back(run)
    return True


# ---------------------------------------------------------------- commands

def scan(project: Path, scheduled: bool = True) -> None:
    """One scan of one project: resumes its unfinished runs, then claims and runs new requirements until
    none are left. scheduled=False (Run now, `run`) claims files without waiting for them to settle."""
    kind = settings.trigger(settings.load(Path(project)))["type"]
    settle = (WATCH_SETTLE_SECONDS if kind == "folder-watch" else triggers.SETTLE_SECONDS) if scheduled else 0
    configure(project, settle)
    with open(RUNS_DIR / ".lock", "w") as lock:
        try:
            plat.lock(lock)
        except BlockingIOError:
            log("another tick is still running, skipping")
            return
        heartbeat(state="scanning", error=None, tick_started=datetime.now().isoformat())
        try:
            if kind == "folder-watch" and scheduled:  # launchd fired as the file appeared; let it finish
                deadline = time.time() + WATCH_WAIT_SECONDS
                while time.time() < deadline and any(i.waiting for i in TRIGGER.fetch()):
                    time.sleep(1)
            claude = auth.find_claude()
            heartbeat(auth=auth.check(claude), cli=claude)
            if factory_paused():
                return
            todo = [r for r in load_runs() if r["status"] in ("running", "paused")
                    or (r["status"] == "approval" and (r.get("approval") or {}).get("decision"))] + claim_new_inputs()
            while todo:
                run = todo.pop(0)
                heartbeat(state="working", run=run["id"])
                if not process(claude, run):
                    heartbeat(limit_hit=datetime.now().isoformat())
                    break
                if not todo:  # requirements that arrived while this run was busy
                    todo = claim_new_inputs()
        except SystemExit as e:
            heartbeat(error=str(e))
            raise
        finally:
            heartbeat(state="idle", run=None, tick_finished=datetime.now().isoformat())


def scan_all(only_due: bool) -> None:
    """Scans every folder-interval and folder-watch project in this process, one after another."""
    failed = []
    for folder, conf in dispatch.service_projects():
        if only_due and not dispatch.due(folder, conf):
            continue
        try:
            scan(folder)
        except SystemExit as e:
            failed.append(f"{folder}: {e}")
    if failed:
        raise SystemExit("\n".join(failed))


def dispatch_due() -> None:
    """What the service runs: starts a background worker for each project that is due and not already busy."""
    for folder, conf in dispatch.service_projects():
        if dispatch.due(folder, conf) and not dispatch.busy(folder):
            dispatch.spawn_worker(folder, scheduled=True)


def project_arg(value: str | None) -> Path:
    folder = Path(value).expanduser().resolve() if value else settings.home()
    if not folder:
        raise SystemExit("No project selected. Pass --project PATH, or pick one in the dashboard.")
    if not folder.is_dir():
        raise SystemExit(f"Project folder not found: {folder}")
    return folder


def status(project: Path) -> None:
    configure(project)
    runs = load_runs()
    if not runs:
        print(f"No runs yet. Drop a requirements .md file into {INPUT_DIR}.")
    for r in runs:
        at = f"phase {r['phase'] + 1}/{len(r['pipeline'])}" if r["phase"] is not None and r["status"] != "done" \
            else ",".join(r["next"]) or "-"
        print(f"{r['id']:<50} {r['status']:<8} {r['mode']:<13} at={at:<15} "
              f"stages run={len(r['history'])} loops={sum(r['loops'].values())}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = parser.add_subparsers(dest="command")
    for name in ("run", "status"):
        p = sub.add_parser(name)
        p.add_argument("--project", help="project folder (default: the active project)")
        if name == "run":
            p.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)  # set by dispatch
    for name in ("tick", "watch", "dispatch"):
        sub.add_parser(name)
    p = sub.add_parser("service-plist", help="print the launchd plist (used by scripts/install-service.sh)")
    p.add_argument("--path", default=os.environ.get("PATH", ""), help="PATH for the agents")
    args = parser.parse_args(sys.argv[1:] or ["tick"])

    if args.command == "run":
        folder = project_arg(args.project)
        if not args.scheduled:
            projects.open_project(folder, activate=False)  # a project run from the CLI shows up in the dashboard
        scan(folder, scheduled=args.scheduled)
    elif args.command == "tick":
        scan_all(only_due=False)
    elif args.command == "dispatch":
        plat.redirect_std_streams(dispatch.LAUNCHD_LOG)
        dispatch_due()
    elif args.command == "watch":
        print(f"watching {len(dispatch.service_projects())} project(s); checking every "
              f"{dispatch.DISPATCH_SECONDS}s (Ctrl+C to stop)", flush=True)
        while True:
            try:
                scan_all(only_due=True)
            except SystemExit as e:
                print(f"scan aborted: {e}", flush=True)
            time.sleep(dispatch.DISPATCH_SECONDS)
    elif args.command == "status":
        status(project_arg(args.project))
    elif args.command == "service-plist":
        sys.stdout.buffer.write(dispatch.plist(args.path))


if __name__ == "__main__":
    plat.ensure_utf8()
    main()
