"""Runs the tasks the master sends, one at a time, in the order received.

Owner: Eray - Sprint 3.

For each task: build the prompt (prompts.py), ask the local model, read the
SUMMARY line and the "=== FILE: <path> ===" blocks of the answer (the older JSON
shape {"summary", "files"} too; Markdown code fences around a file's content are
removed) and check the files: exactly the
task's target_files, none empty, Python files without syntax errors, and every
Python file really loads (verify(): the template, the dependency files and the
new files are written to a temporary folder and each new .py file is run once).
verify() then checks what the next agents rely on: init_db() runs twice and
every table has its list_/get_/add_/update_/delete_ functions; main.py calls only
defined database functions with fitting parameters, has routes for every table
and its GET routes answer; the page calls only existing
routes and element ids, with the methods, form fields, columns and stats keys
the running API really has (check_page_against_api); the generated tests run
(a test group keeps at most MAX_NEW_TESTS new tests and drops the ones that still
fail after its correction, with the count in the summary).

The sheet of the layers below (interface_for, okan_fix 9 December): before the
first answer, the backend cards get the tables and functions of database.py and
the page and tests get the routes of main.py with their bodies, status codes and
real answers, read from the running code. The page then gets no backend files:
the short sheet replaces them in the prompt.

Self-correction: when a check fails, the model gets the problem (for example
"NameError: name 'database' is not defined") and answers again, at most
FIX_ROUNDS times. Still wrong after that: TASK_STATE_FAILED with the problem.
For known mistakes (HINTS) the problem also says the likely cause. A small model
often answers a correction with the very same files: it is then told so, and the
next answer is asked with more variety (REPEAT_TEMPERATURE).

With LLM_MOCK=1 no model is asked: every target file gets a fixed, working
content (MOCK_FILES), so the whole flow can be tested without Ollama.
MOCK_DELAY_SEC (default 0) makes a mock task take that long, so a demo can
show the agent as busy.
"""

import ast
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from collections.abc import Callable
from datetime import datetime, timezone
from html.parser import HTMLParser

from dap.shared.enums import A2ATaskState, AgentStatus, TaskType
from dap.shared.llm_client import chat
from dap.shared.schemas import (
    A2ATask,
    Artifact,
    DapTaskOutput,
    DapTaskPayload,
    GeneratedFile,
    Message,
    Part,
    TaskStatusA2A,
)
from dap.worker import prompts

logger = logging.getLogger("dap.worker")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ running one task


def _extract_json(text: str) -> dict:
    """Parse the model's JSON answer, tolerating code fences or stray prose."""
    text = text.strip()
    try:  # a plain JSON answer may itself contain ``` inside a file's content
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("the answer has no '=== FILE: <path> ===' blocks") from None
        return json.loads(text[start : end + 1])


_FENCE = re.compile(r"^\s*```[\w+.-]*[ \t]*\r?\n(.*?)\r?\n?```\s*$", re.DOTALL)


def clean_content(text: str) -> str:
    """Remove the Markdown code fence a model may wrap around a whole file."""
    match = _FENCE.match(text)
    return match.group(1) if match else text


# Mistakes that are always the same text and have one right form: repaired here
# instead of costing a correction round each.
_MOUNT_AS_DECORATOR = re.compile(r"^@(app\.mount\()", re.MULTILINE)
_REFUSED_STATUS = re.compile(r"\.status_code == (?:400|422)\b")


def repair_known_mistakes(output: DapTaskOutput) -> None:
    """Fix mechanical mistakes in place.

    Trial 3 of 8 December: the template's last line app.mount(...) came back as
    @app.mount(...), like the routes above it, a syntax error that two corrections
    did not see. Trial 7: tests asserted 400 for input the request model refuses
    with 422 (and the guide saying so did not help): refused input is either.
    """
    for file in output.files:
        if file.path == "backend/main.py":
            file.content = _MOUNT_AS_DECORATOR.sub(r"\1", file.content)
        elif file.path.startswith("tests/"):
            file.content = _REFUSED_STATUS.sub(".status_code in (400, 422)", file.content)
        elif file.path == "frontend/index.html":
            file.content = repair_field_ids(file.content)


def check_output(payload: DapTaskPayload, output: DapTaskOutput) -> None:
    """Exactly the target files (a revision: at least one of them), none empty,
    Python that compiles. Raises ValueError."""
    allowed = set(payload.target_files)
    written = [file.path for file in output.files]
    outside = [path for path in written if path not in allowed]
    if outside:
        raise ValueError(f"file outside target_files: {', '.join(outside)}. Write only "
                         f"{', '.join(payload.target_files)}: the other files belong to "
                         "other agents and stay as they are")
    if payload.type == TaskType.REVISION:
        # A follow-up changes only what the request needs: the unchanged files stay
        # as they are on disk, so the model does not have to repeat thousands of
        # tokens it already got (and a small model starts losing files when it must).
        if not written:
            raise ValueError("the model did not write any file: apply the request to at "
                             f"least one of {', '.join(payload.target_files)}")
    else:
        missing = [path for path in payload.target_files if path not in written]
        if missing:
            raise ValueError(f"the model did not write: {', '.join(missing)}")
    for file in output.files:
        if not file.content.strip():
            raise ValueError(f"empty file: {file.path}")
        if file.path.endswith(".py"):
            try:
                compile(file.content, file.path, "exec")
            except SyntaxError as exc:
                line = (exc.text or "").strip()  # the model sees which line to change
                raise ValueError(f"syntax error in {file.path}, line {exc.lineno}: {exc.msg}"
                                 + (f"\n    {line}" if line else "")) from None


FIX_ROUNDS = 2          # extra answers the model may give after a failed check
# The database and testing answers are checked by running code, and one more
# round is cheap next to a failed card: they get one extra correction.
FIX_ROUNDS_HARD = 3
REPEAT_TEMPERATURE = 0.7  # for the answer after one that repeated the previous answer

_stop_event = threading.Event()  # set when the running task is cancelled (A2A CancelTask)
_live_lock = threading.Lock()
_live: dict = {}  # the model's writing progress of the current task (A2A progress)


def _live_report(round_number: int, task_type: str):
    """The on_chunk callback for the current task's model call (streaming).

    chat() reports the whole answer so far; from it we keep the current file
    (the last '=== FILE: ... ===' marker) and the last 600 characters.
    """
    marker = re.compile(r"=== FILE: *(?P<path>[^\s=]+) *===")

    def report(generated_tokens: int, text: str) -> None:
        current = None
        for match in marker.finditer(text):
            current = match.group(1)
        with _live_lock:
            _live.update(round=round_number, type=task_type, generated_tokens=generated_tokens,
                         current_file=current, tail=text[-600:])

    return report


def live_progress(task_id: str) -> dict:
    """The writing progress of one task (None when it is not generating now)."""
    with _live_lock:
        if _live.get("task_id") != task_id:
            return {}
        return {key: value for key, value in _live.items() if key != "task_id"}


def _live_start(task_id: str, task_type: str) -> None:
    with _live_lock:
        _live.clear()
        _live.update(task_id=task_id, type=task_type, round=0, generated_tokens=0,
                     current_file=None, tail="")


def _live_end() -> None:
    with _live_lock:
        _live.clear()


class TaskCanceled(Exception):
    """The master cancelled the task while the model was working on it."""


def cancel_requested() -> bool:
    """True when the task the executor is running right now was cancelled."""
    return _stop_event.is_set()

# Error text -> the likely cause, in words a small model acts on. First match wins.
HINTS: list[tuple[str, str]] = [
    ('near "WHERE": syntax error',
     "In SQL the WHERE part comes before ORDER BY and LIMIT. Build the query as "
     'sql = "SELECT * FROM <table>", add " WHERE ..." only when there is a search, '
     'and add " ORDER BY ..." at the very end. Simpler: a list of one table is just '
     'return search_rows("<table>", ["<text column>", ...], search).'),
    ('near "ORDER": syntax error',
     "ORDER BY is written twice or too early. Start with "
     'sql = "SELECT * FROM <table>" (no ORDER BY in it), add " WHERE ..." only when '
     'there is a search, and add " ORDER BY ..." once, at the very end. Simpler: a list '
     'of one table is just return search_rows("<table>", ["<text column>", ...], search).'),
    ("no such function",
     "SQL runs inside SQLite, not Python: it has no Python functions such as str(), "
     "int() or isdigit() (REGEXP works only through connect() and execute() of "
     "backend/db.py, never through sqlite3.connect). Keep CHECK constraints simple (IN (...), >= 0, "
     "length(...)) and check formats such as digits or e-mail in the Python function: "
     "raise ValueError(\"short message\") when the value is wrong."),
    ("CHECK constraint failed",
     "A row breaks a CHECK of its table: fix the sample data or the CHECK. In LIKE the "
     "one-character wildcard is _ (not ?); better keep CHECK simple and check formats "
     "such as digits in the Python function with ValueError."),
    ('near ",": syntax error',
     "A comma where SQL does not take one. An UPDATE is written "
     '"UPDATE <table> SET <column> = ?, <column> = ? WHERE id = ?" (no VALUES, no comma '
     "before WHERE); the last column of a CREATE TABLE has no comma after it. Simpler: "
     'an update_<thing> is just return update_row("<things>", <thing>_id, '
     '{"<column>": <value>, ...}).'),
    ('near "VALUES": syntax error',
     "VALUES belongs to INSERT only. An UPDATE is written "
     '"UPDATE <table> SET <column> = ?, <column> = ? WHERE id = ?". Simpler: an '
     'update_<thing> is just return update_row("<things>", <thing>_id, '
     '{"<column>": <value>, ...}).'),
    # Trial 12 of 9 December: CHECK (... phone_number.isdigit()) inside the SQL.
    ('near "(": syntax error',
     "A Python call inside the SQL, such as phone.isdigit() or len(name): SQL has "
     "length(name), and digits are checked with phone REGEXP '^[0-9]+$' (or in the "
     "Python function with ValueError). Otherwise a bracket is in the wrong place."),
    (": syntax error",
     "Check the order of the SQL parts: SELECT ... FROM ... JOIN ... WHERE ... GROUP BY "
     "... ORDER BY ... LIMIT ..., and that every opened bracket and quote is closed."),
    ("no such column",
     "A query names a column that its CREATE TABLE does not have: use the exact column "
     "names of your tables."),
    ("no such table: main.",
     "A sample row links to a table that is not created yet (the table of a later "
     "step). Leave that link empty (None) in the sample rows of this table."),
    ("no such table", "A query names a table that init_db() does not create."),
    # Trial 18 of 9 December: add_bookmark wrote update_row("bookmarks", 0, {...}).
    ("answered None without an error",
     'An add_<thing> inserts the record and answers it: return insert_row("<things>", '
     '{"<column>": <value>, ...}) after its rule checks. update_row only changes a record '
     "that exists (there is no id 0), so it answers None for a new one."),
    ("Incorrect number of bindings",
     "The SQL has a different number of ? than the tuple has values: one value per ?, "
     "in the order of the columns it names."),
    ("incomplete input",
     "A SQL string is not finished: every opening bracket and quote must be closed. "
     "Check each CREATE TABLE statement on its own, then its INSERT statements. A comma "
     "after a piece of the SQL string (\"...\",) cuts the SQL there: the pieces of one "
     "string are written next to each other without commas."),
    ("which backend/main.py does not have",
     "Delete from the page every part that uses those paths: its section, table, form, "
     "buttons and JavaScript. The page shows only what backend/main.py offers."),
    # Trial 6 of 8 December: len(client.get(...)) and a fixed /api/students/1.
    ("'Response'",
     "client.get(...)/post(...) answers a Response, not the data: read its body with "
     ".json(), for example rows = client.get(\"/api/<things>\").json(), then len(rows)."),
    ("assert 404 ==",
     "The test asks for a record by an id that does not exist (a fixed /api/<things>/1, "
     "or a number or code field used as the id): create the record in the test and use "
     "the \"id\" of the create answer: new_id = response.json()[\"id\"]."),
    ("fixture 'client' not found",
     "Keep the ready lines above '--- write below this line ---' of tests/test_app.py: they "
     "give the `client`; tests/conftest.py is ready and must not be written."),
    ("execute() takes from 1 to 2 positional arguments",
     "execute(sql, params) takes the SQL as ONE string and ONE tuple of values. The "
     "pieces of one long SQL string are written next to each other WITHOUT a comma "
     "between them (a comma makes each piece a separate argument). For several sample "
     "rows, loop: for row in [(...), (...)]: execute(\"INSERT ... VALUES (?, ?)\", row)."),
    ("UnboundLocalError",
     "A variable is given a value only inside an if, so it does not exist when the if "
     "is skipped. Give it a value before the if, for example params = () before "
     "if search:."),
    ("KeyError",
     "A dict has no such key. In a test: an answer that was refused (400 or 422) has "
     "only \"detail\", no \"id\": check response.status_code before reading its fields. "
     "In backend code: a row of fetch_all/fetch_one has only the columns of its "
     "table (and the AS names of its SELECT): compute other values, such as an average "
     "or a result, in Python from those columns."),
    ("UNIQUE constraint failed",
     "init_db() inserts sample data that is already there: insert it only when the table "
     "is empty."),
]


