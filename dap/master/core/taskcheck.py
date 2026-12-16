"""Checks one finished task's output against the project's sketch (contract sections 12.2 and 12.3).

Owner: Baran - Sprint 4 (per-task check).

    check_task(task_type, files, records) -> list[str]

Called by the orchestrator when a worker returns its files, before they are
committed. An empty list means the output is fine. Otherwise each string is one
problem, written so the worker can fix it: the orchestrator sends the task back
to its worker with these problems in the message.

What is checked, per task type:
- every target file (contract 12.2) is there, is not empty and is valid Python
  when it is Python; a revision task only has its Python files compiled;
- database: one CREATE TABLE per record and the five functions per record
  (list_, get_, add_, update_, delete_) in backend/database.py;
- backend: the routes of section 12.3 for every record and GET /api/stats in
  backend/main.py;
- frontend: the element ids of section 12.3 for every record in frontend/index.html,
  no shadowing of a function lib.js already provides, a nav link for every section,
  and no JavaScript syntax error in its inline scripts (checked with node when installed);
- testing: at least one test, and a call to the API route of every record.

The application is not started here (acceptance.py does that after the last task),
and the worker's own checks (dap/worker/executor.py verify) are not repeated.
The fixed parts (init_db, GET /api/stats, a test function) are checked even
without records.
"""

import ast
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from dap.master.core import integrator
from dap.shared.enums import TaskType
from dap.shared.schemas import GeneratedFile


def _singular(name: str) -> str:
    """The singular of a plural table name, as the sketch makes it (customers -> customer)."""
    if name.endswith("ies"):
        return name[:-3] + "y"
    if name.endswith(("sses", "xes", "ches", "shes")):
        return name[:-2]
    if name.endswith("s") and not name.endswith("ss"):
        return name[:-1]
    return name


def _defines(source: str, name: str) -> bool:
    return re.search(rf"^def {re.escape(name)}\(", source, re.MULTILINE) is not None


def _has_route(source: str, method: str, path: str) -> bool:
    """A decorator @app.<method>("<path>"); a {placeholder} in it may have any name."""
    parts = re.split(r"\{[^}]*\}", path)
    pattern = r"\{[^}]*\}".join(re.escape(part) for part in parts)
    return re.search(rf"@app\.{method}\(\s*[\"']{pattern}[\"']", source) is not None


def _has_element(page: str, element_id: str) -> bool:
    return re.search(rf"\bid\s*=\s*[\"']{re.escape(element_id)}[\"']", page) is not None


def _compiles(path: str, text: str) -> list[str]:
    try:
        ast.parse(text, filename=path)
    except SyntaxError as exc:
        return [f"{path} is not valid Python (line {exc.lineno}: {exc.msg})"]
    return []


def _database(source: str, records: list[str]) -> list[str]:
    problems = []
    for table in records:
        if not re.search(rf"CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?{re.escape(table)}\b",
                         source, re.IGNORECASE):
            problems.append(f"backend/database.py does not create the table {table} "
                            f"(CREATE TABLE IF NOT EXISTS {table} ...)")
        thing = _singular(table)
        for action in ("list", "get", "add", "update", "delete"):
            # the guide says list_<thing>, but list_<table> (members: list_members)
            # is the same function in the plural - both are accepted; demanding one
            # exact shape once sent a correct file back three times in a live run
            if _defines(source, f"{action}_{thing}") or _defines(source, f"{action}_{table}"):
                continue
            problems.append(f"backend/database.py does not define {action}_{thing}() (or "
                            f"{action}_{table}()); the record {table} needs list_, get_, "
                            "add_, update_ and delete_ functions")
    if not _defines(source, "init_db"):
        problems.append("backend/database.py does not define init_db()")
    return problems


def _backend(source: str, records: list[str]) -> list[str]:
    problems = []
    if not _has_route(source, "get", "/api/stats"):
        problems.append("backend/main.py has no GET /api/stats route")
    for table in records:
        base = f"/api/{table}"
        for method, path in (("get", base), ("post", base), ("get", base + "/{id}"),
                             ("put", base + "/{id}"), ("delete", base + "/{id}")):
            if not _has_route(source, method, path):
                problems.append(f"backend/main.py has no {method.upper()} {path} route "
                                f"for the record {table}")
    return problems


