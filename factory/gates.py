"""Katana quality gates: plan steps that Katana measures itself, with no LLM call.

A gate step has conditions such as `coverage >= 80`. Each condition reads one metric:

- test_pass_rate     runs the project's test command and reads the result in whatever form the runner gives it:
                     JUnit XML (written to {junit} or found in the workspace), the runner's own summary line
                     (pytest, unittest, node, go, cargo, maven, dotnet, jest, mocha, rspec, phpunit, ...) or,
                     failing both, its exit code
- coverage           reads coverage.py JSON, istanbul, lcov, Cobertura, JaCoCo or a Go cover profile, found in
                     the workspace or printed by the runner
- security_findings  counts findings at or above a severity, from bandit / semgrep / pip-audit when
                     installed, otherwise from the Security Engineer's findings table
- acceptance_pass    the share of acceptance criteria the Tester's report marks PASS
- review_must_fix    the Code Reviewer's must-fix count
- run_tokens         tokens the run has spent so far

A metric that can't be measured (no test command, coverage.py not installed) is `unavailable`; the
`when_unavailable` setting decides whether that warns, blocks or is ignored. Used by the orchestrator
(evaluate) and by settings validation (the tables below).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

METRICS = {
    "test_pass_rate": {"label": "Test pass rate", "unit": "%", "op": ">=", "value": 100},
    "coverage": {"label": "Coverage", "unit": "%", "op": ">=", "value": 80},
    "security_findings": {"label": "Security findings", "unit": "", "op": "<=", "value": 0, "level": "high"},
    "acceptance_pass": {"label": "Acceptance criteria passing", "unit": "%", "op": ">=", "value": 100},
    "review_must_fix": {"label": "Review must-fix items", "unit": "", "op": "<=", "value": 0},
    "review_should_fix": {"label": "Review should-fix items", "unit": "", "op": "<=", "value": 3},
    "run_tokens": {"label": "Run tokens", "unit": "tokens", "op": "<=", "value": 5_000_000},
}
OPS = {">=": lambda a, b: a >= b, ">": lambda a, b: a > b, "<=": lambda a, b: a <= b,
       "<": lambda a, b: a < b, "==": lambda a, b: a == b}
SEVERITIES = ["block", "warn"]
LEVELS = ["critical", "high", "medium", "low"]  # a security condition counts findings at this level or worse
UNAVAILABLE = ["warn", "block", "ignore"]
SECURITY_SOURCES = ["auto", "tools", "report", "both"]
REPORT = "docs/gate-report.md"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".tox", ".mypy_cache"}

TOOLS_DIR = Path(__file__).resolve().parent / "tools"
AC_ROW = re.compile(r"^\|\s*\**(AC-\d+(?:\.\d+)?)\**\s*\|(.+)$", re.M)
SEVERITY_CELL = re.compile(r"^\**(critical|high|medium|low|info)\**$", re.I)
MUST_FIX_LINE = re.compile(r"^\**MUST_FIX:\**\s*(\d+)", re.M)
SHOULD_FIX_LINE = re.compile(r"^\**SHOULD_FIX:\**\s*(\d+)", re.M)


# ---------------------------------------------------------------- report parsing

def parse_acceptance(text: str) -> dict:
    """The acceptance table in the Tester's report: `| AC-1.1 | test name | PASS |`."""
    items = {}
    for m in AC_ROW.finditer(text or ""):
        cells = [c.strip(" *`") for c in m.group(2).split("|")]
        result = next((c.upper() for c in cells if c.upper() in ("PASS", "FAIL")), None)
        test = next((c for c in cells if c and c.upper() not in ("PASS", "FAIL")), "")
        if result:
            items[m.group(1)] = {"id": m.group(1), "test": test, "result": result}
    items = list(items.values())
    return {"total": len(items), "pass": sum(i["result"] == "PASS" for i in items), "items": items}


def section_items(text: str, heading: str) -> list:
    """Numbered items under a `**Must fix**` / `## Must fix` heading, up to the next heading."""
    out, inside = [], False
    for line in (text or "").splitlines():
        bare = line.strip().strip("#*: ").lower()
        if re.match(r"^(#+\s|\*\*|__)", line.strip()):
            inside = bare.startswith(heading)
            continue
        if inside:
            m = re.match(r"^\s*\d+[.)]\s+(.+)", line)
            if m:
                out.append(m.group(1).strip())
    return out


def parse_review(text: str) -> dict:
    items = section_items(text, "must fix")
    m = MUST_FIX_LINE.findall(text or "")
    count = int(m[-1]) if m else len(items)
    should = section_items(text, "should fix")
    n = SHOULD_FIX_LINE.findall(text or "")
    return {"count": count, "items": items, "should": should, "should_count": int(n[-1]) if n else len(should)}


def parse_security_report(text: str) -> list:
    """Rows of the Security Engineer's findings table: any table row with a severity cell."""
    findings = []
    for line in (text or "").splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        sev = next((c for c in cells if SEVERITY_CELL.match(c)), None)
        if sev:
            rest = [c for c in cells if c is not sev and c and not re.fullmatch(r"[-: ]+", c)]
            findings.append({"severity": sev.strip("*").lower(), "text": " · ".join(rest)[:300],
                             "source": "security report"})
    return findings


# ---------------------------------------------------------------- measuring