def hint(problem: str) -> str:
    """The likely cause of a known mistake, or an empty string."""
    for text, cause in HINTS:
        if text in problem:
            return f"Likely cause: {cause}"
    return ""


_NAME_ERROR = re.compile(r"NameError: name '(\w+)' is not defined")


def name_hint(problem: str, payload: DapTaskPayload) -> str:
    """A NameError for a function another agent's file defines: say how to call it.

    Trial 3 of 8 December: main.py called check_pass_status(...) instead of
    database.check_pass_status(...).
    """
    match = _NAME_ERROR.search(problem)
    if not match:
        return ""
    name = match.group(1)
    for file in payload.dependency_files:
        if file.path.endswith(".py") and re.search(rf"^def {name}\(", file.content, re.MULTILINE):
            module = Path(file.path).stem
            return (f"Likely cause: {name} is a function of {file.path}; call it as "
                    f"{module}.{name}(...) (the file imports the module, not its functions).")
    return ""


VERIFY_TIMEOUT_SEC = 60
TESTS_TIMEOUT_SEC = 120
# First words of the problem when only some generated tests fail. After the last
# correction such a task is still accepted, with the count in its summary.
TESTS_FAIL = "Some generated tests fail"


# A group of tests: at most this many new tests, one correction, then the new tests
# that still fail are dropped (Shopping List of 9 December: 16 tests in a group that
# asked for 4, three corrections per group, nine minutes for the tests alone).
MAX_NEW_TESTS = 5
TEST_FIX_ROUNDS = 1
_TEST_START = re.compile(r"^def (test_\w+)\s*\(")
_FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) tests/test_app\.py::(test_\w+)", re.MULTILINE)


def _test_blocks(content: str) -> list[tuple[str, int, int]]:
    """(name, first line, end line) of every top-level test function, decorators included."""
    lines = content.splitlines(keepends=True)
    blocks = []
    for index, line in enumerate(lines):
        match = _TEST_START.match(line)
        if not match:
            continue
        start = index
        while start > 0 and lines[start - 1].startswith("@"):
            start -= 1
        end = index + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
            end += 1
        blocks.append((match.group(1), start, end))
    return blocks


def drop_tests(content: str, names: set[str]) -> str:
    """The test file without the named test functions."""
    lines = content.splitlines(keepends=True)
    gone = {i for name, start, end in _test_blocks(content) if name in names
            for i in range(start, end)}
    return "".join(line for i, line in enumerate(lines) if i not in gone)


def _new_tests(content: str, kept: str) -> list[str]:
    old = {name for name, _, _ in _test_blocks(kept)}
    return [name for name, _, _ in _test_blocks(content) if name not in old]


def cap_new_tests(output: DapTaskOutput, kept: str, limit: int) -> None:
    """Keep only the first `limit` new tests of the answer (in place)."""
    for file in output.files:
        if file.path == "tests/test_app.py":
            extra = _new_tests(file.content, kept)[limit:]
            if extra:
                file.content = drop_tests(file.content, set(extra))


def drop_failing_new_tests(output: DapTaskOutput, problem: str, kept: str) -> int:
    """Remove the new tests that still fail when the fault is in the tests, not the app.

    A failing test whose cause is inside the application stays: it shows a bug.
    """
    if app_fault(problem):
        return 0
    dropped = 0
    for file in output.files:
        if file.path == "tests/test_app.py":
            failing = set(_FAILED_TEST.findall(problem)) & set(_new_tests(file.content, kept))
            if failing:
                file.content = drop_tests(file.content, failing)
                dropped += len(failing)
    return dropped


def app_fault(problem: str) -> bool:
    """True when the generated tests fail because the application itself fails.

    Asking the model to fix the tests again cannot help then (and it may weaken
    them): the answer is accepted and the revision task repairs the application.
    """
    return problem.startswith(TESTS_FAIL) and "The application itself fails" in problem

# Runs one generated file once, from the application folder, as `python <file>` would.
_RUN_FILE = (
    "import runpy, sys; sys.path.insert(0, '.'); "
    "runpy.run_path(sys.argv[1], run_name='dap_check')"
)

# database.py: init_db() twice (the app restarts), the five functions of every table,
# and each of them really called once: list (also with a search), add with sample values
# made from its parameters, get, update and delete of the new record; then every other
# function that needs no argument (a summary) once.
_CHECK_DATABASE = '''
import inspect, sqlite3, sys, traceback
sys.path.insert(0, ".")
from backend import database, db
database.init_db()
try:
    database.init_db()
except Exception as exc:
    sys.exit(f"init_db() fails when it runs a second time (every restart of the app): "
             f"{type(exc).__name__}: {exc}. Use CREATE TABLE IF NOT EXISTS and add the "
             "sample data only when the table is empty.")


def singular(name):
    if name.endswith("ies"):
        return name[:-3] + "y"
    if name.endswith(("sses", "xes", "ches", "shes")):
        return name[:-2]
    return name[:-1] if name.endswith("s") else name


def plural(name):
    if name.endswith("y") and not name.endswith(("ay", "ey", "oy", "uy")):
        return name[:-1] + "ies"
    if name.endswith(("s", "x", "ch", "sh")):
        return name + "es"
    return name + "s"


with sqlite3.connect(db.DB_PATH) as connection:
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
if not tables:
    sys.exit("init_db() creates no table")
# The functions of a table: list_ takes the plural, the others the singular. A table
# named in the singular (student) is common, so both spellings are accepted
# (test of 8 December: list_students was rejected because the table was "student").
names, missing, singular_tables = {}, [], []
for table in tables:
    one, many = singular(table), plural(singular(table))
    found = {}
    for action, spellings in (("list", (many, table, one)), ("get", (one, table)),
                              ("add", (one, table)), ("update", (one, table)),
                              ("delete", (one, table))):
        options = [f"{action}_{spelling}" for spelling in dict.fromkeys(spellings)]
        hit = next((name for name in options if callable(getattr(database, name, None))), None)
        if hit:
            found[action] = hit
        else:
            missing.append(options[0])
            if table == one:
                singular_tables.append(table)
    names[table] = found
if missing:
    why = ""
    if singular_tables:
        shown = ", ".join(dict.fromkeys(singular_tables))
        why = (f" The table {shown} is named in the singular; name tables in the plural "
               f"(for example {plural(singular_tables[0])}) and keep the function names.")
    sys.exit("backend/database.py does not define these functions: " + ", ".join(missing)
             + ". Write list_/get_/add_/update_/delete_ for every table." + why)


def call(function_name, /, *args, **kwargs):
    """Call a function of database.py; a broken business rule (ValueError) is allowed.

    function_name is positional-only: a record field called "name" comes in kwargs
    (trial 16 of 9 December: update_contact(..., name=...) crashed the check itself).
    """
    try:
        return getattr(database, function_name)(*args, **kwargs)
    except (ValueError, sqlite3.IntegrityError):  # a rule or a constraint said no: fine
        return None
    except Exception as exc:
        traceback.print_exc()
        shown = ", ".join([repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()])
        sys.exit(f"{function_name}({shown}) fails: {type(exc).__name__}: {exc}")


def sample(parameter, second=False):
    """A plausible value for a parameter of an add_ function.

    second: another set, for an add_ whose own rules refuse the first one (a number
    of exactly 9 digits, a grade from 0 to 100, a date that is not in the future).
    """
    kind, name = str(parameter.annotation).lower(), parameter.name.lower()
    numbered = any(word in name for word in ("number", "phone", "code", "_no"))
    if "bool" in kind or name.startswith(("is_", "has_")) or name in ("done", "active"):
        return True
    if "int" in kind or name.endswith("_id"):
        if second and not name.endswith("_id"):
            return 918273645 if numbered else 50
        return 1
    if "float" in kind:
        return 50.0 if second else 1.0
    if "date" in name.split("_") or name in ("birthdate", "deadline"):  # not candidate_name
        return "2020-01-01" if second else "2030-01-01"
    if "email" in name:
        return "check@example.com"
    if second and numbered:  # 9 digits no sample row uses (trial 4: 123456789 was taken)
        return "918273645"
    return "Check value"


added = []  # (delete_, id) of the records the round trips added
for table in tables:
    list_, get_, add_, update_, delete_ = (
        names[table][action] for action in ("list", "get", "add", "update", "delete"))
    rows = call(list_)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        sys.exit(f"{list_}() must answer a list of dicts, not {rows!r:.80}")
    if inspect.signature(getattr(database, list_)).parameters:
        call(list_, "a")
    add = getattr(database, add_)
    needed = [p for p in inspect.signature(add).parameters.values()
              if p.default is inspect.Parameter.empty
              and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    record = refused = None
    for second in (False, True):
        values = [sample(p, second) for p in needed]
        try:
            record, refused = add(*values), None
            break
        except (ValueError, sqlite3.IntegrityError) as exc:  # its own rule said no
            refused = exc
        except Exception as exc:
            traceback.print_exc()
            shown = ", ".join(repr(a) for a in values)
            sys.exit(f"{add_}({shown}) fails: {type(exc).__name__}: {exc}")
    if refused is not None:
        # Its rules refuse both sets of made-up values: that is a rule at work, not a
        # bug (test of 8 December: "exactly 9 digits" was reported as "answered None
        # without an error"). The round trip of this table cannot be tried then.
        print(f"{add_} refused the sample values ({refused}); round trip not checked")
        continue
    if record is None:
        sys.exit(f"{add_}(...) answered None without an error: it must answer the new "
                 "record (a rule that says no raises ValueError)")
    if not isinstance(record, dict) or "id" not in record:
        sys.exit(f"{add_}(...) must answer the new record as a dict with its id, "
                 f"not {record!r:.80}. execute() answers the new id of an INSERT.")
    if set(record) == {"id"}:
        sys.exit(f"{add_}(...) answers only {record!r}: answer the whole new record, for "
                 f"example new_id = execute(...) then return {get_}(new_id)")
    if not isinstance(call(get_, record["id"]), dict):
        sys.exit(f"{get_}({record['id']}) does not find the record {add_} just added")
    # update_ with the values add_ accepted, every field given (trial 4 of 8 December:
    # its UPDATE ... VALUES SQL was never run, as its fields were optional).
    parameters = list(inspect.signature(getattr(database, update_)).parameters.values())[1:]
    fields = [p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    by_name = {}
    if any(p.kind is p.VAR_KEYWORD for p in parameters):
        # update_student(student_id, **kwargs) (trial 7): the other fields go by name.
        by_name = {p.name: value for p, value in zip(needed, values)
                   if p.name not in {f.name for f in fields}}
    call(update_, record["id"], *[sample(p, second) for p in fields], **by_name)
    if inspect.signature(getattr(database, list_)).parameters:
        needles = [str(v) for v in record.values()
                   if isinstance(v, str) and len(v.strip()) >= 3][:5]
        if needles:
            found = False
            for needle in needles:
                hits = call(list_, needle)
                if any(isinstance(r, dict) and r.get("id") == record["id"]
                       for r in hits or []):
                    found = True
                    break
            if not found:
                sys.exit(f"{list_}(...) does not find the record {add_} just added "
                         f"(tried {needles!r}): the search must really filter a text column, "
                         "for example sql += ' WHERE <text column> LIKE ?' with "
                         "(f'%{search}%',).")
        misses = call(list_, "zzqxjv77")
        if any(isinstance(r, dict) and r.get("id") == record["id"] for r in misses or []):
            sys.exit("list_<things>(search) ignores the search: a search that matches "
                     "nothing must answer an empty list, not every record.")
    added.append((delete_, record["id"]))

# Every other function that needs no argument (a summary, statistics) runs once, over
# the sample data and the records added above (trial 4 of 8 December:
# get_class_summary() read s["average"], a column that does not exist, and only the
# backend task found it).
done = {name for found in names.values() for name in found.values()} | {"init_db"}
for name, function in vars(database).items():
    if (name.startswith("_") or name in done or not inspect.isfunction(function)
            or function.__module__ != database.__name__):
        continue
    if not [p for p in inspect.signature(function).parameters.values()
            if p.default is inspect.Parameter.empty
            and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]:
        call(name)
for delete_, record_id in added:
    call(delete_, record_id)
'''

# database.py, schema stage: the tables exist and init_db() can run twice. The five
# functions of every table come in the next card of the same file.
_CHECK_SCHEMA = '''
import sqlite3, sys
sys.path.insert(0, ".")
from backend import database, db
database.init_db()
try:
    database.init_db()
except Exception as exc:
    sys.exit(f"init_db() fails when it runs a second time (every restart of the app): "
             f"{type(exc).__name__}: {exc}. Use CREATE TABLE IF NOT EXISTS and add the "
             "sample data only when the table is empty.")
with sqlite3.connect(db.DB_PATH) as connection:
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    if not tables:
        sys.exit("init_db() creates no table")
    for table in tables:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
        if "id" not in columns:
            sys.exit(f"table {table} has no id column (every table needs "
                     "id INTEGER PRIMARY KEY AUTOINCREMENT)")
print("tables:", ", ".join(tables))
'''