def _inline_scripts(page: str) -> str:
    """The page's own script bodies; a <script src=...> is a loaded file, not inline."""
    return "\n".join(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S | re.I))


def _lib_helpers() -> set[str]:
    """The functions frontend/lib.js already gives to the page (it is copied next to it)."""
    try:
        source = (integrator.TEMPLATE_DIR / "frontend" / "lib.js").read_text("utf-8")
    except OSError:
        return set()
    return set(re.findall(r"^function\s+(\w+)\s*\(", source, re.MULTILINE))


def _nav_problems(page: str) -> list[str]:
    """lib.js shows one section at a time: a section without a nav link stays hidden."""
    problems = []
    nav = re.search(r'<nav[^>]*\bid\s*=\s*["\']nav["\'][^>]*>(.*?)</nav>', page, re.S | re.I)
    links = nav.group(1) if nav else ""
    for section in re.findall(r'<section[^>]*\bid\s*=\s*["\'](section-[\w-]+)["\']', page, re.I):
        if f"#{section}" not in links:
            problems.append(f'frontend/index.html: <nav id="nav"> has no link to #{section}; '
                            "lib.js hides every section without one")
    if re.search(r'class\s*=\s*["\'][^"\']*\bstats\b', page) and "#dashboard" not in links:
        problems.append('frontend/index.html: <nav id="nav"> has no link to #dashboard; '
                        "lib.js hides the stats without one")
    return problems


def _script_syntax_problems(page: str) -> list[str]:
    """A JavaScript syntax error stops the whole page: parse each inline script when node is here."""
    node = shutil.which("node")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S | re.I)
    if node is None or not scripts:
        return []
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        for number, script in enumerate(scripts, 1):
            if not script.strip():
                continue
            path = Path(tmp) / f"page-{number}.js"
            path.write_text(script, "utf-8")
            done = subprocess.run([node, "--check", str(path)],
                                  capture_output=True, text=True, timeout=30)
            if done.returncode:
                error = next((line.strip() for line in done.stderr.splitlines()
                              if "Error" in line), "syntax error")
                problems.append(f"frontend/index.html: inline script {number} has a "
                                f"JavaScript syntax error: {error}")
    return problems


def _frontend(page: str, records: list[str]) -> list[str]:
    problems = []
    for table in records:
        for prefix in ("stat", "section", "search", "form", "list"):
            element = f"{prefix}-{table}"
            if not _has_element(page, element):
                problems.append(f'frontend/index.html has no element with id="{element}"')
    inline = _inline_scripts(page)
    for helper in sorted(_lib_helpers()):
        if re.search(rf"\bfunction\s+{re.escape(helper)}\s*\(", inline):
            problems.append(f"frontend/index.html defines {helper} again: lib.js already "
                            "provides it - call it, do not shadow it")
    problems += _nav_problems(page)
    problems += _script_syntax_problems(page)
    return problems


def _testing(source: str, records: list[str]) -> list[str]:
    problems = []
    if not re.search(r"^def test_", source, re.MULTILINE):
        problems.append("tests/test_app.py has no test function (def test_...)")
    for table in records:
        if f"/api/{table}" not in source:
            problems.append(f"tests/test_app.py never calls /api/{table}; the tests must cover "
                            "every record")
    return problems


_RULES = {
    TaskType.DATABASE: _database,
    TaskType.BACKEND: _backend,
    TaskType.FRONTEND: _frontend,
    TaskType.TESTING: _testing,
}


def check_task(task_type: TaskType, files: list[GeneratedFile], records: list[str]) -> list[str]:
    """The problems of one task's output; an empty list when it conforms."""
    by_path = {file.path: file.content for file in files}
    if task_type == TaskType.REVISION:  # its files are not fixed by the sketch
        return [problem for path, text in by_path.items() if path.endswith(".py")
                for problem in _compiles(path, text)]
    if task_type not in _RULES:
        return []
    target = integrator.TEMPLATE_FILES[task_type][0]
    if target not in by_path:
        return [f"the answer has no {target}; the task fills exactly that file"]
    text = by_path[target]
    if not text.strip():
        return [f"{target} is empty"]
    if target.endswith(".py"):
        problems = _compiles(target, text)
        if problems:
            return problems
    return _RULES[task_type](text, records)