def run_cmd(cmd: str, cwd: Path, log: Path, timeout: int, env: dict) -> tuple:
    """Runs a shell command from settings. Returns (exit code, output). 127 means not found."""
    try:
        proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
        out, code = (proc.stdout or "") + (proc.stderr or ""), proc.returncode
    except subprocess.TimeoutExpired as e:
        out, code = f"{e.stdout or ''}\ntimeout after {timeout}s", -1
    with open(log, "a") as f:
        f.write(f"$ {cmd}\n{out}\n[exit {code}]\n\n")
    return code, out


def has_module(name: str) -> bool:
    return subprocess.run([sys.executable, "-c", f"import {name}"], capture_output=True).returncode == 0


def walk_files(workspace: Path):
    """The project's own files (no git data, dependencies or virtualenvs), skipping those folders without entering them."""
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            yield Path(root) / name


def project_files(workspace: Path):
    return walk_files(workspace)


PY_PROJECT_FILES = {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini", "tox.ini"}


def is_python_project(workspace: Path) -> bool:
    """True when the workspace is a Python project. A package.json project that keeps a helper script in
    Python is not one: only Python project files or Python test files count, unless nothing else is there."""
    files = list(project_files(workspace))
    if not any(p.suffix == ".py" for p in files):
        return False
    if not (workspace / "package.json").exists():
        return True
    return any(p.parent == workspace and p.name in PY_PROJECT_FILES
               or p.suffix == ".py" and (p.name.startswith("test_") or p.name.endswith("_test.py"))
               for p in files)


def _scripts(workspace: Path) -> dict:
    data = _json(workspace / "package.json")
    return (data.get("scripts") or {}) if isinstance(data, dict) else {}


def _make_target(workspace: Path, target: str) -> bool:
    for name in ("Makefile", "makefile", "GNUmakefile"):
        try:
            if re.search(rf"^{re.escape(target)}\s*:", (workspace / name).read_text(errors="replace"), re.M):
                return True
        except OSError:
            continue
    return False


def _any(workspace: Path, *patterns: str) -> bool:
    return any(next(workspace.glob(p), None) is not None for p in patterns)


def detect(workspace: Path) -> dict:
    """Default test and coverage commands for the project in the workspace, for any language Katana knows the
    conventions of. Returns {stack, test, coverage, tool, standalone_coverage}: `tool` is the executable the test
    command needs (checked before running), `coverage` a command that writes {coverage} after the tests, and
    `standalone_coverage` a command that runs the tests with coverage on its own (`npm run coverage`, `make coverage`)."""
    py = sys.executable
    w = workspace
    none = {"stack": None, "test": "", "coverage": "", "tool": None, "standalone_coverage": ""}
    scripts = _scripts(w)
    out = dict(none)
    if is_python_project(w):
        runner = f"-m pytest -q --junitxml={{junit}}" if has_module("pytest") \
            else f"{shlex.quote(str(TOOLS_DIR / 'unittest_junit.py'))} {{junit}}"
        if has_module("coverage"):
            return dict(none, stack="python", tool=py, test=f"{py} -m coverage run --source=. --omit='test*,*/test*' {runner}",
                        coverage=f"{py} -m coverage json -q -o {{coverage}}")
        return dict(none, stack="python", tool=py, test=f"{py} {runner}")
    if (w / "package.json").exists():
        out.update(stack="node", tool="npm" if scripts.get("test") else "node")
        if scripts.get("test") and "node --test" not in scripts["test"]:
            out["test"] = "npm test --silent"  # jest, vitest, mocha ...: read their summary or the JUnit they write
        else:
            out["test"] = ("node --test --experimental-test-coverage --test-reporter=junit "
                           "--test-reporter-destination={junit} --test-reporter=lcov --test-reporter-destination={coverage}")
        if scripts.get("coverage"):
            out["standalone_coverage"] = "npm run coverage --silent"
        return out
    if (w / "go.mod").exists():
        return dict(none, stack="go", tool="go", test="go test ./... -cover -coverprofile={coverage}")
    if (w / "Cargo.toml").exists():
        return dict(none, stack="rust", tool="cargo", test="cargo test")
    if (w / "pom.xml").exists():
        return dict(none, stack="java", tool="mvn", test="mvn -B -q test")
    if _any(w, "build.gradle", "build.gradle.kts"):
        wrapper = (w / "gradlew").exists()
        return dict(none, stack="java", tool="./gradlew" if wrapper else "gradle",
                    test="./gradlew test" if wrapper else "gradle test")
    if _any(w, "*.sln", "*.csproj", "*.fsproj"):
        return dict(none, stack="dotnet", tool="dotnet", test="dotnet test")
    if (w / "Gemfile").exists() and (w / "spec").is_dir():
        return dict(none, stack="ruby", tool="bundle", test="bundle exec rspec")
    if (w / "composer.json").exists():
        return dict(none, stack="php", tool="composer", test="composer test")
    if (w / "mix.exs").exists():
        return dict(none, stack="elixir", tool="mix", test="mix test")
    if (w / "Package.swift").exists():
        return dict(none, stack="swift", tool="swift", test="swift test")
    for script in ("scripts/test", "scripts/test.sh", "test.sh"):  # any language: the project's own entry point
        if (w / script).is_file():
            return dict(none, stack="script", tool=None, test=f"./{script}")
    if _make_target(w, "test") or _make_target(w, "check"):
        return dict(none, stack="make", tool="make", test="make test" if _make_target(w, "test") else "make check",
                    standalone_coverage="make coverage" if _make_target(w, "coverage") else "")
    return none


def _merge(parts: list) -> dict | None:
    parts = [p for p in parts if p]
    if not parts:
        return None
    return {"total": sum(p["total"] for p in parts), "failed": sum(p["failed"] for p in parts),
            "skipped": sum(p["skipped"] for p in parts), "failures": [f for p in parts for f in p["failures"]]}


def parse_junit(path: Path) -> dict | None:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    cases = list(root.iter("testcase"))
    failures, skipped = [], 0
    for c in cases:
        bad = c.find("failure") if c.find("failure") is not None else c.find("error")
        if c.find("skipped") is not None:
            skipped += 1
        elif bad is not None:
            name = ".".join(x for x in (c.get("classname"), c.get("name")) if x)
            msg = bad.get("message") or ((bad.text or "").strip().splitlines() or [""])[-1]
            failures.append({"name": name, "message": msg[:300]})
    return {"total": len(cases), "failed": len(failures), "skipped": skipped, "failures": failures}


def _xml_head(path: Path, n: int = 2048) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(n).decode("utf-8", "replace")
    except OSError:
        return ""


def discover_junit(workspace: Path, since: float) -> dict | None:
    """JUnit XML that a runner wrote on its own during this run (surefire, gradle, dotnet, jest-junit, ...), found
    anywhere in the workspace: every .xml file newer than `since` whose root is a testsuite(s)."""
    parts = []
    for p in walk_files(workspace):
        if p.suffix == ".xml":
            try:
                fresh = p.stat().st_mtime >= since
            except OSError:
                continue
            if fresh and re.search(r"<testsuites?\b", _xml_head(p)):
                parts.append(parse_junit(p))
    return _merge(parts)


def _counts(passed: int, failed: int, skipped: int = 0) -> dict:
    return {"total": passed + failed + skipped, "failed": failed, "skipped": skipped, "failures": []}


def _n(m, i: int) -> int:
    return int(m.group(i)) if m and m.group(i) else 0


def _sum_re(output: str, pattern: str, group_count: int) -> list | None:
    rows = [m for m in re.finditer(pattern, output, re.M)]
    if not rows:
        return None
    return [sum(_n(m, i) for m in rows) for i in range(1, group_count + 1)]


def _pytest(o):
    m = re.search(r"=+ (.*?(?:passed|failed|error).*?) in [\d.]+s", o) or re.search(r"^(\d+ (?:passed|failed).*) in [\d.]+s", o, re.M)
    if not m:
        return None
    n = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|errors?|skipped)", m.group(1))}
    return _counts(n.get("passed", 0), n.get("failed", 0) + n.get("error", 0) + n.get("errors", 0), n.get("skipped", 0))


