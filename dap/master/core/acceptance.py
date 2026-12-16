"""Acceptance check of a generated application, run by the master after the last task.

Owner: Baran - Sprint 3 (contract section 12).

    expected_records(tasks) -> list[str]    the "Records: ..." line of the decomposer
    check(project_id, records) -> dict      also written to workspace/<project_id>/acceptance.json

No model is asked. A copy of workspace/<project_id>/ (never the folder itself, so no
app.db or __pycache__ lands in it) is loaded in a separate Python process with a
database of its own, and the routes the template fixes are tried with TestClient:

    GET /                       the page
    GET /api/stats
    for every record type (the /api/<things> routes in /openapi.json, plus the
    expected records that have no route, which fail):
        list, search, create (body made from the openapi schema), get, update,
        delete, get again (404)

A 400 answer is a business rule saying no ("rule"), not a broken application; the
steps after it are skipped. The result:

    {"started": bool, "error": str | None, "summary": "12 of 14 checks passed",
     "passed": int, "failed": int, "rules": int,
     "checks": [{"record": str | None, "step": str, "result": "pass" | "fail" | "rule"
                 | "skipped", "detail": "POST /api/books -> 201"}]}

"started": false means the application does not even load; the orchestrator then
marks the project failed.
"""

import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dap.master.core import integrator
from dap.shared.schemas import Task

logger = logging.getLogger(__name__)

ACCEPTANCE_FILE = "acceptance.json"
TIMEOUT_SEC = 90
MARKER = "DAP-ACCEPTANCE:"  # the result line among anything the application prints

_RECORDS = re.compile(r"Records: (.+?)\. This task covers all of them\.")