# main.py: every GET route without a path parameter answers without a server error.
_CHECK_BACKEND = '''
import sys, traceback
sys.path.insert(0, ".")
from fastapi.testclient import TestClient
from backend.main import app
client = TestClient(app)
paths = [route.path for route in app.routes
         if "GET" in (getattr(route, "methods", None) or ()) and route.path.startswith("/api")
         and "{" not in route.path]
if not paths:
    sys.exit("backend/main.py has no GET route under /api")
if "/api/stats" not in paths:  # the page's dashboard relies on it (template of main.py)
    sys.exit('backend/main.py has no GET /api/stats route: add it, answering counts for '
             'the dashboard, for example {"tasks": 12, "done": 4}')
for path in paths:
    try:
        response = client.get(path)
    except Exception as exc:
        traceback.print_exc()
        sys.exit(f"GET {path} fails: {type(exc).__name__}: {exc}")
    if response.status_code >= 500 or response.status_code == 422:
        sys.exit(f"GET {path} answers {response.status_code}: {response.text[:200]} "
                 "(a fixed path answering 422 is usually swallowed by an earlier "
                 "/{id} route: declare fixed routes before /{id} routes)")
# A record's list route answers the list itself (trial 17 of 9 December:
# {"contacts": [...]} broke the page, the search and the acceptance check).
from backend import database
for base in [p for p in paths if p.count("/") == 2]:
    things = base.split("/")[2]
    if callable(getattr(database, f"list_{things}", None)):
        answer = client.get(base).json()
        if isinstance(answer, dict):
            sys.exit(f"GET {base} answers an object with the keys {sorted(answer)}, not a "
                     f"list: return the list itself, return database.list_{things}(search), "
                     "without wrapping it in a dict.")
# A list route must pass ?search= on to its list_<things>(search) function: a search
# that matches nothing may not answer every record (the page's search box relies on it).
# Only the list of a table: GET /api/overdue is a report and has no search.
import sqlite3
from backend import db
with sqlite3.connect(db.DB_PATH) as connection:
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
for base in [p for p in paths if p.count("/") == 2 and p.split("/")[2] in tables]:
    def rows_of(body):
        if isinstance(body, list):
            return body
        if isinstance(body, dict):  # a requirement may wrap the records, e.g. {"count": n, "books": [...]}
            return next((v for v in body.values() if isinstance(v, list)), body)
        return body
    try:
        every = rows_of(client.get(base).json())
        misses = rows_of(client.get(base, params={"search": "zzqxjv77"}).json())
    except Exception:
        continue  # the GET checks above already failed loudly
    if (isinstance(every, list) and every and isinstance(misses, list)
            and len(misses) >= len(every)):
        sys.exit(f"GET {base}?search=... answers every record: the route must pass the "
                 "?search= value on to list_<things>(search), for example "
                 "def list_<things>(search: str | None = None) with "
                 "database.list_<things>(search).")
'''

# The interface of the finished layers, read from the running code: the tables and
# functions of database.py and the routes of main.py with their bodies and answers.
# A small model reads a short, exact sheet better than whole files (trials of 9
# December: the page read fields the API never answered, forms missed required fields).
_SHEET = '''
import inspect, json, sqlite3, sys
sys.path.insert(0, ".")
sheet = {"tables": {}, "functions": [], "routes": []}

def shape(value):
    if isinstance(value, list):
        first = next((item for item in value if isinstance(item, dict)), None)
        return {"list": True, "keys": list(first) if first else []}
    if isinstance(value, dict):
        return {"list": False, "keys": list(value)}
    return None

try:
    from backend import database, db
    database.init_db()
    with sqlite3.connect(db.DB_PATH) as connection:
        for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = "
                                           "'table' AND name NOT LIKE 'sqlite_%'"):
            sheet["tables"][table] = [
                [c[1], c[2], bool(c[3]), bool(c[5])]
                for c in connection.execute(f"PRAGMA table_info({table})")]
    for name, function in list(vars(database).items()):
        if (name.startswith("_") or name == "init_db" or not inspect.isfunction(function)
                or function.__module__ != database.__name__):
            continue
        signature = inspect.signature(function)
        required = [p for p in signature.parameters.values()
                    if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
        entry = {"name": name, "signature": str(signature), "answer": None}
        try:  # a copy of the database: calling a function changes nothing that stays
            if name.startswith(("add_", "update_", "delete_")):
                pass
            elif not required:
                entry["answer"] = shape(function())
            elif len(required) == 1 and name.startswith("get_"):
                entry["answer"] = shape(function(1))  # the first sample record
        except Exception:
            pass
        sheet["functions"].append(entry)
except Exception as exc:
    sheet["database_error"] = f"{type(exc).__name__}: {exc}"

def kind(prop):
    if "enum" in prop:
        return "one of " + "/".join(map(str, prop["enum"]))
    types = [p.get("type") for p in prop.get("anyOf", [prop]) if p.get("type") not in (None, "null")]
    return types[0] if types else "value"

try:
    from fastapi.testclient import TestClient
    from backend.main import app
    spec = app.openapi()
    schemas = spec.get("components", {}).get("schemas", {})
    client = TestClient(app)
    for path, operations in spec.get("paths", {}).items():
        if not path.startswith("/api"):
            continue
        for method, operation in operations.items():
            route = {"method": method.upper(), "path": path, "body": [], "query": [],
                     "status": next((code for code in operation.get("responses", {})
                                     if code.startswith("2")), "200"), "answer": None}
            route["query"] = [p["name"] for p in operation.get("parameters", [])
                              if p.get("in") == "query"]
            content = operation.get("requestBody", {}).get("content", {})
            schema = content.get("application/json", {}).get("schema", {})
            if "$ref" in schema:
                schema = schemas.get(schema["$ref"].split("/")[-1], {})
            required = set(schema.get("required", []))
            route["body"] = [[field, field in required, kind(prop)]
                             for field, prop in schema.get("properties", {}).items()]
            if route["method"] == "GET" and path.count("{") <= 1:
                try:
                    import re
                    response = client.get(re.sub(r"\\{[^}]*\\}", "1", path))
                    if response.status_code == 200:
                        route["answer"] = shape(response.json())
                except Exception:
                    pass
            sheet["routes"].append(route)
except Exception as exc:
    sheet["api_error"] = f"{type(exc).__name__}: {exc}"
print("SHEET:" + json.dumps(sheet))
'''


def _fill(root: Path, files: list[GeneratedFile]) -> None:
    """The template, then the given files on top of it, in one folder."""
    if prompts.TEMPLATE_DIR.is_dir():
        shutil.copytree(prompts.TEMPLATE_DIR, root, dirs_exist_ok=True)
    for file in files:
        target = root / file.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8")