def _unittest(o):
    m = re.search(r"^Ran (\d+) tests? in", o, re.M)
    if not m:
        return None
    bad = re.search(r"FAILED \((.*?)\)", o)
    c = dict((k, int(v)) for k, v in re.findall(r"(\w+)=(\d+)", bad.group(1))) if bad else {}
    return {"total": int(m.group(1)), "failed": c.get("failures", 0) + c.get("errors", 0), "skipped": c.get("skipped", 0),
            "failures": []}


def _node(o):  # node --test: TAP ("# tests 5") or the spec reporter ("ℹ tests 5")
    m = re.search(r"^(?:#|ℹ) tests (\d+)", o, re.M)
    if not m:
        return None
    fail = re.search(r"^(?:#|ℹ) fail (\d+)", o, re.M)
    skip = re.search(r"^(?:#|ℹ) skipped (\d+)", o, re.M)
    return {"total": int(m.group(1)), "failed": int(fail.group(1)) if fail else 0,
            "skipped": int(skip.group(1)) if skip else 0, "failures": []}


def _plain(o):  # "69 passed, 0 failed"
    m = re.search(r"^(\d+ passed(?:, \d+ (?:failed|errors?|skipped))*)\s*$", o, re.M)
    if not m:
        return None
    n = {k: int(v) for v, k in re.findall(r"(\d+) (passed|failed|errors?|skipped)", m.group(1))}
    return _counts(n.get("passed", 0), n.get("failed", 0) + n.get("error", 0) + n.get("errors", 0), n.get("skipped", 0))


def _jest(o):  # jest and vitest: "Tests:  1 failed, 2 skipped, 5 passed, 8 total"
    m = re.search(r"^\s*Tests:\s+(.*?\d+ total)", o, re.M)
    if not m:
        return None
    n = {k: int(v) for v, k in re.findall(r"(\d+) (failed|skipped|todo|passed|total)", m.group(1))}
    return {"total": n.get("total", 0), "failed": n.get("failed", 0), "skipped": n.get("skipped", 0) + n.get("todo", 0),
            "failures": []}


def _mocha(o):
    ok = re.search(r"^\s*(\d+) passing", o, re.M)
    if not ok:
        return None
    bad, pend = re.search(r"^\s*(\d+) failing", o, re.M), re.search(r"^\s*(\d+) pending", o, re.M)
    return _counts(int(ok.group(1)), int(bad.group(1)) if bad else 0, int(pend.group(1)) if pend else 0)


