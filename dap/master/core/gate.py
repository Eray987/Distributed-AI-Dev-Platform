"""The deterministic gate that runs before a task is committed.

No model is asked. In a copy of the project (never the folder itself) the new
files are written and checked:

- every new Python file compiles (a syntax error always blocks the commit);
- every new Python module imports (a missing function, a bad import or a route
  that breaks at import time blocks the commit);
- when the testing task wrote tests/test_app.py, pytest runs and its counts are
  reported. A failing test does not block the commit: it states a requirement
  the application may still break, and the revision step repairs the application.

    check(project_id, files) -> {"ok": bool, "checks": [{"name", "ok", "detail"}],
                                 "tests": {"ran", "ok", "passed", "failed", "summary"} | None}
"""

import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dap.master.core import integrator
from dap.shared.schemas import GeneratedFile

logger = logging.getLogger(__name__)

IMPORT_TIMEOUT_SEC = 60
TESTS_TIMEOUT_SEC = 120


def _module(path: str) -> str:
    return path[:-3].replace("/", ".")


def _last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1][:300] if lines else ""


def check(project_id: str, files: list[GeneratedFile]) -> dict:
    """Compile and import the new files, run the tests; see the module docstring."""
    checks: list[dict] = []
    for file in files:
        if not file.path.endswith(".py"):
            continue
        try:
            compile(file.content, file.path, "exec")
        except SyntaxError as exc:
            checks.append({"name": f"compile {file.path}", "ok": False,
                           "detail": f"line {exc.lineno}: {exc.msg}"})
        else:
            checks.append({"name": f"compile {file.path}", "ok": True, "detail": ""})

    tests = None
    with tempfile.TemporaryDirectory(prefix="dap-gate-") as copy:
        root = Path(copy)
        shutil.copytree(integrator.project_dir(project_id), root, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "app.db", "__pycache__",
                                                      ".pytest_cache"))
        for file in files:
            target = root / file.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(file.content, encoding="utf-8", newline="\n")
        for file in files:
            if not file.path.endswith(".py") or file.path.startswith("tests/"):
                continue  # a test file is compiled and run, not imported as a module
            module = _module(file.path)
            try:
                done = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=root,
                                      capture_output=True, text=True, timeout=IMPORT_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                checks.append({"name": f"import {module}", "ok": False,
                               "detail": f"did not finish within {IMPORT_TIMEOUT_SEC} s"})
                continue
            checks.append({"name": f"import {module}", "ok": done.returncode == 0,
                           "detail": _last_line(done.stderr) if done.returncode else ""})
        if any(file.path == "tests/test_app.py" for file in files):
            try:
                done = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                    cwd=root, capture_output=True, text=True, timeout=TESTS_TIMEOUT_SEC)
                summary = _last_line(done.stdout)
                count = lambda word: int(m.group(1)) if (
                    m := re.search(rf"(\d+) {word}", done.stdout)) else 0
                tests = {"ran": True, "ok": done.returncode == 0,
                         "passed": count("passed"), "failed": count("failed") + count("errors?"),
                         "summary": summary}
            except subprocess.TimeoutExpired:
                tests = {"ran": False, "ok": False, "passed": 0, "failed": 0,
                         "summary": f"the tests did not finish within {TESTS_TIMEOUT_SEC} s"}
    ok = all(item["ok"] for item in checks)
    if not ok:
        logger.warning("Gate of project %s failed: %s", project_id,
                       "; ".join(f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]))
    return {"ok": ok, "checks": checks, "tests": tests}