def read_sheet(root: Path) -> dict:
    """The interface of the application in root (_SHEET); empty when it cannot run."""
    try:
        result = subprocess.run([sys.executable, "-c", _SHEET], cwd=root, capture_output=True,
                                text=True, timeout=VERIFY_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return {}
    line = next((line for line in reversed(result.stdout.splitlines())
                 if line.startswith("SHEET:")), "")
    try:
        return json.loads(line[len("SHEET:"):]) if line else {}
    except ValueError:
        return {}


def _answer_text(answer: dict | None) -> str:
    if not answer:
        return ""
    if not answer["keys"]:
        return "a list (empty in the sample data)" if answer["list"] else "{}"
    keys = "{" + ", ".join(answer["keys"]) + "}"
    return f"list of {keys}" if answer["list"] else keys


def database_sheet(sheet: dict) -> str:
    """The tables and functions of database.py, for the backend cards."""
    if not sheet.get("functions"):
        return ""
    lines = ["Tables of backend/database.py (the columns of every record):"]
    for table, columns in sheet["tables"].items():
        parts = []
        for name, kind, notnull, key in columns:
            parts.append(f"{name} {kind}" + (" key" if key else "")
                         + (" required" if notnull and not key else ""))
        lines.append(f"  {table}: " + ", ".join(parts))
    lines.append("Functions of backend/database.py (call exactly these, with these "
                 "parameters; the answers are real answers of the sample data):")
    for function in sheet["functions"]:
        answer = _answer_text(function["answer"])
        lines.append(f"  database.{function['name']}{function['signature']}"
                     + (f"  answers {answer}" if answer else ""))
    return "\n".join(lines)


def api_sheet(sheet: dict) -> str:
    """The routes of main.py with bodies, status codes and answers, for page and tests."""
    if not sheet.get("routes"):
        return ""
    lines = ["The API of backend/main.py, read from the running application (use exactly "
             "these methods, paths, body fields and answer fields):"]
    for route in sheet["routes"]:
        query = "?" + "&".join(f"{name}=" for name in route["query"]) if route["query"] else ""
        text = f"  {route['method']} {route['path']}{query}"
        if route["body"]:
            text += "  body {" + ", ".join(
                f"{name}: {kind}" + (" (required)" if required else "")
                for name, required, kind in route["body"]) + "}"
        text += f"  -> {route['status']}"
        answer = _answer_text(route["answer"])
        if answer:
            text += f" {answer}"
        lines.append(text)
    return "\n".join(lines)


def interface_for(payload: DapTaskPayload) -> str:
    """The sheet of the layers this task builds on, or "" when it has none.

    A backend card gets the database sheet; a frontend or testing card the API sheet.
    A card that writes the file itself (a revision) gets none: it has the files.
    """
    deps = {file.path for file in payload.dependency_files}
    targets = set(payload.target_files)
    wants_api = "backend/main.py" in deps and "backend/main.py" not in targets
    wants_database = ("backend/database.py" in deps and "backend/database.py" not in targets
                      and "backend/main.py" in targets)
    if not (wants_api or wants_database):
        return ""
    with tempfile.TemporaryDirectory(prefix="dap-sheet-") as folder:
        root = Path(folder)
        _fill(root, payload.dependency_files)
        sheet = read_sheet(root)
    return api_sheet(sheet) if wants_api else database_sheet(sheet)


def _run(root: Path, args: list[str], what: str, timeout: int = VERIFY_TIMEOUT_SEC,
         own: set[str] = frozenset()) -> str | None:
    """Run Python in the application folder; the last lines of the error, or None.

    own: the files of this task; the error says whether the failing line is in one
    of them or in a file of another agent.
    """
    try:
        result = subprocess.run([sys.executable, *args], cwd=root, capture_output=True,
                                text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"{what} did not finish within {timeout} s"
    if result.returncode == 0:
        return None
    lines = [line for line in result.stderr.strip().splitlines() if line.strip()]
    return f"{what}:\n" + _failing_line(lines, root, own) + "\n".join(lines[-4:])


READY_FILES = ("backend/db.py", "frontend/lib.js", "tests/conftest.py")  # template parts no agent writes


def _failing_line(lines: list[str], root: Path, own: set[str]) -> str:
    """The deepest traceback frame in a generated file, so the model sees that line.

    The last lines of a traceback often point into a ready helper (backend/db.py),
    not into the line of the generated file that called it wrongly. When that line
    is in another agent's file, the model is told so: it cannot change that file.
    """
    frames = [i for i, line in enumerate(lines)
              if line.lstrip().startswith("File ") and root.name in line
              and not any(ready in line.replace("\\", "/") for ready in READY_FILES)]
    if not frames:
        return ""
    i = frames[-1]
    frame = lines[i].strip().replace("\\", "/")
    frame = re.sub(r'File "[^"]*' + re.escape(root.name) + r'/', 'File "', frame)
    code = lines[i + 1].strip() if i + 1 < len(lines) else ""
    path = re.match(r'File "([^"]+)"', frame)
    if not own or (path and path.group(1) in own):
        return f"Your line: {frame}\n    {code}\n"
    return (f"The error is inside {path.group(1) if path else 'another file'}, which another "
            f"agent wrote and you cannot change: call its functions exactly as they are "
            f"defined there.\n    {frame}\n    {code}\n")


def _defined_names(source: str) -> set[str]:
    """Top-level functions, classes, variables and imports of a Python file."""
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


HELPERS = {"connect", "execute", "fetch_all", "fetch_one", "search_rows", "insert_row",
           "update_row"}  # backend/db.py


def check_database_calls(main_source: str, database_source: str) -> str | None:
    """Every database.<name> that main.py uses must be defined in database.py."""
    used = sorted({node.attr for node in ast.walk(ast.parse(main_source))
                   if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                   and node.value.id == "database"})
    defined = _defined_names(database_source)
    missing = [name for name in used if name not in defined]
    if not missing:
        return None
    functions = sorted(n for n in defined
                       if not n.startswith("_") and n[0].islower() and n not in HELPERS)
    return ("backend/main.py uses database." + ", database.".join(missing)
            + ", which backend/database.py does not define. Use only: " + ", ".join(functions))


def _call_mistake(call: ast.Call, function: ast.FunctionDef) -> str | None:
    """Why this call does not fit the function's parameters, or None when it fits."""
    if any(isinstance(arg, ast.Starred) for arg in call.args) or any(
            keyword.arg is None for keyword in call.keywords):
        return None  # *args or **values: the names are known only at run time
    spec = function.args
    positional = [a.arg for a in [*spec.posonlyargs, *spec.args]]
    with_default = set(positional[len(positional) - len(spec.defaults):]) if spec.defaults else set()
    keyword_only = {a.arg: d is not None for a, d in zip(spec.kwonlyargs, spec.kw_defaults)}
    if len(call.args) > len(positional) and spec.vararg is None:
        return f"it gives {len(call.args)} values, the function takes {len(positional)}"
    given = set(positional[:len(call.args)])
    for keyword in call.keywords:
        if keyword.arg not in positional and keyword.arg not in keyword_only:
            if spec.kwarg is None:
                return f"{keyword.arg}= is not a parameter of it"
        given.add(keyword.arg)
    missing = [name for name in positional if name not in given and name not in with_default]
    missing += [name for name, default in keyword_only.items() if not default and name not in given]
    if missing:
        return "it leaves out " + ", ".join(missing)
    return None


def check_database_arguments(main_source: str, database_source: str) -> str | None:
    """Every database.<function>(...) call of main.py fits that function's parameters.

    A route that calls add_book(title, author) while the function needs isbn too
    loads fine and fails only when someone saves (the acceptance check, or the user).
    """
    functions = {node.name: node for node in ast.parse(database_source).body
                 if isinstance(node, ast.FunctionDef)}
    problems = []
    for node in ast.walk(ast.parse(main_source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "database"
                and node.func.attr in functions):
            continue
        function = functions[node.func.attr]
        mistake = _call_mistake(node, function)
        if mistake:
            problems.append(f"line {node.lineno}: {ast.unparse(node)[:120]}: {mistake}; "
                            f"backend/database.py defines def {function.name}"
                            f"({ast.unparse(function.args)})")
    if not problems:
        return None
    return ("backend/main.py calls functions of backend/database.py with the wrong "
            "parameters (backend/database.py stays as it is: change the calls):\n"
            + "\n".join(problems[:5]))


_ROUTE = re.compile(r"@app\.(?:get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']")
_LIST_FUNCTION = re.compile(r"^def list_(\w+)\(", re.MULTILINE)
_CREATED_TABLE = re.compile(r"CREATE TABLE (?:IF NOT EXISTS )?[\"'`]?(\w+)", re.IGNORECASE)


def check_routes_cover_tables(main_source: str, database_source: str) -> str | None:
    """Every table of database.py (a list_<things> function) has its /api/<things> routes.

    Pre-test of 17 November: database.py had a third table, main.py left it out, and
    the page then called routes that did not exist. Only a list_ function of a created
    table counts: list_overdue_loans() is a report, not a table that needs five routes.
    """
    created = {name.lower() for name in _CREATED_TABLE.findall(database_source)}
    tables = [name for name in _LIST_FUNCTION.findall(database_source)
              if not created or name.lower() in created]
    routed = {path.split("/")[2] for path in _ROUTE.findall(main_source)
              if path.startswith("/api/") and len(path.split("/")) > 2}
    missing = [table for table in tables if table not in routed]
    if not missing:
        return None
    return ("backend/main.py has no routes for " + ", ".join(missing) + ", although "
            "backend/database.py has their tables (list_" + ", list_".join(missing) + "). "
            "Add for each: GET /api/<things> (with ?search=), GET /api/<things>/{id}, "
            "POST /api/<things>, PUT /api/<things>/{id} and DELETE /api/<things>/{id}.")


_CONTRACT_RECORD = re.compile(r"^-\s+([a-z][a-z0-9_]*)(?::\s*(.*))?$")
_CONTRACT_ENDPOINT = re.compile(r"^-\s+(GET|POST|PUT|PATCH|DELETE)\s+(\S+)\s+->\s*(.*)$")
_FIELD_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def contract_from_description(description: str) -> dict:
    """The build contract of a task, read back from its description (plan.contract_text).

    {"records": {table: [field, ...]}, "endpoints": [(method, path)],
    "error_format": str}; empty pieces when the task carries no contract.
    Only plain field names count: a value described in words is no column.
    """
    contract: dict = {"records": {}, "endpoints": [], "error_format": ""}
    start = description.find("BUILD CONTRACT")
    if start == -1:
        return contract
    for line in description[start:].splitlines()[1:]:
        line = line.strip()
        endpoint = _CONTRACT_ENDPOINT.match(line)
        if endpoint:
            contract["endpoints"].append((endpoint.group(1), endpoint.group(2)))
            continue
        if line.startswith("- Errors:"):
            contract["error_format"] = line[len("- Errors:"):].strip()
            continue
        record = _CONTRACT_RECORD.match(line)
        if record:
            fields = [f.strip() for f in (record.group(2) or "").split(",")]
            contract["records"][record.group(1)] = [f for f in fields if _FIELD_NAME.match(f)]
    return contract


_TABLE_COLUMN = re.compile(r"([a-z_][a-z0-9_]*)\s+(?:TEXT|INTEGER|REAL|NUMERIC|BLOB)\b",
                          re.IGNORECASE)
_SQL_WORDS = {"primary", "foreign", "unique", "check", "constraint", "key"}


def contract_tables(database_source: str) -> dict[str, set[str]]:
    """Table name -> column names, read from the CREATE TABLE statements.

    Only typed definitions count (a name followed by TEXT/INTEGER/...):
    constraint lines and prose of the file never match. A table whose columns
    the parser cannot read maps to an empty set, and the caller skips it
    instead of guessing wrongly.
    """
    tables: dict[str, set[str]] = {}
    matches = list(_CREATED_TABLE.finditer(database_source))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else match.start() + 2000
        segment = database_source[match.start():end]
        tables[match.group(1).lower()] = {
            column.lower() for column in _TABLE_COLUMN.findall(segment)
            if column.lower() not in _SQL_WORDS}
    return tables


def check_contract_fields(contract: dict, tables: dict[str, set[str]],
                          require_tables: bool) -> str | None:
    """Every field of the build contract is a column of its table.

    The guard against a schema that quietly drops a field of the requirement
    (an author column nobody downstream then knows). Tables the parser cannot
    read are skipped; a missing table counts only when require_tables (the
    finished schema step, not the first of two steps).
    """
    problems = []
    expected = []
    for name, fields in contract["records"].items():
        columns = tables.get(name)
        if columns is None:
            if require_tables:
                problems.append(f"the table {name} is missing")
                expected.append(f"{name} must have exactly these columns: {', '.join(fields)}")
            continue
        if not columns:
            continue
        missing = [field for field in fields if field not in columns]
        if missing:
            problems.append(f"table {name} has no column{'s' if len(missing) > 1 else ''} "
                            + ", ".join(missing))
            expected.append(f"{name} must have exactly these columns: {', '.join(fields)}")
    if not problems:
        return None
    return ("backend/database.py does not match the BUILD CONTRACT: "
            + "; ".join(problems) + ". " + "; ".join(expected) + ". "
            + "Write the CREATE TABLE with the full column list and keep every "
              "existing column. "
            + "Add each missing column to its CREATE TABLE with exactly that name "
              "(TEXT works for a timestamp or a text field) and keep every existing "
              "column unchanged: the API, the page and the tests use these names")


def _path_matches(want: str, have: str) -> bool:
    """Two route paths match segment by segment; a {param} matches any segment."""
    want_parts, have_parts = want.split("/"), have.split("/")
    return len(want_parts) == len(have_parts) and all(
        a == b or (a.startswith("{") and a.endswith("}"))
        or (b.startswith("{") and b.endswith("}"))
        for a, b in zip(want_parts, have_parts))


def check_contract_endpoints(contract: dict, routes: list[tuple[str, str]]) -> str | None:
    """Every special endpoint of the build contract exists among the routes."""
    missing = [(method, path) for method, path in contract["endpoints"]
               if not any(route_method.upper() == method
                          and _path_matches(path.split("?")[0], route_path)
                          for route_method, route_path in routes)]
    if not missing:
        return None
    return ("backend/main.py does not have the endpoints of the BUILD CONTRACT: "
            + ", ".join(f"{method} {path}" for method, path in missing)
            + ". Add them with exactly the answer shapes the contract states")


_ROUTE_METHOD = re.compile(r"@app\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']")


def check_route_order(main_source: str) -> str | None:
    """A literal route declared after a parameterized route that shadows it.

    FastAPI matches in declaration order: /api/items/{item_id} written before
    /api/items/export.csv catches "export.csv" first and answers 422.
    """
    routes = [(match.group(1), match.group(2))
              for match in _ROUTE_METHOD.finditer(main_source)]
    for index, (method, path) in enumerate(routes):
        if "{" in path:
            continue  # a parameterized route is the shadow, not the shadowed one
        segments = path.strip("/").split("/")
        for earlier_method, earlier in routes[:index]:
            if earlier_method != method:
                continue
            other = earlier.strip("/").split("/")
            if len(other) == len(segments) and all(
                    o == s or o.startswith("{") for o, s in zip(other, segments)):
                return (
                    f"backend/main.py: the route {earlier} ({method.upper()}) is declared "
                    f"before {path}, so it catches it first and {path} can never answer "
                    "(FastAPI matches in declaration order). Move the route of "
                    f"{path} above {earlier}.")
    return None
_API_PATH = re.compile(r"[\"'`](/api/[^\"'`\s]*)")
_ELEMENT = re.compile(r"getElementById\(\s*[\"'`]([^\"'`$]+)[\"'`]\s*\)")
# An id given in markup the script builds, or set on an element: id="x", id=x, .id = "x"
_ID_IN_SCRIPT = re.compile(r"\bid\s*=\s*\\?[\"']?([\w-]+)")
_JS_COMMENTS = re.compile(r"/\*.*?\*/|^[ \t]*//[^\n]*", re.DOTALL | re.MULTILINE)


class _Page(HTMLParser):
    """Reads a page as a browser does: the ids of its elements and its inline scripts.

    Comments are skipped, ids may be written without quotes, and the text of a
    <script> block is kept as code.
    """

    def __init__(self, page: str):
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.scripts: list[str] = []
        self.forms: dict[str, list[str]] = {}  # form id -> the names of its fields
        # every named field: (tag, name, has an id, (line, column) of its "<")
        self.fields: list[tuple[str, str, bool, tuple[int, int]]] = []
        self._in_script = False
        self._form: str | None = None
        self.feed(page)
        self.close()

    def _field(self, tag, values):
        if tag in ("input", "select", "textarea") and values.get("name"):
            self.fields.append((tag, values["name"], bool(values.get("id")), self.getpos()))
        if tag == "form":
            self._form = values.get("id") or None
            if self._form:
                self.forms.setdefault(self._form, [])
        elif tag in ("input", "select", "textarea") and self._form and values.get("name"):
            self.forms[self._form].append(values["name"])

    def handle_comment(self, data):
        # A script inside a comment still names its lookups (the checker reports
        # them), while ids of elements inside a comment do not count.
        for body in re.findall(r"<script[^>]*>(.*?)</script>", data, re.DOTALL):
            self.scripts.append(body)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.add(values["id"])
        self._field(tag, values)
        self._in_script = tag == "script" and "src" not in values

    def handle_startendtag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.add(values["id"])
        self._field(tag, values)

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False
        elif tag == "form":
            self._form = None

    def handle_data(self, data):
        if self._in_script:
            self.scripts.append(data)


def _path_matches(page_path: str, route: str) -> bool:
    """One page call matches one route, segment by segment.

    A template-literal segment of the page (`${recordType}`) may be any real
    segment (the page builds one call for several record types); a route
    parameter ({ticket_id}) accepts any value; literal segments must match.
    """
    page_segments = page_path.strip("/").split("/")
    route_segments = route.strip("/").split("/")
    if len(page_segments) != len(route_segments):
        return False
    for page_segment, route_segment in zip(page_segments, route_segments):
        if page_segment.startswith("${") or route_segment.startswith("{"):
            continue
        if page_segment != route_segment:
            return False
    return True


def _router_routes(source: str) -> set[str]:
    """The paths of an APIRouter module: its prefix joined with every @router route."""
    prefix = re.search(r'APIRouter\([^)]*prefix="([^"]*)"', source)
    start = prefix.group(1) if prefix else ""
    return {start + match.group(1)
            for match in re.finditer(r'@router\.(?:get|post|put|delete)\("([^"]+)"\)', source)}


_EMPTY_BODY = re.compile(r"<!--\s*the stats, then one section per record type\s*-->\s*</div>")


def check_frontend(page: str, main_source: str, extra_source: str = "") -> str | None:
    """The page calls only routes of the application and looks up only ids it has.

    extra_source holds the ready router modules (auth.py and friends): their routes
    count too, so a page may call /api/auth/me even though main.py only includes
    the router.
    """
    parsed = _Page(page)
    code = _JS_COMMENTS.sub("", "\n".join(parsed.scripts))
    route_paths = [p.split("?")[0] for p in _ROUTE.findall(main_source)]
    route_paths += sorted(_router_routes(extra_source))
    unknown = []
    for raw in _API_PATH.findall(code):
        if "<" in raw:
            continue
        path = raw.split("?")[0]
        base = path.rstrip("/")
        # '/api/tasks/' + id: the concatenated value is one more dynamic segment.
        candidates = [base, base + "/${next}"] if path.endswith("/") else [base]
        if not any(_path_matches(candidate, route.rstrip("/"))
                   for candidate in candidates for route in route_paths):
            unknown.append(raw)
    problems = []
    if _EMPTY_BODY.search(page):
        # Trials 5 and 9 of 8-9 December: the template's placeholder comment was kept
        # and only the script was written, so the page showed nothing.
        problems.append(
            "the page body is still empty: the template comment <!-- the stats, then one "
            "section per record type --> is followed by nothing. Write in its place the "
            "<div class=\"stats\"> with one <div class=\"card stat\"> per count, then one "
            "<section class=\"panel\" id=\"section-<things>\"> per record with its search "
            "box, form and <div id=\"list-<things>\"></div>, as the rules at the top of "
            "the file describe")
    if unknown:
        problems.append("frontend/index.html calls " + ", ".join(sorted(set(unknown)))
                        + ", which backend/main.py does not have. Call only its routes: "
                        + ", ".join(sorted(set(route_paths)))
                        + " (backend/main.py stays as it is)")
    defined = parsed.ids | set(_ID_IN_SCRIPT.findall(code))
    missing = sorted({i for i in _ELEMENT.findall(code) if i not in defined})
    if missing:
        names = {field[1] for field in parsed.fields}
        problems.append("the script of frontend/index.html looks up element ids that the "
                        "page does not have: " + ", ".join(missing) + " (give an element "
                        "that id, outside any <!-- comment -->, or look up an id it has). "
                        "Write the elements in the HTML body, not in the script, for "
                        "example:\n" + "\n".join(
                            f'    <input name="{i}" id="{i}" ...>   (the form field name="{i}" '
                            f"has no id: give it id=\"{i}\" too, or read it as "
                            f"form.elements.{i})" if i in names else f"    {element_for(i)}"
                            for i in missing))
    return "\n".join(problems) or None


def repair_field_ids(page: str) -> str:
    """Give a named form field the id the script looks it up by.

    Plant Log of 9 December: the template asks for a hidden <input name="id">, the
    script read it with getElementById("id"), and three answers kept both as they
    were. Only a field that is the one field of that name and has no id gets it.
    """
    parsed = _Page(page)
    code = _JS_COMMENTS.sub("", "\n".join(parsed.scripts))
    defined = parsed.ids | set(_ID_IN_SCRIPT.findall(code))
    starts = [0] + [match.end() for match in re.finditer("\n", page)]
    inserts = []
    for name in {i for i in _ELEMENT.findall(code) if i not in defined}:
        fields = [field for field in parsed.fields if field[1] == name]
        if len(fields) != 1 or fields[0][2]:
            continue
        tag, _, _, (line, column) = fields[0]
        index = starts[line - 1] + column + 1 + len(tag)
        if page[index - len(tag) - 1:index].lower() == f"<{tag}":
            inserts.append((index, f' id="{name}"'))
    for index, text in sorted(inserts, reverse=True):
        page = page[:index] + text + page[index:]
    return page


def element_for(element_id: str) -> str:
    """The HTML element the page shell of the template uses for an id.

    Trial 5 of 8 December: the page had a script but no stats or sections, and three
    answers changed only the script, as "give an element that id" was all they read.
    """
    kind, _, name = element_id.partition("-")
    words = name.replace("_", " ").replace("-", " ").capitalize()
    if kind == "stat" and name:
        return (f'<div class="card stat"><span id="{element_id}">0</span>'
                f"<small>{words}</small></div>   (inside <div class=\"stats\">)")
    if kind == "search" and name:
        return f'<input id="{element_id}" type="search" placeholder="Search...">'
    if kind == "form" and name:
        return (f'<form id="{element_id}" class="form-grid card-inset"> ... the inputs, '
                "a submit button ... </form>")
    return f'<div id="{element_id}"></div>'


_API_CALL = re.compile(r"\b(?:api|fetch)\(\s*([\"'`])(/api/[^\"'`]*)\1")
_METHOD = re.compile(r"\bmethod\s*:\s*[\"'`](\w+)[\"'`]")
_NEXT_CALL = re.compile(r";|\b(?:api|fetch)\(")
# A renderTable column without a format function shows row[key] as it is.
_PLAIN_COLUMN = re.compile(r"\{\s*key\s*:\s*[\"'](\w+)[\"']\s*,\s*label\s*:\s*([\"'`])[^\"'`]*\2\s*\}")
_STAT_LOOP = re.compile(r"[\"'`]stat-(?:[\"'`]\s*\+|\$\{)")


def _names_of(word: str) -> set[str]:
    """The plural spellings a form id may stand for: book -> books, category -> categories."""
    word = word.replace("-", "_")
    return {word, word + "s", word + "es", word[:-1] + "ies" if word.endswith("y") else word}


# '/api/items/' + row.id + '/done': the rest of a path built by concatenation.
_CONCAT_VALUE = re.compile(r"\s*\+\s*[\w$.\[\]]+(?:\([^()]*\))?")
_CONCAT_TEXT = re.compile(r"\s*\+\s*([\"'`])([^\"'`]*)\1")


def _call_path(code: str, match: re.Match) -> tuple[str, int]:
    """The path of one api()/fetch() call, values as ${next}, and where it ends."""
    path, end = match.group(2), match.end()
    while True:
        text = _CONCAT_TEXT.match(code, end)
        value = None if text else _CONCAT_VALUE.match(code, end)
        if text:
            path, end = path + text.group(2), text.end()
        elif value:
            path, end = path + "${next}", value.end()
        else:
            return path, end


def _wrong_methods(code: str, routes: list[dict]) -> list[str]:
    """Calls whose path the API has, but not with that method (GET where it has POST)."""
    wrong = []
    for match in _API_CALL.finditer(code):
        full, end = _call_path(code, match)
        path = full.split("?")[0]
        window = code[end:end + 300]
        stop = _NEXT_CALL.search(window)
        window = window[:stop.start()] if stop else window
        found = _METHOD.search(window)
        if not found and re.search(r"\bmethod\b", window):
            continue  # a method chosen at run time (id ? "PUT" : "POST"): not readable here
        method = found.group(1).upper() if found else "GET"
        base = path.rstrip("/")
        candidates = [base, base + "/${next}"] if path.endswith("/") else [base]
        same = [route for route in routes if any(
            _path_matches(candidate, route["path"].rstrip("/")) for candidate in candidates)]
        if same and not any(route["method"] == method for route in same):
            has = ", ".join(sorted({route["method"] + " " + route["path"] for route in same}))
            shown = path.replace("${next}", "<value>")
            wrong.append(f"{method} {shown} (the API has {has}; give the call "
                         f'{{ method: "{same[0]["method"]}" }})' if len(same) == 1 else
                         f"{method} {shown} (the API has {has})")
    return sorted(set(wrong))


_JS_BUILTINS = {"length", "then", "catch", "map", "filter", "forEach", "find", "some",
                "every", "slice", "push", "join", "indexOf", "includes"}
_API_THEN = re.compile(r"api\(\s*[\"'](?P<path>/api/[^\"']+)[\"'][^)]*\)\s*\.then\(\s*\(?\s*(?P<var>\w+)\s*\)?\s*=>")
_API_AWAIT = re.compile(r"(?:const|let|var)\s+(?P<var>\w+)\s*=\s*await\s+api\(\s*[\"'](?P<path>/api/[^\"']+)[\"']")


def _list_answer_misuse(code: str, routes: list[dict]) -> list[str]:
    """data.<key> read off a bare-list answer, as if the list were wrapped in an object.

    The page then renders an empty table while the API is fine. Only clear cases:
    the variable of an api() answer of a list route of a record, read with a key
    that no record of that route has (and no JavaScript builtin).
    """
    lists = {route["path"].rstrip("/"): set(route["answer"]["keys"] or [])
             for route in routes if route["method"] == "GET" and route.get("answer")
             and route["answer"]["list"] and route["path"].count("/") == 2}
    if not lists:
        return []
    problems = []

    def scan(var: str, path: str, start: int) -> None:
        keys = lists.get(path.split("?")[0].rstrip("/"))
        if keys is None:
            return
        segment = code[start:start + 800]
        stop = segment.find("api(")
        if stop > 0:
            segment = segment[:stop]
        for key in sorted({m.group(1) for m in
                           re.finditer(rf"\b{re.escape(var)}\.(\w+)", segment)}):
            if key not in keys and key not in _JS_BUILTINS:
                problems.append(
                    f"the page reads {var}.{key} as if GET {path} wrapped its records in "
                    f"an object, but GET {path} answers the bare list itself, so the "
                    f"table stays empty. Pass the answer through apiList: "
                    f"renderTable('list-<things>', apiList({var}), columns) "
                    f"(apiList accepts the bare list and a wrapped one alike)")

    for match in _API_THEN.finditer(code):
        scan(match.group("var"), match.group("path"), match.end())
    for match in _API_AWAIT.finditer(code):
        scan(match.group("var"), match.group("path"), match.end())
    return sorted(set(problems))


def check_page_against_api(page: str, sheet: dict) -> str | None:
    """The page uses the API as it really is: methods, form fields, columns, stats keys.

    sheet comes from read_sheet() on the application with this page. Only clear cases
    are reported; a check whose answer the sheet does not have is skipped.
    """
    routes = sheet.get("routes") or []
    if not routes:
        return None
    parsed = _Page(page)
    code = _JS_COMMENTS.sub("", "\n".join(parsed.scripts))
    problems = []
    wrong = _wrong_methods(code, routes)
    if wrong:
        problems.append("frontend/index.html calls routes with a method the API does not "
                        "have: " + "; ".join(wrong) + ". Use the method of the API.")
    for form_id, names in parsed.forms.items():
        if not form_id.startswith("form-"):
            continue
        paths = {f"/api/{name}" for name in _names_of(form_id[len("form-"):])}
        create = next((route for route in routes if route["method"] == "POST"
                       and route["path"].rstrip("/") in paths and route["body"]), None)
        if create is None:
            continue
        updates = [route for route in routes if route["method"] in ("PUT", "PATCH")
                   and route["path"].rsplit("/", 1)[0] == create["path"].rstrip("/")]
        taken = {field[0] for route in [create, *updates] for field in route["body"]} | {"id"}
        unknown = [name for name in dict.fromkeys(names) if name not in taken]
        missing = [field[0] for field in create["body"] if field[1] and field[0] not in names]
        fields = ", ".join(field[0] for field in create["body"])
        if unknown:
            problems.append(f'the form {form_id} has fields the API does not take: '
                            f'{", ".join(unknown)} (POST {create["path"]} takes {fields}): '
                            "give each input the name of an API field")
        if missing:
            examples = "\n".join(
                f'    <select name="{name}" required></select>   (filled from the list route '
                "of the linked record)" if name.endswith("_id") else
                f'    <input name="{name}" required>' for name in missing)
            problems.append(f"the form {form_id} has no field for {', '.join(missing)}, which "
                            f"POST {create['path']} requires (without it every save answers "
                            f"422). Add to the form, for example:\n{examples}")
    gets = [route for route in routes if route["method"] == "GET" and "{" not in route["path"]]
    if gets and all(route["answer"] and (route["answer"]["keys"] or not route["answer"]["list"])
                    for route in gets):
        answered = {key for route in routes if route["answer"] for key in route["answer"]["keys"]}
        columns = sorted({match.group(1) for match in _PLAIN_COLUMN.finditer(code)} - answered)
        if columns:
            problems.append("renderTable columns read fields that no API answer has: "
                            + ", ".join(columns) + " (the answers have "
                            + ", ".join(sorted(answered)) + "). Use those names, or give "
                            "the column a format: (value, row) => ... that computes it.")
    stats = next((route for route in gets if route["path"] == "/api/stats"
                  and route["answer"] and not route["answer"]["list"]), None)
    if stats and _STAT_LOOP.search(code):
        keys = stats["answer"]["keys"]
        idle = sorted(i for i in parsed.ids if i.startswith("stat-") and i[5:] not in keys)
        if idle:
            problems.append("the dashboard fills stat-<key> from GET /api/stats, which answers "
                            + ", ".join(keys) + "; so " + ", ".join(idle) + " stay 0. Use "
                            "the ids " + ", ".join(f"stat-{key}" for key in keys) + ".")
    problems.extend(_list_answer_misuse(code, routes))
    return "\n".join(problems) or None


def run_generated_tests(root: Path) -> str | None:
    """Run the generated tests; None when they all pass.

    A test that errors in its setup (for example a fixture that does not exist) counts
    like a failing one, and its cause (the "E ..." line) goes back to the model too.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rfE", "--tb=line", "-p", "no:cacheprovider",
             "tests"], cwd=root, capture_output=True, text=True, timeout=TESTS_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return f"the generated tests did not finish within {TESTS_TIMEOUT_SEC} s"
    if result.returncode == 0:
        return None
    lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
    count = lambda word: int(m.group(1)) if (m := re.search(rf"(\d+) {word}", result.stdout)) else 0
    failed, errors = count("failed"), count("errors?")
    if result.returncode == 1 and failed + errors:
        total = count("passed") + failed + errors
        listed = [line for line in lines if line.startswith(("FAILED", "ERROR"))][:12]
        # the cause of each error, once: "E       fixture 'client' not found"
        causes = list(dict.fromkeys(line[1:].strip() for line in lines if line.startswith("E ")))[:4]
        # A traceback inside the application is not a test problem: say so, so the
        # model keeps the test that states the requirement instead of weakening it.
        # --tb=line names where the error was raised ("...\backend\database.py:19:
        # KeyError: 'boom'"): the place decides, not the kind of error (a KeyError
        # in tests/test_app.py, reading ["id"] of a refused answer, is the test's).
        raised = [line.replace("\\", "/") for line in lines if re.match(r".+?:\d+: ", line)
                  and not line.startswith(("FAILED", "ERROR"))]
        app_fault = [line[line.index("backend/"):] for line in raised if "/backend/" in line]
        app_fault += [c for c in causes if "Internal Server Error" in c]
        advice = (
            f"The application itself fails, not the tests ({app_fault[0][:160]}). "
            "Keep the tests that state the requirement and do not weaken them to hide "
            "an application error; fix only the tests that use wrong routes, fields or data."
            if app_fault else
            "Fix the tests that use wrong routes, fields, status codes or data; "
            "backend/main.py and backend/database.py stay as they are."
        )
        return (f"{TESTS_FAIL}: {count('passed')} of {total} pass.\n" + "\n".join(listed + causes)
                + "\n" + advice)
    if result.returncode == 5:
        return "tests/test_app.py has no test functions (def test_...)"
    return "the generated tests cannot run:\n" + "\n".join(lines[-6:])


def verify(payload: DapTaskPayload, output: DapTaskOutput) -> str | None:
    """Put the new files next to the template and the dependency files and check them.

    Every new Python file must load. Then, by file: database.py survives a second
    init_db() and has the five functions of every table; main.py calls only defined
    database functions, has routes for every table and its GET routes answer; the page
    calls existing routes
    and element ids; the generated tests run and pass. Returns the problem, or None.
    """
    written = {f.path for f in output.files}
    with tempfile.TemporaryDirectory(prefix="dap-check-") as folder:
        root = Path(folder)
        _fill(root, [*payload.dependency_files, *output.files])

        def text(path: str) -> str:
            file = root / path
            return file.read_text(encoding="utf-8") if file.is_file() else ""

        contract = contract_from_description(payload.description)
        for path in sorted(p for p in written if p.endswith(".py")):
            problem = _run(root, ["-c", _RUN_FILE, path], f"{path} fails when it is loaded",
                           own=written)
            if problem:
                return problem
        if "backend/database.py" in written:
            if payload.stage == "schema":
                problem = _run(root, ["-c", _CHECK_SCHEMA],
                               "backend/database.py schema check", own=written)
            else:
                problem = _run(root, ["-c", _CHECK_DATABASE], "backend/database.py check",
                               own=written)
            if problem:
                return problem
            problem = check_contract_fields(
                contract, contract_tables(text("backend/database.py")),
                require_tables=payload.stage != "schema")
            if problem:
                return problem
        if "backend/main.py" in written:
            problem = (check_database_calls(text("backend/main.py"), text("backend/database.py"))
                       or check_database_arguments(text("backend/main.py"),
                                                   text("backend/database.py"))
                       or check_routes_cover_tables(text("backend/main.py"),
                                                    text("backend/database.py"))
                       or check_route_order(text("backend/main.py"))
                       or (None if "Write backend/main.py from the template" in payload.description
                           else check_contract_endpoints(
                               contract, _ROUTE_METHOD.findall(text("backend/main.py"))))
                       or _run(root, ["-c", _CHECK_BACKEND], "the GET routes of backend/main.py",
                               own=written))
            if problem:
                return problem
        if "frontend/index.html" in written:
            extra = "\n".join(text(path.relative_to(root).as_posix())
                              for path in sorted(root.glob("backend/*.py")))
            problem = (check_frontend(text("frontend/index.html"), text("backend/main.py"), extra)
                       or check_page_against_api(text("frontend/index.html"), read_sheet(root)))
            if problem:
                return problem
        if "tests/test_app.py" in written:
            return run_generated_tests(root)
    return None


# The closing line may lack its last ===: === END FILE (trial 4 of 8 December wrote
# === END PATCH, and that line landed in main.py).
_END_FILE = r"^=== END FILE(?: *===)?[ \t]*\r?$"
_FILE_BLOCK = re.compile(
    r"^=== FILE: *(?P<path>[^\s=]+) *===[ \t]*\r?\n(?P<content>.*?)" + _END_FILE,
    re.DOTALL | re.MULTILINE)
_SUMMARY = re.compile(r"^SUMMARY:[ \t]*(?P<summary>.+?)\s*$", re.MULTILINE)


def _read_answer(text: str, payload: DapTaskPayload) -> DapTaskOutput:
    """The SUMMARY line and FILE blocks of the answer (prompts.ANSWER_FORMAT).

    An answer in the older JSON shape {"summary", "files"} is read too.
    """
    # A small model often forgets the "=== END FILE ===" line and closes its file
    # with a Markdown fence instead (LFM 2.5 trials of 9 December: the fence is the
    # last line of the answer). When every FILE block after the first one is closed
    # properly, or when there is exactly one unterminated block that ends the answer,
    # the closing fence ends the file, not the code inside it.
    tail = text.rstrip()
    if "=== FILE:" in text and not _FILE_BLOCK.search(text) and tail.endswith("```"):
        start = text.rfind("=== FILE:")
        path = text[start:].splitlines()[0]
        body = text[text.find("\n", start) + 1 : tail.rfind("```")]
        body = clean_content(body)  # a whole-file ```python fence after the marker line
        if body.lstrip().startswith("```"):  # an opening fence only (its pair was cut)
            body = body.split("\n", 1)[1]
        summary = _SUMMARY.search(text)
        files = [GeneratedFile(path=path.split(":", 1)[1].split("=")[0].strip(),
                               content=clean_content(body))]
        return DapTaskOutput(summary=summary["summary"] if summary else payload.title,
                             files=files)
    blocks = list(_FILE_BLOCK.finditer(text))
    if blocks:
        summary = _SUMMARY.search(text)
        files = [GeneratedFile(path=block["path"], content=clean_content(block["content"]))
                 for block in blocks]
        return DapTaskOutput(summary=summary["summary"] if summary else payload.title,
                             files=files)
    if "=== FILE:" in text:
        raise ValueError("a FILE block has no '=== END FILE ===' line (the answer may be "
                         "cut off): write every file completely and close each block")
    if "<<<<<<< SEARCH" in text or "=== PATCH:" in text:
        # A patch that could not be applied (no file to patch yet, or no
        # "=== PATCH: <path> ===" line above it): say what to write instead.
        raise ValueError(
            "the answer has no '=== FILE: <path> ===' blocks: a PATCH needs a file you "
            "already wrote and a '=== PATCH: <path> ===' line above each SEARCH part. "
            f"Write the whole file instead: {prompts.FILE_START.format(path='<path>')} ... "
            f"{prompts.FILE_END}")
    # The older JSON shape. A JSON parse error means nothing to the model (code with
    # { } inside is not JSON), so it gets the expected format instead.
    try:
        data = _extract_json(text)
    except ValueError:  # json.JSONDecodeError too
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError(
            "the answer has no '=== FILE: <path> ===' blocks: answer with the SUMMARY "
            f"line and one {prompts.FILE_START.format(path='<path>')} ... {prompts.FILE_END} "
            "block per file")
    files = [GeneratedFile(path=str(f.get("path", "")),
                           content=clean_content(str(f.get("content", ""))))
             for f in data.get("files", []) if isinstance(f, dict)]
    return DapTaskOutput(summary=str(data.get("summary") or payload.title), files=files)


REJECTED_DIR = Path(tempfile.gettempdir()) / "dap-rejected"

# A correction can come as a patch instead of whole files: only the lines that
# change are written again, so a small model does not rebuild a 500-line file
# for a one-line bug (search/replace beats complete rewrites and diffs).
# The closing "=== END PATCH ===" line is optional: small models often leave it out
# (test of 8 December), and the block then ends at the next PATCH block or at the
# end of the answer, as the closing ">>>>>>> REPLACE" line already may (_hunks).
_PATCH_BLOCK = re.compile(
    r"^=== PATCH: *(?P<path>[^\s=]+) *===[ \t]*\r?\n(?P<body>.*?)"
    r"(?:^=== END PATCH(?: *===)?[ \t]*\r?$|(?=^=== PATCH:)|\Z)",
    re.DOTALL | re.MULTILINE)
_SEARCH_START = re.compile(r"^<<<<<<< SEARCH[ \t]*\r?\n", re.MULTILINE)
_SEARCH_SPLIT = re.compile(r"^=======[ \t]*\r?\n", re.MULTILINE)
# A second ======= line also ends the new lines: small models close with it instead
# of >>>>>>> REPLACE (trial 2 of 8 December), and it must never land in the file.
# "<<<<<<< REPLACE" too: the arrows the wrong way round (trial 12 of 9 December).
_REPLACE_END = re.compile(r"^(?:[<>]{7} REPLACE|=======)[ \t]*$", re.MULTILINE)


def _hunks(body: str) -> list[tuple[str, str]]:
    """The (old, new) pairs of one PATCH block; the closing marker is optional."""
    starts = list(_SEARCH_START.finditer(body))
    if not starts:
        raise ValueError("no <<<<<<< SEARCH ... >>>>>>> REPLACE part")
    hunks: list[tuple[str, str]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(body)
        part = body[start.end():end]
        split = _SEARCH_SPLIT.search(part)
        if not split:
            raise ValueError("a SEARCH part has no ======= line before the new lines")
        new = part[split.end():]
        closing = _REPLACE_END.search(new)
        if closing:
            new = new[:closing.start()]
        old = part[:split.start()]
        if old.strip() == new.strip():
            # Trial 2 of 8 December: the same wording as _read_patches' whole-file check
            # so both paths send the model to write the whole corrected file.
            raise ValueError(
                "your PATCH changes nothing: the new lines are the same as the SEARCH "
                "lines. Change the line that causes the problem")
        hunks.append((old, new))
    return hunks

PATCH_FORMAT = (
    "Fix it with the smallest change. Answer with PATCH blocks, one per file you change:\n"
    "=== PATCH: <path> ===\n"
    "<<<<<<< SEARCH\n"
    "<a few exact lines to replace, copied from your file (at most 10 lines)>\n"
    "=======\n"
    "<the new lines>\n"
    ">>>>>>> REPLACE\n"
    "=== END PATCH ===\n"
    "One PATCH block may hold several SEARCH/REPLACE parts, applied in order; never put "
    "a whole file in SEARCH. Write no other text than the SUMMARY line and the PATCH "
    "blocks, no Markdown fences."
)

WHOLE_FILE_FORMAT = (
    "Answer with the whole corrected file again, in the same format: the SUMMARY line "
    "and one FILE block per path (=== FILE: <path> === ... === END FILE ===), no "
    "Markdown fences. Keep every part that already works and change only what the "
    "problem above needs."
)


_FILE_START = re.compile(r"^=== FILE: *(?P<path>[^\s=]+) *===[ \t]*\r?\n", re.MULTILINE)


def _salvage_answer(text: str) -> DapTaskOutput | None:
    """The files of a cut-off answer, the last one as far as it was written.

    Only used as the base of a PATCH correction: the truncated file is never saved,
    but the model can patch the lines it already wrote instead of writing them again.
    """
    starts = list(_FILE_START.finditer(text))
    if not starts:
        return None
    files: dict[str, str] = {}
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        body = re.split(_END_FILE, text[start.end():end], maxsplit=1, flags=re.MULTILINE)[0]
        files[start["path"]] = clean_content(body)
    return DapTaskOutput(summary="(base of the correction)",
                         files=[GeneratedFile(path=path, content=content)
                                for path, content in files.items()])


def _apply_hunk(content: str, old: str, new: str, path: str) -> str:
    """The content with one SEARCH part replaced; a near-miss is matched by lines.

    The exact text wins. Then the same text without the last line break, then the
    same lines with different trailing spaces (models often add or drop them).
    """
    found = content.count(old)
    if found == 1:
        return content.replace(old, new, 1)
    if found > 1:
        raise ValueError(
            f"the SEARCH lines are found {found} times in {path}: include a few "
            "more lines around them so they match exactly once")
    if old.rstrip("\n") and content.count(old.rstrip("\n")) == 1:
        # Only the last line break differs (often at the end of a file).
        return content.replace(old.rstrip("\n"), new.rstrip("\n"), 1)
    old_lines = old.splitlines()
    content_lines = content.splitlines(keepends=True)
    if old_lines:
        wanted = [line.rstrip() for line in old_lines]
        hits = [index for index in range(len(content_lines) - len(wanted) + 1)
                if all(content_lines[index + offset].rstrip() == wanted[offset]
                       for offset in range(len(wanted)))]
        if len(hits) == 1:
            index = hits[0]
            tail = content_lines[index + len(wanted) - 1]
            replacement = new
            if tail.endswith(("\n", "\r")) and not replacement.endswith("\n"):
                replacement += "\n"
            return ("".join(content_lines[:index]) + replacement
                    + "".join(content_lines[index + len(wanted):]))
    raise ValueError(
        f"the SEARCH lines were not found in {path}: copy them exactly from "
        "the file you wrote (same spaces and line breaks)")


LOOPING = ("your answer repeats the same lines again and again (the model got stuck in a "
           "loop): write every line only once")


def _looping(text: str) -> bool:
    """True when an answer is mostly the same few lines over and over.

    A small model at a low temperature can loop until max_tokens (test of 8 December:
    428 lines, 31 different); such an answer must not become the base of a patch.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return len(lines) >= 80 and len(set(lines)) < len(lines) / 4


def _as_answer(output: DapTaskOutput) -> str:
    """The files of an output written as one answer in the FILE block format."""
    blocks = "".join(
        f"{prompts.FILE_START.format(path=file.path)}\n{file.content}"
        f"{'' if file.content.endswith(chr(10)) else chr(10)}{prompts.FILE_END}\n"
        for file in output.files)
    return f"SUMMARY: {output.summary}\n{blocks}"


def _read_patches(text: str, previous: DapTaskOutput) -> DapTaskOutput | None:
    """The previous files with the answer's PATCH blocks applied; None when there are none.

    A SEARCH part must match the previous file exactly: a model that copies it wrong
    gets a clear problem back instead of a silently rewritten file.
    """
    blocks = list(_PATCH_BLOCK.finditer(text))
    if not blocks:
        return None
    files = {file.path: file.content for file in previous.files}
    changed: list[str] = []
    for block in blocks:
        path = block["path"]
        if path not in files:
            raise ValueError(f"a PATCH block names {path}, which is not one of your files: "
                             f"{', '.join(sorted(files))}")
        content = files[path]
        for old, new in _hunks(block["body"]):
            content = _apply_hunk(content, old, new, path)
        files[path] = content
        changed.append(path)
    if all(files[file.path] == file.content for file in previous.files):
        # Trial 2 of 8 December: SEARCH and REPLACE were the same lines, so the
        # "fix" changed nothing and the same error came back.
        raise ValueError("your PATCH changes nothing: the new lines are the same as the "
                         "SEARCH lines. Change the line that causes the problem")
    summary = _SUMMARY.search(text)
    return DapTaskOutput(
        summary=f"{summary['summary'] if summary else previous.summary} "
                f"(patched {', '.join(dict.fromkeys(changed))})",
        files=[GeneratedFile(path=path, content=content) for path, content in files.items()])


def _keep_rejected(payload: DapTaskPayload, round_number: int, text: str) -> Path:
    """Save a rejected model answer, so a person can see what the check refused."""
    REJECTED_DIR.mkdir(exist_ok=True)
    file = REJECTED_DIR / f"{payload.task_id}-answer{round_number + 1}.txt"
    file.write_text(text, encoding="utf-8")
    return file


def execute(payload: DapTaskPayload) -> DapTaskOutput:
    """Do one task with the local model (or the mock) and return its files.

    Raises TaskCanceled when the master cancelled the task in the meantime: the
    answer is thrown away and no file is written.
    """
    if os.getenv("LLM_MOCK", "0").strip() == "1":
        time.sleep(float(os.getenv("MOCK_DELAY_SEC", "0")))
        if cancel_requested():
            raise TaskCanceled("cancelled by the user")
        files = [GeneratedFile(path=path, content=MOCK_FILES.get(path, f"# {path}\n"))
                 for path in payload.target_files]
        return DapTaskOutput(summary=f"Mock output for: {payload.title}", files=files)
    interface = interface_for(payload)
    if payload.type == TaskType.TESTING:
        # The tests are one huge file: write them in small groups instead, each one
        # checked by running pytest, so one bad group costs a short correction.
        return _execute_testing(payload, interface)
    if payload.type == TaskType.DATABASE and payload.stage == "schema":
        return _execute_database_schema(payload)
    return _answer_loop(payload, prompts.build_messages(payload, interface=interface))


_TEST_DEF = re.compile(r"^def (?P<name>test_\w+) *\(", re.MULTILINE)
_TABLE_DEF = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)")
_RECORDS = re.compile(r"Records: (.+?)\. This task covers all of them\.")


def _records_of(text: str) -> list[str]:
    """The record names of the task description's "Records: ..." line."""
    match = _RECORDS.search(text)
    if not match:
        return []
    names = [name.strip().lower().replace(" ", "_") for name in match.group(1).split(",")]
    return [name for name in names if name][:8]


def _execute_database_schema(payload: DapTaskPayload) -> DapTaskOutput:
    """Write the schema one table per small answer instead of the whole file at once.

    A weak model often writes one broken CREATE TABLE among many; one table per
    answer keeps every answer short, and the schema check (init_db runs) stops a
    broken table before the next one is added.
    """
    records = _records_of(payload.description)
    if len(records) < 2:
        return _answer_loop(payload, prompts.build_messages(payload))
    current = ""
    prompt_tokens = completion_tokens = duration_ms = 0
    written: list[str] = []
    failed: list[str] = []
    for index, record in enumerate(records, start=1):
        if cancel_requested():
            raise TaskCanceled("cancelled by the user")
        base = (DapTaskOutput(summary="the schema written so far",
                              files=[GeneratedFile(path="backend/database.py",
                                                   content=current)])
                if current else None)
        try:
            output = _answer_loop(
                payload, prompts.build_messages(payload, schema_group=record,
                                                current_schema=current),
                base=base, label=f"table {record} ({index}/{len(records)})",
                keep_tables=current, accept_partial=True)
        except ValueError as exc:
            logger.warning("Task %s, table %s not written: %s", payload.title, record, exc)
            failed.append(record)
            continue
        current = next(f.content for f in output.files if f.path == "backend/database.py")
        written.append(record)
        prompt_tokens += output.prompt_tokens
        completion_tokens += output.completion_tokens
        duration_ms += output.duration_ms
    if not written:
        raise ValueError(f"no table was written (failed: {', '.join(failed)})")
    summary = f"{payload.title}: {len(written)} of {len(records)} tables written"
    if failed:
        summary += f" (not written: {', '.join(failed)})"
    return DapTaskOutput(summary=summary,
                         files=[GeneratedFile(path="backend/database.py", content=current)],
                         prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                         duration_ms=duration_ms)


def _execute_testing(payload: DapTaskPayload, interface: str = "") -> DapTaskOutput:
    """Write tests/test_app.py in a few small answers instead of one huge one.

    The task type and its target files do not change (the shared contract stays as
    it is): each group is checked by running the tests, only the failing group is
    corrected, and the next group starts from the file written so far.
    """
    groups = prompts.TESTING_GROUPS
    # A later testing card starts from the tests an earlier card wrote.
    current = next((file.content for file in payload.dependency_files
                    if file.path == "tests/test_app.py"), "")
    prompt_tokens = completion_tokens = duration_ms = 0
    written: list[int] = []
    failed: list[int] = []
    for index, group in enumerate(groups, start=1):
        if cancel_requested():
            raise TaskCanceled("cancelled by the user")
        base = (DapTaskOutput(summary="the tests written so far",
                              files=[GeneratedFile(path="tests/test_app.py",
                                                   content=current)])
                if current else None)
        try:
            output = _answer_loop(
                payload, prompts.build_messages(payload, testing_group=group,
                                                current_tests=current, interface=interface),
                base=base, label=f"tests group {index}/{len(groups)}", keep_tests=current,
                accept_partial=True, max_new_tests=MAX_NEW_TESTS)
        except ValueError as exc:
            logger.warning("Task %s, tests group %d/%d not written: %s",
                           payload.title, index, len(groups), exc)
            failed.append(index)
            continue
        current = next(f.content for f in output.files if f.path == "tests/test_app.py")
        written.append(index)
        prompt_tokens += output.prompt_tokens
        completion_tokens += output.completion_tokens
        duration_ms += output.duration_ms
    if not written:
        raise ValueError(f"no group of the tests was written (groups {failed} failed)")
    summary = f"{payload.title}: {len(written)} of {len(groups)} groups of tests written"
    if failed:
        summary += f" (groups {', '.join(map(str, failed))} not written)"
    return DapTaskOutput(summary=summary,
                         files=[GeneratedFile(path="tests/test_app.py", content=current)],
                         prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                         duration_ms=duration_ms)


def _answer_loop(payload: DapTaskPayload, first: list[dict],
                 base: DapTaskOutput | None = None, label: str = "",
                 keep_tests: str = "", keep_tables: str = "",
                 accept_partial: bool = False, max_new_tests: int = 0) -> DapTaskOutput:
    messages = first
    prompt_tokens = completion_tokens = duration_ms = 0
    problem = previous = ""
    repeated = False
    last_output: DapTaskOutput | None = base
    last_good: DapTaskOutput | None = None
    last_good_text = ""
    last_text = ""
    problems_seen: list[str] = []  # every rejected round's problem, for the project log
    # The last answer whose only fault is failing tests: kept when a later correction
    # breaks the file (trial 8 of 8 December: 12 of 16 tests passed, then an unusable
    # patch, and the whole group was thrown away).
    partial: tuple[DapTaskOutput, str] | None = None
    rounds = (FIX_ROUNDS_HARD if payload.type in (TaskType.DATABASE, TaskType.TESTING)
              else FIX_ROUNDS)
    if max_new_tests:  # a group of tests: see MAX_NEW_TESTS
        rounds = TEST_FIX_ROUNDS

    def settle(kept: DapTaskOutput, kept_problem: str) -> DapTaskOutput:
        """A group accepted with failing tests: drop the new ones that are wrong."""
        if max_new_tests and kept_problem.startswith(TESTS_FAIL):
            dropped = drop_failing_new_tests(kept, kept_problem, keep_tests)
            if dropped:
                kept.summary += f" ({dropped} failing new tests dropped)"
        return kept
    for round_number in range(1 + rounds):
        if cancel_requested():
            raise TaskCanceled("cancelled by the user")
        # plain text blocks; RuntimeError: model down — streamed, so the master's
        # /projects/{id}/live endpoint shows the model writing live (Sprint 4).
        # A task the master sends again (previous_errors) starts with more variety:
        # at the usual temperature the model gives the very same first answer that
        # failed before (test of 8 December: three tries, three identical answers).
        varied = repeated or (round_number == 0 and bool(payload.previous_errors))
        options = {"temperature": REPEAT_TEMPERATURE} if varied else {}
        answer = chat(messages, json_mode=False, **options,
                      on_chunk=_live_report(round_number, payload.type.value))
        prompt_tokens += answer.prompt_tokens
        completion_tokens += answer.completion_tokens
        duration_ms += answer.duration_ms
        logger.info("Task %s%s, answer %d: %d prompt + %d completion tokens, %.0f s",
                    payload.title, f" ({label})" if label else "", round_number + 1,
                    answer.prompt_tokens, answer.completion_tokens, answer.duration_ms / 1000)
        output = None
        patched = False
        format_hint = PATCH_FORMAT
        try:
            if _looping(answer.text):
                raise ValueError(LOOPING)
            # A correction may patch the last answer instead of writing the files again;
            # when that answer was cut off, its written part is still a usable base.
            # A broken correction never replaces the last good file: the next patch
            # starts from what really worked.
            base = last_good or last_output
            if round_number and base is None and last_text:
                base = _salvage_answer(last_text)
            # A full FILE answer wins over a patch: the model chose to rewrite.
            if round_number and base and not _FILE_BLOCK.search(answer.text):
                output = _read_patches(answer.text, base)
                patched = output is not None
            if output is None:
                output = _read_answer(answer.text, payload)
            repair_known_mistakes(output)
            if max_new_tests:
                cap_new_tests(output, keep_tests, max_new_tests)
            check_output(payload, output)
            if keep_tests:
                for file in output.files:
                    if file.path == "tests/test_app.py":
                        gone = [name for name in _TEST_DEF.findall(keep_tests)
                                if name not in set(_TEST_DEF.findall(file.content))]
                        if gone:
                            raise ValueError(
                                "these tests were in the file and are gone: "
                                + ", ".join(gone) + ". Keep every test of the file so far "
                                "and only add the tests of this group")
            if keep_tables:
                for file in output.files:
                    if file.path == "backend/database.py":
                        gone = [name for name in _TABLE_DEF.findall(keep_tables)
                                if name not in set(_TABLE_DEF.findall(file.content))]
                        if gone:
                            raise ValueError(
                                "these tables were in the file and are gone: "
                                + ", ".join(gone) + ". Keep every table written so far "
                                "and only add the new one")
            last_good = output
            # After a patch the model must see the files as they are now, not its
            # patch: otherwise it copies the patch's old SEARCH lines into the next
            # patch, which no longer match (test of 8 December, answer 3).
            last_good_text = _as_answer(output) if patched else answer.text
            if cancel_requested():
                raise TaskCanceled("cancelled by the user")
            problem = verify(payload, output) or ""
        except (ValueError, json.JSONDecodeError) as exc:
            problem = str(exc)
            if ("SEARCH lines were not found" in problem or "no <<<<<<< SEARCH" in problem
                    or problem == LOOPING or "SEARCH lines are found" in problem
                    or "your PATCH changes nothing" in problem
                    # Trial 9 of 9 December: twice a SEARCH part with the whole page
                    # under it and no ======= line.
                    or "has no ======= line" in problem):
                # The model cannot copy its own lines: ask for the whole file next time.
                format_hint = WHOLE_FILE_FORMAT
            # One FILE block whose only fault is the missing closing marker: keep it and
            # let verify() judge the content, instead of paying a whole new answer.
            salvaged = _salvage_answer(answer.text) if "no '=== END FILE ==='" in problem else None
            if salvaged is not None and len(salvaged.files) == 1:
                output = salvaged
                output.summary = (f"{payload.title}: the cut-off answer was kept after the "
                                  "checks")
                try:
                    repair_known_mistakes(output)
                    check_output(payload, output)
                    problem = verify(payload, output) or ""
                except ValueError as inner:
                    problem = str(inner)
        if output is not None:
            last_output = output
            if problem.startswith(TESTS_FAIL):
                partial = (output, problem)
        last_text = answer.text
        last_round = round_number == rounds
        if not problem or (problem.startswith(TESTS_FAIL)
                           and (last_round or app_fault(problem))):
            output.prompt_tokens, output.completion_tokens = prompt_tokens, completion_tokens
            output.duration_ms = duration_ms
            if round_number:
                output.summary += f" (corrected {round_number}x)"
            if problems_seen:
                detail = " | ".join(p.replace("\n", " ") for p in problems_seen)
                output.summary += f"\nCorrections: {detail[:2000]}"
            if problem:
                output.summary += f" (tests: {problem.splitlines()[0][len(TESTS_FAIL) + 2:]})"
            return settle(output, problem)
        problems_seen.append(problem)
        logger.warning("Task %s, answer %d: %s (answer kept in %s)", payload.title,
                       round_number + 1, problem, _keep_rejected(payload, round_number, answer.text))
        repeated = answer.text.strip() == previous
        previous = answer.text.strip()
        if (repeated or "looks up element ids that the page does not have" in problem
                or "the page body is still empty" in problem):
            # The same patch again will not apply better, and missing elements mean a
            # page without its body (trials 5 and 9): ask for the whole file.
            format_hint = WHOLE_FILE_FORMAT
        cause = hint(problem) or name_hint(problem, payload)
        same = ("\nYour answer was exactly the same as your previous one, so the problem is "
                "still there: change the failing line." if repeated else "")
        # Only the last good answer goes back, so the conversation does not grow and a
        # broken correction is not repeated: the model sees its last working file.
        messages = [*first, {"role": "assistant", "content": last_good_text or answer.text}, {
            "role": "user",
            "content": f"Your files have this problem:\n{problem}\n"
                       f"{cause + chr(10) if cause else ''}{same}\n"
                       f"You may change only {', '.join(payload.target_files)}. "
                       f"{format_hint}",
        }]
    if partial is not None and not problem.startswith(TESTS_FAIL):
        kept, kept_problem = partial
        kept.prompt_tokens, kept.completion_tokens = prompt_tokens, completion_tokens
        kept.duration_ms = duration_ms
        kept.summary += (f" (an earlier answer kept: "
                         f"{kept_problem.splitlines()[0][len(TESTS_FAIL) + 2:]})")
        return settle(kept, kept_problem)
    if accept_partial and last_good is not None and problem.startswith(TESTS_FAIL):
        # Only a failing test is kept (it states a requirement the app may break):
        # a file that does not run is never accepted.
        last_good.prompt_tokens, last_good.completion_tokens = prompt_tokens, completion_tokens
        last_good.duration_ms = duration_ms
        first_line = problem.splitlines()[0] if problem else "no answer"
        last_good.summary += f" (kept after {rounds} corrections: {first_line[:120]})"
        return settle(last_good, problem)
    earlier = " | ".join(p.replace("\n", " ") for p in problems_seen[:-1])
    raise ValueError(f"still wrong after {rounds} corrections: {problem}"
                     + (f" Earlier problems: {earlier[:1500]}" if earlier else ""))


# ------------------------------------------------------------ the queue of A2A tasks


class Executor:
    """In-memory A2A task store plus one thread that runs the tasks in order."""

    def __init__(self, run: Callable[[DapTaskPayload], DapTaskOutput] = execute):
        self._run = run
        self._tasks: dict[str, A2ATask] = {}
        self._payloads: dict[str, DapTaskPayload] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[str] = queue.Queue()
        self._current: str | None = None
        self._canceled: set[str] = set()  # A2A CancelTask: stop at the next check
        threading.Thread(target=self._loop, name="executor", daemon=True).start()

    def submit(self, payload: DapTaskPayload, context_id: str | None) -> A2ATask:
        """Store a new task as SUBMITTED and queue it; returns at once."""
        task = A2ATask(
            id=str(uuid.uuid4()),
            context_id=context_id,
            status=TaskStatusA2A(state=A2ATaskState.SUBMITTED, timestamp=_now()),
        )
        with self._lock:
            self._tasks[task.id] = task
            self._payloads[task.id] = payload
        self._queue.put(task.id)
        logger.info("Queued task %s (%s: %s)", task.id, payload.type.value, payload.title)
        return task.model_copy(deep=True)

    def get(self, task_id: str) -> A2ATask | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return task.model_copy(deep=True) if task else None

    def cancel(self, task_id: str) -> bool:
        """A2A CancelTask: the task stops at its next check; True when it was open.

        A task that is still queued never starts. A task the model is working on
        stops at its next round (the running model call itself finishes; its
        answer is thrown away). A finished task cannot be cancelled.
        """
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.status.state in (
                    A2ATaskState.COMPLETED, A2ATaskState.FAILED, A2ATaskState.CANCELED):
                return False
            self._canceled.add(task_id)
        if self._current == task_id:
            _stop_event.set()
        return True

    def status(self) -> tuple[AgentStatus, str | None]:
        """For the heartbeat: busy with the master's task id while work is waiting."""
        with self._lock:
            if self._current is not None:
                return AgentStatus.BUSY, self._payloads[self._current].task_id
        if not self._queue.empty():
            return AgentStatus.BUSY, None
        return AgentStatus.IDLE, None

    def _set(self, task_id: str, state: A2ATaskState, *, error: str | None = None,
             output: DapTaskOutput | None = None) -> None:
        with self._lock:
            task = self._tasks[task_id]
            message = None
            if error is not None:
                message = Message(message_id=str(uuid.uuid4()), role="ROLE_AGENT",
                                  parts=[Part(text=error)])
            task.status = TaskStatusA2A(state=state, message=message, timestamp=_now())
            if output is not None:
                task.artifacts = [Artifact(
                    artifact_id=str(uuid.uuid4()), name="result",
                    parts=[Part(data=output.model_dump(mode="json"),
                                media_type="application/json")],
                )]

    def _loop(self) -> None:
        while True:
            task_id = self._queue.get()
            payload = self._payloads[task_id]
            if task_id in self._canceled:  # cancelled while it was still queued
                self._set(task_id, A2ATaskState.CANCELED, error="cancelled by the user")
                continue
            with self._lock:
                self._current = task_id
            _stop_event.clear()
            _live_start(task_id, payload.type.value)
            self._set(task_id, A2ATaskState.WORKING)
            logger.info("Working on %s (%s)", task_id, payload.title)
            start = time.perf_counter()
            try:
                output = self._run(payload)
                if task_id in self._canceled:  # cancelled while the model worked
                    raise TaskCanceled("cancelled by the user")
                check_output(payload, output)
                if not output.duration_ms:
                    output.duration_ms = int((time.perf_counter() - start) * 1000)
                self._set(task_id, A2ATaskState.COMPLETED, output=output)
                logger.info("Completed %s: %s", task_id, output.summary)
            except TaskCanceled:
                self._set(task_id, A2ATaskState.CANCELED, error="cancelled by the user")
                logger.info("Cancelled %s", task_id)
            except Exception as exc:  # the model, the JSON or the files: report, never crash
                self._set(task_id, A2ATaskState.FAILED, error=f"{type(exc).__name__}: {exc}")
                logger.error("Task %s failed: %s", task_id, exc)
            finally:
                with self._lock:
                    self._current = None
                _live_end()
                _stop_event.clear()
                self._canceled.discard(task_id)


# ------------------------------------------- LLM_MOCK=1: a small app that really runs
# One working "items" application. Phase 5 checks that these files, written into
# the template, start with `uvicorn backend.main:app` and answer on /api/items.

MOCK_FILES: dict[str, str] = {
    "backend/database.py": '''"""SQLite storage (mock output): one table of items."""

from backend.db import connect, execute, fetch_all, fetch_one


def init_db() -> None:
    with connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
        )


def list_items(search: str | None = None) -> list[dict]:
    return fetch_all("SELECT id, name FROM items WHERE name LIKE ? ORDER BY id",
                     (f"%{search or ''}%",))


def get_item(item_id: int) -> dict | None:
    return fetch_one("SELECT id, name FROM items WHERE id = ?", (item_id,))


def add_item(name: str) -> dict:
    return get_item(execute("INSERT INTO items (name) VALUES (?)", (name,)))


def update_item(item_id: int, name: str) -> dict | None:
    execute("UPDATE items SET name = ? WHERE id = ?", (name, item_id))
    return get_item(item_id)


def delete_item(item_id: int) -> bool:
    return execute("DELETE FROM items WHERE id = ?", (item_id,)) > 0
''',
    "backend/main.py": '''"""FastAPI routes (mock output). Run from the app folder: uvicorn backend.main:app"""

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend import database

app = FastAPI(title="Generated app")
database.init_db()


class ItemIn(BaseModel):
    name: str


def found(record):
    if not record:
        raise HTTPException(status_code=404, detail="Item not found")
    return record


@app.get("/api/items")
def list_items(search: str | None = None) -> list[dict]:
    return database.list_items(search)


@app.get("/api/items/{item_id}")
def get_item(item_id: int) -> dict:
    return found(database.get_item(item_id))


@app.post("/api/items", status_code=201)
def add_item(item: ItemIn) -> dict:
    return database.add_item(item.name)


@app.put("/api/items/{item_id}")
def update_item(item_id: int, item: ItemIn) -> dict:
    return found(database.update_item(item_id, item.name))


@app.delete("/api/items/{item_id}", status_code=204)
def delete_item(item_id: int) -> None:
    found(database.delete_item(item_id))


@app.get("/api/stats")
def stats() -> dict:
    return {"items": len(database.list_items())}


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True))
''',
    "frontend/index.html": '''<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Generated app</title></head>
<body>
  <h1>Items</h1>
  <form id="add"><input id="name" placeholder="Name" required> <button>Add</button></form>
  <ul id="items"></ul>
  <script>
    // Mock output: lists the items and adds new ones through the /api routes.
    async function load() {
      const items = await (await fetch("/api/items")).json();
      document.getElementById("items").innerHTML = items.map((i) => `<li>${i.name}</li>`).join("");
    }

    document.getElementById("add").addEventListener("submit", async (event) => {
      event.preventDefault();
      const name = document.getElementById("name");
      await fetch("/api/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name.value }),
      });
      name.value = "";
      load();
    });

    load();
  </script>
</body>
</html>
''',
    "tests/test_app.py": '''"""Tests of the generated backend (mock output). Run from the app folder: python -m pytest"""

from fastapi.testclient import TestClient

from backend.main import app  # tests/conftest.py has already pointed it at a test database

client = TestClient(app)


def test_add_and_list_items():
    created = client.post("/api/items", json={"name": "First"})
    assert created.status_code == 201
    assert any(item["name"] == "First" for item in client.get("/api/items").json())
''',
}