def _go(o):
    passed, failed = len(re.findall(r"^\s*--- PASS:", o, re.M)), len(re.findall(r"^\s*--- FAIL:", o, re.M))
    if passed or failed:
        return _counts(passed, failed, len(re.findall(r"^\s*--- SKIP:", o, re.M)))
    ok, bad = len(re.findall(r"^ok\s+\S+", o, re.M)), len(re.findall(r"^FAIL\s+\S+", o, re.M))
    return _counts(ok, bad) if ok or bad else None  # without -v: one "test" per package


def _cargo(o):
    t = _sum_re(o, r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored", 3)
    return _counts(t[0], t[1], t[2]) if t else None


def _maven(o):
    rows = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)(?:, Skipped: (\d+))?\s*$", o, re.M)  # the totals line has no "Time elapsed"
    if not rows:
        return None
    run, fail, err, skip = (int(x or 0) for x in rows[-1])
    return {"total": run, "failed": fail + err, "skipped": skip, "failures": []}


def _dotnet(o):
    m = re.search(r"(?:Passed|Failed)!\s+-\s+Failed:\s+(\d+),\s+Passed:\s+(\d+),\s+Skipped:\s+(\d+)", o)
    return _counts(int(m.group(2)), int(m.group(1)), int(m.group(3))) if m else None


def _examples(o):  # rspec "5 examples, 1 failure", elixir "5 tests, 1 failure"
    m = re.search(r"^(\d+) (?:examples?|tests?), (\d+) failures?(?:, (\d+) (?:pending|skipped))?", o, re.M)
    return _counts(int(m.group(1)) - int(m.group(2)) - _n(m, 3), int(m.group(2)), _n(m, 3)) if m else None


def _phpunit(o):
    m = re.search(r"^OK \((\d+) tests?", o, re.M)
    if m:
        return _counts(int(m.group(1)), 0)
    m = re.search(r"^Tests: (\d+), Assertions: \d+(?:, Failures: (\d+))?(?:, Errors: (\d+))?", o, re.M)
    return _counts(int(m.group(1)) - _n(m, 2) - _n(m, 3), _n(m, 2) + _n(m, 3)) if m else None


def _ctest(o):
    m = re.search(r"\d+% tests passed, (\d+) tests? failed out of (\d+)", o)
    return _counts(int(m.group(2)) - int(m.group(1)), int(m.group(1))) if m else None


def _xctest(o):
    m = re.search(r"Executed (\d+) tests?, with (\d+) failures?", o)
    return _counts(int(m.group(1)) - int(m.group(2)), int(m.group(2))) if m else None


SUMMARY_PARSERS = (_pytest, _unittest, _node, _plain, _jest, _mocha, _maven, _dotnet, _cargo, _go, _examples, _phpunit,
                   _ctest, _xctest)  # test runners' own summary lines, tried in turn


def parse_summary(output: str) -> dict | None:
    """Fallback for runners that printed a summary but wrote no JUnit XML."""
    for parser in SUMMARY_PARSERS:
        found = parser(output)
        if found:
            return found
    return None


def _pct(x: float) -> float:
    return round(100 * x, 1)