# Runs in the copied application folder; argv[1] is the JSON list of expected records.
_SCRIPT = r'''
import datetime, json, random, re, shutil, subprocess, sys, tempfile
from urllib.parse import quote
from pathlib import Path
sys.path.insert(0, ".")
MARKER = "DAP-ACCEPTANCE:"
result = {"started": False, "error": None, "checks": []}


def finish():
    checks = result["checks"]
    count = lambda kind: sum(1 for c in checks if c["result"] == kind)
    result.update(passed=count("pass"), failed=count("fail"), rules=count("rule"))
    tried = result["passed"] + result["failed"]
    result["summary"] = (f"{result['passed']} of {tried} checks passed" if result["started"]
                         else "the application does not start")
    print(MARKER + json.dumps(result))
    sys.exit(0)


try:
    from backend import db
    db.DB_PATH = Path(tempfile.mkdtemp()) / "acceptance.db"
    from fastapi.testclient import TestClient
    from backend.main import app
    client = TestClient(app, raise_server_exceptions=False)
    result["started"] = True
    # The login pack: keep the session, so the admin-only routes can be tried too.
    try:
        client.post("/api/auth/login",
                    json={"email": "admin@example.com", "password": "admin123"})
    except Exception:
        pass
except BaseException as exc:
    result["error"] = f"{type(exc).__name__}: {exc}"[:500]
    finish()


def add(record, step, result_, detail):
    result["checks"].append({"record": record, "step": step, "result": result_,
                             "detail": detail})
    return result_


def call(record, step, method, path, expected, body=None):
    """One request; the result of the check and the answer (None when it broke)."""
    try:
        response = client.request(method, path, json=body)
    except Exception as exc:
        return add(record, step, "fail", f"{method} {path} -> {type(exc).__name__}: {exc}"), None
    detail = f"{method} {path} -> {response.status_code}"
    if response.status_code in expected:
        return add(record, step, "pass", detail), response
    if response.status_code in (400, 409):
        return add(record, step, "rule", f"{detail} {response.text[:160]}"), response
    return add(record, step, "fail", f"{detail} {response.text[:160]}"), response


def as_json(response):
    """The answer's JSON body, or None when it is not JSON (the check must go on)."""
    try:
        return response.json()
    except Exception:
        return None


def rows_of(body):
    """The records of a list answer, unwrapping a requirement's own envelope
    (for example {"count": n, "books": [...]}); anything else is returned as-is."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for value in body.values():
            if isinstance(value, list):
                return value
    return body


def page_problems(html, lib):
    """The page loads: its scripts do not shadow lib.js, and the sidebar links every section."""
    problems = []
    inline = "\n".join(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I))
    for helper in sorted(set(re.findall(r"^function\s+(\w+)\s*\(", lib, re.MULTILINE))):
        if re.search(rf"\bfunction\s+{re.escape(helper)}\s*\(", inline):
            problems.append(f"the page defines {helper} again: lib.js already provides it")
    nav = re.search(r'<nav[^>]*\bid\s*=\s*["\']nav["\'][^>]*>(.*?)</nav>', html, re.S | re.I)
    links = nav.group(1) if nav else ""
    for section in re.findall(r'<section[^>]*\bid\s*=\s*["\'](section-[\w-]+)["\']', html, re.I):
        if f"#{section}" not in links:
            problems.append(f'<nav id="nav"> has no link to #{section}: the section stays hidden')
    if re.search(r'class\s*=\s*["\'][^"\']*\bstats\b', html) and "#dashboard" not in links:
        problems.append('<nav id="nav"> has no link to #dashboard: the stats stay hidden')
    return problems


def script_syntax_problems(html):
    """A JavaScript syntax error stops the whole page: parse each inline script when node is here."""
    node = shutil.which("node")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I)
    if node is None or not scripts:
        return []
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        for number, script in enumerate(scripts, 1):
            if not script.strip():
                continue
            path = Path(tmp) / f"page-{number}.js"
            path.write_text(script, "utf-8")
            done = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
            if done.returncode:
                error = next((line.strip() for line in done.stderr.splitlines()
                              if "Error" in line), "syntax error")
                problems.append(f"inline script {number} has a JavaScript syntax error: {error}")
    return problems


def skip(record, steps):
    for step in steps:
        add(record, step, "skipped", "an earlier step did not pass")


try:
    page = client.get("/")
    ok = page.status_code == 200 and "<html" in page.text.lower()
    add(None, "page", "pass" if ok else "fail", f"GET / -> {page.status_code}")
    if ok:
        try:
            lib = client.get("/lib.js").text
        except Exception:
            lib = ""
        problems = page_problems(page.text, lib) + script_syntax_problems(page.text)
        for problem in problems:
            add(None, "page", "fail", problem)
        if not problems:
            add(None, "page", "pass", "the scripts parse, use lib.js and the nav links every section")
except Exception as exc:
    page = None
    add(None, "page", "fail", f"GET / -> {type(exc).__name__}: {exc}")
call(None, "stats", "GET", "/api/stats", (200,))

def plural(one):
    if one.endswith("y") and not one.endswith(("ay", "ey", "oy", "uy")):
        return one[:-1] + "ies"
    return one + ("es" if one.endswith(("s", "x", "ch", "sh")) else "s")

try:
    schema = client.get("/openapi.json").json()
except Exception as exc:
    add(None, "routes", "fail", f"GET /openapi.json -> {type(exc).__name__}: {exc}")
    finish()
paths = schema.get("paths", {})
expected = set(json.loads(sys.argv[1]))
found = [m.group(1) for p in paths if (m := re.fullmatch(r"/api/([a-z][a-z0-9_]*)", p))
         and m.group(1) != "stats" and "get" in paths[p]]
record_names = list(found)  # the record loop below reuses the name "found" for a bool
for name in expected:
    # The plan may name a record in the singular: "student" for /api/students (trial 7
    # of 8 December, whose repair task then could not change anything right).
    if name not in found and plural(name) not in found:
        add(name, "routes", "fail", f"no GET /api/{name} route for this record of the plan")
expected |= {plural(name) for name in expected}


def item_path(name):
    for p in paths:
        if re.fullmatch(rf"/api/{name}/\{{[^}}]+\}}", p):
            return p
    return None


def follow(part):
    if isinstance(part, dict) and "$ref" in part:
        target = schema
        for key in part["$ref"].lstrip("#/").split("/"):
            target = target[key]
        return follow(target)
    if isinstance(part, dict) and "anyOf" in part:
        options = [o for o in part["anyOf"] if o.get("type") != "null"]
        return follow(options[0]) if options else {}
    return part if isinstance(part, dict) else {}


def first_id(things):
    try:
        rows = rows_of(client.get(f"/api/{things}").json())
        return rows[0]["id"] if rows else 1
    except Exception:
        return 1



_PIECE = re.compile(r"(\\d|\\w|\[[^\]]+\]|\\.|[^\\\[\](){}|*+?^$.])"
                    r"(\{(\d+)(?:,(\d*))?\}|\+|\*|\?)?")


def from_pattern(pattern):
    r"""A text that fits a simple pattern such as ^\d{3}-\d{4}$ or ^[A-Z]{2}\d+$.

    Trial 15 of 9 December: the backend gave the phone number a format of its own,
    and every made-up value was refused. None when the pattern is not that simple
    (alternatives, groups): the other values are tried then.
    """
    body = pattern.removeprefix("^").removesuffix("$")
    text, position = "", 0
    while position < len(body):
        match = _PIECE.match(body, position)
        if not match:
            return None
        atom, quantifier, low = match.group(1), match.group(2), match.group(3)
        count = int(low) if low else (0 if quantifier in ("*", "?") else 1)
        if atom == r"\d":
            sample = "7"
        elif atom == r"\w":
            sample = "a"
        elif atom.startswith("["):
            inside = atom[1:-1]
            sample = ("7" if "0-9" in inside or r"\d" in inside else
                      "A" if "A-Z" in inside else "a" if "a-z" in inside else inside[:1])
        else:
            sample = atom[-1]  # a literal, or an escaped one such as \.
        text += sample * count
        position = match.end()
    return text if re.search(pattern, text) else None


def value(name, part, realistic=False):
    """A value the request model accepts. realistic: the second try, for a create
    that a rule refused (trial 6 of 8 December: "Student number must be exactly 9
    digits" refused 1 and "Check ..."): a 9-digit number, a grade in the middle."""
    part, low = follow(part), name.lower()
    numbered = any(word in low for word in ("number", "phone", "code", "_no"))
    kind, fmt = part.get("type"), part.get("format", "")
    if "enum" in part:
        return part["enum"][0]
    pattern = part.get("pattern")
    if pattern:
        # The pattern usually lists the allowed values: ^(active|completed)$.
        choices = [c.strip().strip("^$") for c in re.sub(r"[()]", "", pattern).split("|")
                   if c.strip().strip("^$")] if re.fullmatch(r"\^?\([^)]+\)\$?", pattern) else []
        if choices:
            return choices[0]
        made = from_pattern(pattern)
        if made is not None:
            return made
    if "default" in part and part["default"] is not None:
        return part["default"]
    if kind in ("integer", "number"):
        if low.endswith("_id"):
            return first_id(plural(low[:-3]))
        low_limit = part.get("minimum", part.get("exclusiveMinimum", 0))
        number = max(1, low_limit + (1 if "exclusiveMinimum" in part else 0))
        if realistic:
            number = random.randint(100000000, 999999999) if numbered else 50
        if "maximum" in part:
            number = min(number, part["maximum"])
            if realistic:
                number = max(low_limit, (low_limit + part["maximum"]) // 2)
        return number if kind == "integer" else float(number)
    if kind == "boolean":
        return False
    if kind == "array":
        return []
    if kind == "object":
        return {}
    today = datetime.date.today() + datetime.timedelta(days=7)
    if fmt == "date" or "date" in low:
        return today.isoformat()
    if fmt == "date-time":
        return f"{today.isoformat()}T12:00:00"
    if "time" in low:
        return "12:00"
    if fmt == "email" or "email" in low:
        return f"check{random.randint(1000, 9999)}@example.com"
    if realistic and numbered:
        return str(random.randint(10 ** 8, 10 ** 9 - 1))[: part.get("maxLength", 9)]
    text = f"Check {low.replace('_', ' ')} {random.randint(1000, 9999)}"
    if part.get("maxLength"):
        text = text[: part["maxLength"]]
    return text.ljust(part.get("minLength", 0), "x")


def body_for(path, method, realistic=False):
    operation = paths.get(path, {}).get(method, {})
    content = operation.get("requestBody", {}).get("content", {}).get("application/json", {})
    model = follow(content.get("schema", {}))
    return {name: value(name, part, realistic)
            for name, part in model.get("properties", {}).items()}


for name in found:
    steps = ["list", "search", "create", "get", "update", "delete", "gone"]
    base = f"/api/{name}"
    if name not in expected and "post" not in paths.get(base, {}):
        # A helper route (the audit log, a report), not a record: no CRUD expected.
        outcome, response = call(name, "list", "GET", base, (200,))
        continue
    outcome, response = call(name, "list", "GET", base, (200,))
    if outcome == "pass":
        answer = as_json(response)
        if not isinstance(answer, list):
            # A wrapper object instead of the list itself: in backend/main.py the route
            # must return the list itself (return database.list_<things>(search)).
            shape = (f"an object with the keys {sorted(answer)}" if isinstance(answer, dict)
                     else type(answer).__name__)
            result["checks"][-1].update(result="fail", detail=(
                f"GET {base} answers {shape}, not a list: in backend/main.py the route must "
                f"return the list itself (return database.list_{name}(search)), not wrap it"))
    call(name, "search", "GET", f"{base}?search=a", (200,))
    if "post" not in paths.get(base, {}):
        add(name, "create", "fail", f"no POST {base} route")
        skip(name, steps[3:])
        continue
    body = body_for(base, "post")
    outcome, response = call(name, "create", "POST", base, (200, 201), body)
    realistic = outcome == "rule"
    if realistic:  # a rule refused the made-up values: once more with realistic ones
        result["checks"].pop()
        body = body_for(base, "post", realistic=True)
        outcome, response = call(name, "create", "POST", base, (200, 201), body)
    new_id = None
    if outcome == "pass":
        try:
            new_id = response.json().get("id")
        except Exception:
            pass
        if new_id is None:
            result["checks"][-1].update(result="fail",
                                        detail=f"POST {base} answers no record with an id")
    if new_id is None:
        skip(name, steps[3:])
        continue
    # The search must really filter: the record it just created is findable by a value
    # of it, and a search that matches nothing does not answer every record.
    body_of = as_json(response) if outcome == "pass" else {}
    needles = [v for v in body_of.values() if isinstance(v, str) and len(v.strip()) >= 3]
    if not needles:
        add(name, "search", "skipped", "the created record has no text field to search")
    else:
        found = False
        for needle in needles:
            outcome_s, response_s = call(name, "search", "GET",
                                         f"{base}?search={quote(needle)}", (200,))
            rows = rows_of(as_json(response_s)) if outcome_s == "pass" else None
            if isinstance(rows, list) and any(
                    isinstance(r, dict) and r.get("id") == new_id for r in rows):
                found = True
        if not found:
            add(name, "search", "fail", f"GET {base}?search=... does not find the record "
                "it just created: the search must filter a text column")
        outcome_s, response_s = call(name, "search", "GET", f"{base}?search=zzqxjv77", (200,))
        rows = rows_of(as_json(response_s)) if outcome_s == "pass" else None
        if isinstance(rows, list) and any(
                isinstance(r, dict) and r.get("id") == new_id for r in rows):
            add(name, "search", "fail", f"GET {base}?search=... ignores the search: "
                "a search that matches nothing must not answer every record")
    item = item_path(name)
    if item is None:
        add(name, "get", "fail", f"no {base}/{{id}} route")
        skip(name, steps[4:])
        continue
    one = re.sub(r"\{[^}]+\}", str(new_id), item)
    call(name, "get", "GET", one, (200,))
    if "put" in paths[item]:
        call(name, "update", "PUT", one, (200,), body_for(item, "put", realistic) or body)
    else:
        add(name, "update", "fail", f"no PUT {item} route")
    if "delete" in paths[item]:
        outcome, _ = call(name, "delete", "DELETE", one, (200, 204))
        if outcome == "pass":
            call(name, "gone", "GET", one, (404,))
        else:
            skip(name, ["gone"])
    else:
        add(name, "delete", "fail", f"no DELETE {item} route")
        skip(name, ["gone"])

# The page's own forms: what the browser sends must be accepted by the API. The
# earlier checks used bodies the master built from the schema; this one uses the
# field names of the page, so a form that posts the wrong fields is caught too.
for table, inner in re.findall(r'<form[^>]*id="form-([a-z_]+)"[^>]*>(.*?)</form>',
                               page.text if page is not None else "", re.S | re.I):
    if table not in record_names:
        continue
    fields = re.findall(r'<(?:input|select|textarea)[^>]*name="([^"]+)"', inner, re.I)
    operation = paths.get(f"/api/{table}", {}).get("post", {})
    model = follow(operation.get("requestBody", {}).get("content", {})
                   .get("application/json", {}).get("schema", {}))
    properties = model.get("properties", {})
    body = {field: (value(field, properties[field]) if field in properties
                    else "Check value")
            for field in fields if field != "id"}
    try:
        response = client.post(f"/api/{table}", json=body)
    except Exception as exc:
        add(table, "form", "fail", f"the page form crashes: {type(exc).__name__}: {exc}")
        continue
    if response.status_code in (200, 201):
        add(table, "form", "pass",
            f"the page's form POST /api/{table} with {sorted(body)} -> {response.status_code}")
    elif response.status_code == 400:
        add(table, "form", "rule",
            f"the page's form POST /api/{table} -> 400 {response.text[:120]}")
    else:
        add(table, "form", "fail",
            f"the page's form POST /api/{table} with {sorted(body)} -> "
            f"{response.status_code} {response.text[:160]}")

# The generated test suite is part of the result: the app may start and still
# break its own tests. A failure is reported, not fatal (the project's rules say
# the app only has to start), so the UI and the escalation step can see it.
try:
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
                          capture_output=True, text=True, timeout=120)
    lines = [line for line in done.stdout.strip().splitlines() if line.strip()]
    result["tests"] = {"ok": done.returncode == 0,
                       "summary": (lines[-1] if lines else "no output")[:300],
                       "failed": [line for line in lines if line.startswith("FAILED")][:8]}
except Exception as exc:
    result["tests"] = {"ok": False, "summary": f"{type(exc).__name__}: {exc}"[:300],
                       "failed": []}
finish()
'''


