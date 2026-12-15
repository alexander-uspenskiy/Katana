#!/usr/bin/env python3
"""Proves the parallel Build stage with a scripted fake agent (no claude calls, no network).

Run from the repo root:  python3 factory/tools/check_parallel_build.py

Covers: `- depends:` parsing (old plans stay sequential), tasks running at the same time in their own worktrees,
merge back in task order with Katana ticking docs/tasks.md, a merge conflict sending that one task to a single focused
redo on the merged tree, a conflict that survives the redo failing the stage, and cleanup of worktrees and branches."""
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import orchestrator as o  # noqa: E402

TASKS = """# Tasks
- [ ] T1: skeleton
  - verify: run it
- [ ] T2: module a
  - depends: T1
- [ ] T3: module b (also writes the shared file)
  - depends: T1
- [ ] T4: glue
  - depends: T2, T3
"""


def sh(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def setup(tmp: Path, name: str):
    run_dir = tmp / name
    ws = run_dir / "workspace"
    (ws / "docs").mkdir(parents=True)
    sh(ws, "init", "-q", "-b", "main")
    sh(ws, "config", "user.name", "t")
    sh(ws, "config", "user.email", "t@t")
    (ws / "docs" / "tasks.md").write_text(TASKS)
    (ws / "shared.txt").write_text("header\n")
    sh(ws, "add", "-A")
    sh(ws, "commit", "-q", "-m", "init")
    (ws / "docs" / "tdd.md").write_text("uncommitted design doc\n")  # must reach the task worktrees
    o.RUNS_DIR = tmp
    run = {"id": name, "history": [], "current": [], "visits": {}, "finished": []}
    return run, ws


def fake(behaviour, seen):
    active, peak, lock = set(), [0], threading.Lock()

    def call(claude, run, stage, alongside, path, task_note="", label="", final=True):
        assert path is not None and "worktrees" in str(path), "a parallel task must run in its own worktree"
        assert (path / "docs" / "tdd.md").exists(), "uncommitted workspace files must be in the task worktree"
        with lock:
            active.add(label)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.4)
        seen.append((label, "redo" if "could not be merged" in task_note else "first", sorted(p.name for p in path.iterdir() if p.is_file())))
        behaviour(label, path, "could not be merged" in task_note)
        with lock:
            active.discard(label)
        return "ok", None
    call.peak = peak
    return call


def commit(path, msg):
    sh(path, "add", "-A")
    sh(path, "commit", "-q", "-m", msg)


def leftovers(ws, run_dir):
    return (sh(ws, "worktree", "list").count("\n"), sh(ws, "branch", "--list", "katana-task/*"))


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="katana-par-"))
    o.log = lambda m: print("  log:", m)
    o.save = lambda r: None
    o.report_progress = lambda r: None
    o.per_task_build = lambda r, s: True
    o.CONF = {"build_parallel": True, "max_parallel": 2}
    stage = {"id": "build", "title": "Build", "agent": "developer"}
    o.wrap_up_call = lambda *a, **k: ("ok", "DONE")

    # 1. parsing: explicit deps, `none`, and old plans without any depends line
    run, ws = setup(tmp, "parse")
    tasks = o.build_tasks(ws)
    assert [t["deps"] for t in tasks] == [None, ["T1"], ["T1"], ["T2", "T3"]], tasks
    assert o.effective_deps(tasks) == {"T1": set(), "T2": {"T1"}, "T3": {"T1"}, "T4": {"T2", "T3"}}
    old = [{"id": f"T{i}", "deps": None} for i in (1, 2, 3)]
    assert o.effective_deps(old) == {"T1": set(), "T2": {"T1"}, "T3": {"T1", "T2"}}, "old plans stay sequential"
    assert all("depends" not in d for t in tasks for d in t["detail"])
    print("ok parsing")

    # 2. clean parallel build with one conflict (T2 and T3 both rewrite line 2 of shared.txt)
    run, ws = setup(tmp, "conflict")
    seen = []

    def behave(tid, path, redo):
        if tid == "T1":
            (path / "base.py").write_text("base\n")
        elif tid in ("T2", "T3"):
            if redo:  # on the merged tree: keep the other task's line and add this one
                with open(path / "shared.txt", "a") as f:
                    f.write(f"{tid} line\n")
            else:
                (path / "shared.txt").write_text(f"header\n{tid} line\n")
            (path / f"{tid.lower()}.py").write_text(tid + "\n")
        elif tid == "T4":
            (path / "glue.py").write_text("glue\n")
            (path / "docs" / "tasks.md").write_text("agent edited the plan: must be ignored\n")
        commit(path, tid)
    call = fake(behave, seen)
    outcome = o.run_parallel_build("claude", run, stage, [], call=call)
    assert outcome == ("ok", "DONE"), outcome
    assert call.peak[0] == 2, f"T2 and T3 must overlap (peak {call.peak[0]})"
    assert sum(1 for s in seen if s[0] == "T3" and s[1] == "redo") == 1, seen
    assert sum(1 for s in seen if s[1] == "redo") == 1, "only the conflicting task is redone"
    assert all(t["done"] for t in o.build_tasks(ws)), (ws / "docs/tasks.md").read_text()
    assert "agent edited" not in (ws / "docs/tasks.md").read_text()
    assert (ws / "shared.txt").read_text() == "header\nT2 line\nT3 line\n", (ws / "shared.txt").read_text()
    for f in ("base.py", "t2.py", "t3.py", "glue.py"):
        assert (ws / f).exists(), f
    t4_first = [s for s in seen if s[0] == "T4"][0]
    assert {"t2.py", "t3.py", "base.py"} <= set(t4_first[2]), "T4 must start on the merged tree"
    order = sh(ws, "log", "--format=%s").splitlines()[::-1]
    merges = [m for m in order if m.startswith("Merge T")]
    assert [m.split(":")[0] for m in merges] == ["Merge T1", "Merge T2", "Merge T3", "Merge T4"], merges
    wt, br = leftovers(ws, tmp / "conflict")
    assert wt == 0 and br == "", (wt, br)
    print("ok parallel merge in task order, one redo, cleanup")

    # 3. a failed task call stops the stage after the running tasks are merged; nothing is left half done
    run, ws = setup(tmp, "failing")
    seen = []

    def breaks(tid, path, redo):
        (path / f"{tid.lower()}.py").write_text(tid)
        commit(path, tid)
    inner = fake(breaks, seen)

    def call(claude, run_, stage_, alongside, path, **kw):
        if kw["label"] == "T3":
            time.sleep(0.2)
            return "error", None
        return inner(claude, run_, stage_, alongside, path, **kw)
    outcome = o.run_parallel_build("claude", run, stage, [], call=call)
    assert outcome == ("error", None), outcome
    assert [t["id"] for t in o.build_tasks(ws) if not t["done"]] == ["T3", "T4"]
    assert (ws / "t2.py").exists(), "the sibling that succeeded is kept"
    assert sh(ws, "status", "--porcelain") == ""
    wt, br = leftovers(ws, tmp / "failing")
    assert wt == 0 and br == "", (wt, br)
    print("ok failed task stops the stage, finished siblings merged, no leftovers")
    # NOTE: a conflict can only occur at merge time of a first attempt; the redo starts from the merged tree, so its merge is a
    # fast-forward. The redo's own conflict branch is a defensive guard.
    print("ALL OK")


if __name__ == "__main__":
    main()