def _xml(text: str):
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def parse_coverage(path: Path) -> dict | None:
    """coverage.py JSON, an istanbul json-summary, lcov, Cobertura or JaCoCo XML, or a Go cover profile.
    Returns percent and the least-covered files."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and "totals" in data:  # coverage.py
        files = sorted(((f, v["summary"]["percent_covered"]) for f, v in (data.get("files") or {}).items()),
                       key=lambda x: x[1])
        return {"percent": round(data["totals"]["percent_covered"], 1), "files": files}
    if isinstance(data, dict) and "total" in data:  # istanbul json-summary
        files = sorted(((f, v["lines"]["pct"]) for f, v in data.items() if f != "total"), key=lambda x: x[1])
        return {"percent": round(data["total"]["lines"]["pct"], 1), "files": files}
    if text.lstrip().startswith("<"):
        root = _xml(text)
        if root is not None and root.tag == "coverage" and root.get("line-rate") is not None:  # Cobertura
            files = {}
            for c in root.iter("class"):
                files[c.get("filename") or c.get("name")] = _pct(float(c.get("line-rate") or 0))
            return {"percent": _pct(float(root.get("line-rate"))), "files": sorted(files.items(), key=lambda x: x[1])}
        if root is not None and root.tag == "report":  # JaCoCo
            def pct(node):
                c = next((x for x in node.findall("counter") if x.get("type") == "LINE"), None)
                if c is None:
                    return None
                miss, cov = int(c.get("missed")), int(c.get("covered"))
                return _pct(cov / (miss + cov)) if miss + cov else 100.0
            files = [(f"{p.get('name')}/{s.get('name')}", pct(s)) for p in root.findall("package")
                     for s in p.findall("sourcefile") if pct(s) is not None]
            total = pct(root)
            if total is not None:
                return {"percent": total, "files": sorted(files, key=lambda x: x[1])}
        return None
    if text.startswith("mode:"):  # Go cover profile: file:a.b,c.d statements count
        per, total, hit = {}, 0, 0
        for line in text.splitlines()[1:]:
            m = re.match(r"^(.+?):\d+\.\d+,\d+\.\d+ (\d+) (\d+)$", line)
            if m:
                n = int(m.group(2))
                f = per.setdefault(m.group(1), [0, 0])
                f[0] += n
                f[1] += n if int(m.group(3)) else 0
                total += n
                hit += n if int(m.group(3)) else 0
        if total:
            return {"percent": _pct(hit / total), "files": sorted(((f, _pct(h / n) if n else 100.0)
                                                                    for f, (n, h) in per.items()), key=lambda x: x[1])}
        return None
    found = hit = 0
    files, current = [], None
    for line in text.splitlines():  # lcov
        if line.startswith("SF:"):
            current = [line[3:], 0, 0]
        elif line.startswith(("LF:", "LH:")) and current:
            current[1 if line.startswith("LF:") else 2] = int(line[3:])
        elif line == "end_of_record" and current:
            found, hit = found + current[1], hit + current[2]
            files.append((current[0], round(100 * current[2] / current[1], 1) if current[1] else 100.0))
            current = None
    if not files:
        return None
    return {"percent": round(100 * hit / found, 1) if found else 100.0, "files": sorted(files, key=lambda x: x[1])}


COVERAGE_NAMES = {"lcov.info", "coverage.xml", "cobertura.xml", "cobertura-coverage.xml", "jacoco.xml", "coverage-summary.json",
                  "coverage.out", "cover.out", "coverage.lcov", "lcov.dat", "coverage.json", "clover.xml"}


def discover_coverage(workspace: Path, since: float) -> dict | None:
    """A coverage report the test run wrote on its own, at any conventional name, newer than `since`."""
    for p in walk_files(workspace):
        if p.name in COVERAGE_NAMES or (p.suffix == ".lcov"):
            try:
                if p.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            cov = parse_coverage(p)
            if cov:
                return cov
    return None


def coverage_from_output(output: str) -> dict | None:
    """The total some runners print instead of writing a file: node's and istanbul's table, pytest-cov's TOTAL line, go's
    'coverage: 85.0% of statements', or a plain 'Total coverage: 87%'."""
    m = re.search(r"^(?:ℹ|#)?\s*all files\s*\|\s*([\d.]+)", output, re.M | re.I)
    if m:
        return {"percent": round(float(m.group(1)), 1), "files": []}
    m = re.search(r"^TOTAL\s+.*?(\d+(?:\.\d+)?)%\s*$", output, re.M)
    if m:
        return {"percent": round(float(m.group(1)), 1), "files": []}
    rows = [float(x) for x in re.findall(r"coverage:\s+([\d.]+)% of statements", output)]
    if rows:
        return {"percent": round(sum(rows) / len(rows), 1), "files": []}
    m = re.search(r"^\s*(?:total|overall)?\s*(?:line\s+)?coverage\s*[:=]\s*([\d.]+)\s*%", output, re.M | re.I)
    if m:
        return {"percent": round(float(m.group(1)), 1), "files": []}
    return None


def security_tools(workspace: Path, out: Path, log: Path, timeout: int, env: dict) -> tuple:
    """Runs whichever of bandit, semgrep and pip-audit are installed. Returns (tools run, findings)."""
    ran, findings = [], []
    has_py = any(p.suffix == ".py" for p in project_files(workspace))
    if has_py and shutil.which("bandit"):
        code, _ = run_cmd(f"bandit -r . -q -f json -o {shlex.quote(str(out / 'bandit.json'))} -x ./.git",
                          workspace, log, timeout, env)
        data = _json(out / "bandit.json")
        if data is not None:
            ran.append("bandit")
            for r in data.get("results") or []:
                findings.append({"severity": str(r.get("issue_severity", "low")).lower(), "source": "bandit",
                                 "text": f"{r.get('filename')}:{r.get('line_number')} {r.get('issue_text')}"})
    if shutil.which("semgrep"):
        code, _ = run_cmd(f"semgrep scan --config auto --quiet --json -o {shlex.quote(str(out / 'semgrep.json'))}",
                          workspace, log, timeout, env)
        data = _json(out / "semgrep.json")
        if data is not None:
            ran.append("semgrep")
            sev = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
            for r in data.get("results") or []:
                extra = r.get("extra") or {}
                findings.append({"severity": sev.get(extra.get("severity"), "medium"), "source": "semgrep",
                                 "text": f"{r.get('path')}:{(r.get('start') or {}).get('line')} "
                                         f"{(extra.get('message') or r.get('check_id', ''))[:200]}"})
    reqs = workspace / "requirements.txt"
    if reqs.exists() and shutil.which("pip-audit"):
        run_cmd(f"pip-audit -r requirements.txt -f json -o {shlex.quote(str(out / 'pip-audit.json'))}",
                workspace, log, timeout, env)
        data = _json(out / "pip-audit.json")
        if data is not None:
            ran.append("pip-audit")
            deps = data.get("dependencies", data) if isinstance(data, dict) else data
            for d in deps or []:
                for v in d.get("vulns") or []:  # pip-audit reports no severity: treat a known CVE as high
                    findings.append({"severity": "high", "source": "pip-audit",
                                     "text": f"{d.get('name')} {d.get('version')}: {v.get('id')} "
                                             f"(fixed in {', '.join(v.get('fix_versions') or []) or 'no release'})"})
    return ran, findings


def _json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


class Measure:
    """Measures metrics for one gate run, each at most once."""

    def __init__(self, ctx: dict):
        self.ctx, self.cache = ctx, {}
        self.conf = ctx.get("conf") or {}
        self.workspace, self.out = Path(ctx["workspace"]), Path(ctx["out_dir"])
        self.log = self.out / "gate.log"
        self.timeout = int(self.conf.get("timeout_min") or 10) * 60
        self.env = dict(ctx.get("env") or os.environ, COVERAGE_FILE=str(self.out / ".coverage"))
        self.paths = {"junit": str(self.out / "junit.xml"), "coverage": str(self.out / "coverage.json")}

    def get(self, metric: str) -> dict:
        if metric not in self.cache:
            self.cache[metric] = getattr(self, metric)()
        return self.cache[metric]

    def source(self, role: str, what: str) -> tuple:
        """(text, problem) for the latest report of an agent role; problem is a result dict."""
        src = (self.ctx.get("sources") or {}).get(role)
        if not src:
            return None, {"status": "unavailable", "detail": f"no {what} in this run yet"}
        if src.get("stale"):
            return None, {"status": "stale", "detail": f"{src['stage']} has not run since the latest build"}
        try:
            return Path(src["path"]).read_text(errors="replace"), None
        except OSError:
            return None, {"status": "unavailable", "detail": f"{src['path']} is missing"}

    def fill(self, cmd: str) -> str:
        """The command with {junit} and {coverage} replaced (other braces are left alone: shell and awk use them)."""
        for key, value in self.paths.items():
            cmd = cmd.replace("{" + key + "}", shlex.quote(value))
        return cmd

    def tests(self) -> dict:
        if "tests" in self.cache:
            return self.cache["tests"]
        found = detect(self.workspace)
        cmd = self.conf.get("test_command") or found["test"]
        self.cache["detected"] = found
        self.cache["auto_coverage"] = "" if self.conf.get("test_command") else found["coverage"]
        tool = None if self.conf.get("test_command") else found.get("tool")
        if not cmd:
            res = {"status": "unavailable",
                   "detail": "no test command is set and none could be detected: the project needs a standard test entry "
                             "point (a manifest test script, a Makefile `test` target or scripts/test)"}
        elif tool and not (shutil.which(tool) or (tool.startswith("./") and (self.workspace / tool).exists())):
            res = {"status": "unavailable", "detail": f"`{tool}` is not installed, so the {found['stack']} tests cannot run"}
        else:
            started = time.time() - 1
            code, output = run_cmd(self.fill(cmd), self.workspace, self.log, self.timeout, self.env)
            self.cache["tests_output"], self.cache["tests_started"] = output, started
            how = "JUnit XML"
            parsed = parse_junit(Path(self.paths["junit"]))
            if parsed is None:
                parsed = discover_junit(self.workspace, started)
            if parsed is None:
                parsed, how = parse_summary(output), "the runner's summary"
            missing = re.search(r"command not found|is not recognized as an internal or external command|"
                                r"No module named (pytest|coverage)\b", output)
            if code == 127 or (code != 0 and missing and not parsed):
                res = {"status": "unavailable", "detail": f"test tool not installed: {output.strip()[-160:]}"}
            elif parsed is None and code != 0:
                tail = "\n".join(output.strip().splitlines()[-12:])
                res = {"status": "measured", "value": 0.0, "total": 0, "failed": 0,
                       "detail": f"the test command failed (exit {code}) before reporting results",
                       "findings": [{"severity": "high", "source": "tests",
                                     "text": f"Test command `{cmd}` failed (exit {code}):\n{tail}"}]}
            elif parsed is None:  # the one thing every runner reports: its exit code
                res = {"status": "measured", "value": 100.0, "total": 0, "failed": 0, "skipped": 0, "counts": False,
                       "detail": "the test command exited 0 (this runner reported no test counts)", "findings": []}
            else:
                ran = parsed["total"] - parsed["skipped"]
                rate = round(100.0 * (ran - parsed["failed"]) / ran, 1) if ran else 0.0
                findings = [{"severity": "high", "source": "tests", "text": f"{f['name']}: {f['message']}"}
                            for f in parsed["failures"]]
                if parsed["failed"] and not findings:
                    findings.append({"severity": "high", "source": "tests",
                                     "text": f"{parsed['failed']} test(s) failed; see {self.log.name}"})
                if code != 0 and not parsed["failed"]:
                    findings.append({"severity": "high", "source": "tests",
                                     "text": f"The test command exited {code} although no test failed; see {self.log.name}"})
                    rate = min(rate, 0.0)
                if not ran:
                    findings.append({"severity": "high", "source": "tests", "text": "No tests ran."})
                res = {"status": "measured", "value": rate, "total": parsed["total"], "failed": parsed["failed"],
                       "skipped": parsed["skipped"], "detail": f"{ran - parsed['failed']} of {ran} tests passed "
                       f"(read from {how})", "findings": findings}
            res["command"] = cmd
        self.cache["tests"] = res
        return res

    def test_pass_rate(self) -> dict:
        return self.tests()

    def coverage(self) -> dict:
        tests = self.tests()
        cmd = self.conf.get("coverage_command") or self.cache.get("auto_coverage")
        since = self.cache.get("tests_started", time.time() - 3600)
        output = self.cache.get("tests_output", "")
        cov = None
        if cmd:
            _, extra = run_cmd(self.fill(cmd), self.workspace, self.log, self.timeout, self.env)
            output += "\n" + extra
        cov = parse_coverage(Path(self.paths["coverage"])) or discover_coverage(self.workspace, since) \
            or coverage_from_output(output)
        standalone = (self.cache.get("detected") or {}).get("standalone_coverage")
        if cov is None and standalone and not cmd:  # a project script that runs the tests with coverage on
            _, extra = run_cmd(standalone, self.workspace, self.log, self.timeout, self.env)
            cov = discover_coverage(self.workspace, since) or coverage_from_output(extra)
        if cov is None:
            if tests["status"] == "unavailable":
                why = tests["detail"]
            else:
                why = ("the tests ran but no coverage report was written or printed: set a coverage command in the gate "
                       "settings, or make the project's test script report coverage (lcov, Cobertura, JaCoCo, a Go "
                       "profile, coverage.py JSON or istanbul)")
            return {"status": "unavailable", "detail": why}
        low = [f"{name}: {round(pct, 1)}%" for name, pct in cov["files"][:8] if pct < 100]
        return {"status": "measured", "value": cov["percent"], "detail": f"{cov['percent']}% of lines covered",
                "findings": [{"severity": "medium", "source": "coverage", "text": f"Least covered: {x}"} for x in low]}

    def security_findings(self) -> dict:
        mode = self.conf.get("security_source") or "auto"
        ran, found = ([], [])
        if mode in ("auto", "tools", "both"):
            ran, found = security_tools(self.workspace, self.out, self.log, self.timeout, self.env)
        sources = list(ran)
        if mode in ("report", "both") or (mode == "auto" and not ran):
            text, problem = self.source("security", "security audit")
            if text is None and not ran:
                return problem
            if text is not None:
                found += parse_security_report(text)
                sources.append("security report")
        if mode == "tools" and not ran:
            return {"status": "unavailable", "detail": "none of bandit, semgrep or pip-audit is installed"}
        counts = {lvl: sum(f["severity"] == lvl for f in found) for lvl in LEVELS}
        return {"status": "measured", "counts": counts, "findings": found,
                "detail": ", ".join(f"{n} {lvl}" for lvl, n in counts.items() if n) or "no findings",
                "sources": sources}

    def acceptance_pass(self) -> dict:
        text, problem = self.source("tester", "test report")
        if text is None:
            return problem
        ac = parse_acceptance(text)
        if not ac["total"]:
            return {"status": "unavailable", "detail": "the test report has no acceptance table"}
        return {"status": "measured", "value": round(100.0 * ac["pass"] / ac["total"], 1),
                "detail": f"{ac['pass']} of {ac['total']} criteria pass",
                "findings": [{"severity": "high", "source": "acceptance", "text": f"{i['id']} fails ({i['test']})"}
                             for i in ac["items"] if i["result"] != "PASS"]}

    def review_must_fix(self) -> dict:
        text, problem = self.source("reviewer", "code review")
        if text is None:
            return problem
        review = parse_review(text)
        return {"status": "measured", "value": review["count"], "detail": f"{review['count']} must-fix",
                "findings": [{"severity": "high", "source": "review", "text": t} for t in review["items"]]}

    def review_should_fix(self) -> dict:
        text, problem = self.source("reviewer", "code review")
        if text is None:
            return problem
        review = parse_review(text)
        return {"status": "measured", "value": review["should_count"], "detail": f"{review['should_count']} should-fix",
                "findings": [{"severity": "medium", "source": "review", "text": t} for t in review["should"]]}

    def run_tokens(self) -> dict:
        n = int(self.ctx.get("run_tokens") or 0)
        return {"status": "measured", "value": n, "detail": f"{n:,} tokens so far", "findings": []}


def at_least(level: str) -> list:
    return LEVELS[:LEVELS.index(level) + 1] if level in LEVELS else LEVELS[:2]


def evaluate(gate: dict, ctx: dict) -> dict:
    """Measures every condition of a gate step. Returns the verdict, per-condition results and findings.

    A condition that can't be measured follows `when_unavailable` (warn, block or ignore). The test pass rate is the
    exception: a gate that cannot tell whether the tests pass proves nothing, so it fails unless `require_tests` is
    switched off (or `when_unavailable` is `ignore`)."""
    Path(ctx["out_dir"]).mkdir(parents=True, exist_ok=True)
    m = Measure(ctx)
    conf = ctx.get("conf") or {}
    when_missing = conf.get("when_unavailable") or "warn"
    require_tests = conf.get("require_tests", True) is not False
    results, findings = [], []
    for cond in gate.get("conditions") or []:
        meta = METRICS.get(cond["metric"], {})
        got = m.get(cond["metric"])
        value = got.get("value")
        cond_findings = got.get("findings") or []
        if cond["metric"] == "security_findings" and got["status"] == "measured":
            levels = at_least(cond.get("level") or "high")
            cond_findings = [f for f in cond_findings if f["severity"] in levels]
            value = len(cond_findings)
        status = got["status"]
        if status == "measured":
            status = "pass" if OPS[cond["op"]](value, cond["value"]) else "fail"
        elif status == "unavailable" and (when_missing == "block" or (
                cond["metric"] == "test_pass_rate" and require_tests and when_missing != "ignore")):
            status = "fail"
        outcome = "ok" if status in ("pass", "unavailable") else cond["severity"]
        if status == "unavailable" and when_missing == "ignore":
            outcome = "ignored"
        results.append({"metric": cond["metric"], "label": meta.get("label", cond["metric"]), "op": cond["op"],
                        "threshold": cond["value"], "level": cond.get("level"), "severity": cond["severity"],
                        "unit": meta.get("unit", ""), "value": value, "status": status, "outcome": outcome,
                        "detail": got.get("detail", ""), "sources": got.get("sources"),
                        "unmeasured": got["status"] == "unavailable"})
        if status in ("fail", "stale"):
            findings += [dict(f, metric=cond["metric"], gate_severity=cond["severity"]) for f in cond_findings] or \
                [{"metric": cond["metric"], "gate_severity": cond["severity"], "severity": "high",
                  "source": cond["metric"], "text": got.get("detail", "")}]
    blocking = sum(r["outcome"] == "block" for r in results)
    if blocking and not any(c["metric"] == "review_should_fix" for c in gate.get("conditions") or []):
        # The rework call fixes what the review only suggested, too: a should-fix left alone would come back next run.
        extra = m.get("review_should_fix")
        findings += [dict(f, metric="review_should_fix", gate_severity="carry") for f in extra.get("findings") or []]
    return {"verdict": "FAIL" if blocking else "PASS", "results": results, "findings": findings,
            "blocking": blocking, "warnings": sum(r["outcome"] == "warn" for r in results) +
            sum(r["status"] == "unavailable" and r["outcome"] == "ok" for r in results),
            "unmeasured": [r["label"] for r in results if r["unmeasured"] and r["outcome"] != "ignored"],
            "tests": {k: v for k, v in m.cache.get("tests", {}).items() if k != "findings"} or None}


def preflight(ctx: dict) -> dict:
    """Can the project's tests run at all? Cheap and language-independent: run the test command once, right after a
    build, before the Test, Security and Review agents spend their time on code nobody can test. Failing tests are
    not a preflight problem (the gate and the Tester deal with them); a missing or broken test command, a missing
    tool or a suite with no tests in it are."""
    Path(ctx["out_dir"]).mkdir(parents=True, exist_ok=True)
    res = Measure(ctx).tests()
    broken = res["status"] == "unavailable" or (
        res["status"] == "measured" and res.get("counts", True) and res.get("total") == 0 and
        any(f["text"] == "No tests ran." or "failed (exit" in f["text"] for f in res.get("findings") or []))
    return {"ok": not broken, "detail": res["detail"], "command": res.get("command"),
            "total": res.get("total"), "failed": res.get("failed"),
            "findings": [f["text"] for f in res.get("findings") or []] or [res["detail"]]}


def describe(cond: dict) -> str:
    """A condition from the plan, e.g. 'Coverage >= 80% (block)'."""
    meta = METRICS.get(cond["metric"], {})
    level = f" ({cond['level']} or worse)" if cond.get("level") else ""
    unit = "%" if meta.get("unit") == "%" else ""
    return f"{meta.get('label', cond['metric'])}{level} {cond['op']} {cond['value']:,}{unit} ({cond['severity']})"


def fmt_value(r: dict) -> str:
    if r["value"] is None:
        return "n/a"
    v = r["value"]
    return f"{v:,}{' ' + r['unit'] if r['unit'] and r['unit'] != '%' else r['unit']}"


def condition_text(r: dict) -> str:
    level = f" ({r['level']}+)" if r.get("level") else ""
    unit = "%" if r["unit"] == "%" else ""
    return f"{r['label']}{level} {r['op']} {r['threshold']:,}{unit}"


def render_report(gate: dict, result: dict, visit: int, back_to: str | None) -> str:
    """docs/gate-report.md: every finding of a gate run, merged, for the Developer."""
    lines = [f"# {gate['title']}: run {visit}", "",
             f"Measured by Katana. Verdict **{result['verdict']}**: {result['blocking']} blocking, "
             f"{result['warnings']} warning(s).", "",
             "| Condition | Measured | Result | Severity | Detail |", "|---|---|---|---|---|"]
    for r in result["results"]:
        lines.append(f"| {condition_text(r)} | {fmt_value(r)} | {r['status'].upper()} | {r['severity']} | "
                     f"{r['detail'].replace('|', '/')} |")
    def section(items: list, n: int = 0) -> tuple:
        out, by = [], {}
        for f in items:
            by.setdefault(f["metric"], []).append(f)
        for metric, group in by.items():
            out += [f"### {METRICS.get(metric, {}).get('label', metric)}", ""]
            for f in group:
                n += 1
                out.append(f"{n}. [{f['severity'].upper()}] ({f['source']}) " + f["text"].replace("\n", "\n   "))
            out.append("")
        return out, n

    must = [f for f in result["findings"] if f.get("gate_severity") == "block"]
    carry = [f for f in result["findings"] if f.get("gate_severity") == "carry"]
    warn = [f for f in result["findings"] if f.get("gate_severity") not in ("block", "carry")]
    if result["verdict"] == "FAIL":
        body, n = section(must)
        lines += ["", "## Findings to fix", "",
                  "Fix every item below, then commit. The gate measures again after the next build."
                  + (f" Failing this gate sends the work back to {back_to}." if back_to else ""), ""] + body
        if carry:
            more, n = section(carry, n)
            lines += ["## Also fix: the review's should-fix items", "",
                      "They do not block the gate, but they are still open and will be raised again.", ""] + more[2:]
    else:
        lines += ["", "Every blocking condition is met."]
        n = 0
    if result.get("unmeasured"):
        lines += ["", "## Not measured", "",
                  "These conditions could not be measured, so this verdict says nothing about them: "
                  + ", ".join(result["unmeasured"]) + ". Set up a test or coverage command so the next gate can check them.", ""]
    if warn:
        lines += ["", "## Warnings", "", "Reported only; these do not block.", ""] + section(warn, n)[0]
    lines += ["", f"VERDICT: {result['verdict']}"]
    return "\n".join(lines) + "\n"