def expected_records(tasks: list[Task]) -> list[str]:
    """The record names the decomposer wrote into the task descriptions (may be empty)."""
    for task in tasks:
        match = _RECORDS.search(task.description)
        if match:
            names = [n.strip().lower().replace(" ", "_") for n in match.group(1).split(",")]
            return [n for n in names if n]
    return []


def _not_started(error: str) -> dict:
    return {"started": False, "error": error, "summary": "the application does not start",
            "passed": 0, "failed": 0, "rules": 0, "checks": [], "tests": None}


def run(folder: Path, records: list[str]) -> dict:
    """Load the application in folder (a copy of it) and try its routes."""
    with tempfile.TemporaryDirectory(prefix="dap-accept-") as copy:
        root = Path(copy) / "app"
        shutil.copytree(folder, root, ignore=shutil.ignore_patterns(
            ".git", "app.db", "__pycache__", ".pytest_cache"))
        try:
            done = subprocess.run([sys.executable, "-c", _SCRIPT, json.dumps(records)],
                                  cwd=root, capture_output=True, text=True,
                                  timeout=TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return _not_started(f"the check did not finish within {TIMEOUT_SEC} s")
    for line in reversed(done.stdout.splitlines()):
        if line.startswith(MARKER):
            return json.loads(line[len(MARKER):])
    lines = [line for line in done.stderr.strip().splitlines() if line.strip()]
    return _not_started("\n".join(lines[-4:]) or "the check gave no result")


def check(project_id: str, records: list[str] = ()) -> dict:
    """Run the acceptance check, write acceptance.json into the project and commit it."""
    report = run(integrator.project_dir(project_id), list(records))
    integrator.commit_master_file(project_id, ACCEPTANCE_FILE,
                                  json.dumps(report, indent=2) + "\n",
                                  f"master: acceptance check ({report['summary']})")
    logger.info("Acceptance check of project %s: %s", project_id, report["summary"])
    return report
