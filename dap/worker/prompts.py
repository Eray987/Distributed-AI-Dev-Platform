"""Prompts the worker sends to its local model, one per task type.

Owner: Eray - Sprint 3.

The model gets the requirement, its task, the template file(s) it must fill
(templates/webapp/ in this repository), the files of the tasks it depends on,
and the exact answer format, plain text blocks instead of JSON, so the code is
written as it is saved (small models break code they must escape inside JSON):

    SUMMARY: one sentence
    === FILE: backend/database.py ===
    ...the whole file...
    === END FILE ===

The prompts are written for any requirement: the records, fields and rules come
from the requirement and the task description, never from here.
"""

import json
from pathlib import Path

from dap.shared.enums import TaskType
from dap.shared.schemas import DapTaskPayload

TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "webapp"

# What each task type is about; the template files carry the exact names and rules.
GUIDE: dict[TaskType, str] = {
    TaskType.DATABASE: (
        "Write the SQLite storage in Python (sqlite3 through the helpers of backend/db.py). "
        "Find every kind of record in the requirement (its nouns: people, things, events) "
        "with its fields and links; create one table per kind with sensible constraints "
        "and sample data; write all five list_/get_/add_/update_/delete_ functions for "
        "EVERY table, plus one function per business rule or action of the requirement. "
        "Write each list_<things> with the ready helper search_rows(\"<things>\", "
        "[<text columns>], search) of backend/db.py instead of building its SQL (add "
        "order=\"<column>\" when the requirement names the order of a list): "
        "searching a stored value finds it, a search that matches nothing answers an "
        "empty list. Write each add_<thing>, after the checks of its rules, as return "
        "insert_row(\"<things>\", {\"<field>\": <field>, ...}) and each update_<thing> as "
        "return update_row(\"<things>\", <thing>_id, {\"<field>\": <field>, ...}) instead "
        "of building their INSERT and UPDATE SQL. Every field the BUILD CONTRACT of "
        "your task lists for a table is a column of that table, with exactly that name."
    ),
    TaskType.BACKEND: (
        "Write the FastAPI routes under /api for every table of backend/database.py: list "
        "with search, get, create, update, delete, one route per action of the requirement "
        "and GET /api/stats. Pass the ?search= query parameter of the list routes on to the "
        "list function (def list_<things>(search: str | None = None)). Validate input with "
        "pydantic Field limits — unless the requirement defines its own validation "
        "answers (status codes, error body shape and messages), which win exactly: "
        "then validate in the database functions with ValueError instead, quote the "
        "requirement's messages verbatim, and answer its defined statuses yourself "
        "(for example 409 for a duplicate). Declare fixed routes (like /recent) "
        "before /{id} routes. Answer lists in the exact shape and sorted order the "
        "requirement defines, and include every field its record defines. Every "
        "endpoint of the BUILD CONTRACT in your task exists in backend/main.py with "
        "exactly the answer shape it states. "
        "Every CHECK constraint or allowed value of database.py (for "
        "example CHECK (status IN ('open', 'paid'))) must also be validated in the pydantic "
        "model (Literal[...] or the same values), so a bad value answers 400, never a 500. "
        "Add a limit only where the requirement or database.py states it: no pattern or "
        "format of your own for phone numbers, codes or names (a made-up format refuses "
        "the values real users type). "
        "Call only functions that backend/database.py really defines, with their exact "
        "parameters."
    ),
    TaskType.FRONTEND: (
        "The requirement's own pages, headings, labels, link texts and messages win "
        "over the template layout below: build exactly the pages it defines, with "
        "those texts verbatim, its result counts and its empty-result text, and only "
        "the controls it asks for (no dashboard, statistics or Edit/Delete buttons "
        "unless the requirement asks for them); when it defines separate pages, make "
        "each one a section of the one file, reached from the shared navigation, "
        "with the first page it names shown at /. "
        "Write a clear, modern one-page interface in plain HTML and JavaScript (no build "
        "step, no framework), on the template's layout: a sidebar with the sections, a "
        "page head, a dashboard with the counts (the most important metric first with "
        "class=\"stat wide\"), then one panel per record type with its search box beside "
        "its title, a table with Edit and Delete buttons, and a form to add and "
        "edit, plus buttons for the actions of the requirement. Use the ready CSS classes "
        "and the helpers of lib.js (renderTable colors status badges on its own and "
        "showSkeleton shimmers while the first load runs); for every list answer pass "
        "apiList(data) to renderTable, which accepts a bare list and an envelope "
        "alike, and give renderTable the div id as a string, for example "
        "renderTable('list-books', apiList(data), columns); wire every search box with "
        "wireSearch(...) so it calls "
        "the list route with ?search=...; call only the /api routes of backend/main.py."
    ),
    TaskType.TESTING: (
        "Write pytest tests with the ready TestClient. The master already tries list, "
        "create, get, update and delete of every record itself, so test what only the "
        "requirement says: one short create-and-list test per record type, then one test "
        "per business rule and per action of the requirement. Assert the status "
        "codes, body shapes and messages the requirement defines (for example 400 "
        "for invalid input, 409 for a duplicate, {\"error\": ...} bodies); when the "
        "backend answers differently the test must fail — never adapt a test to a "
        "wrong backend answer. "
        "Refused input answers 400 (a rule of database.py) or 422 (a Field limit of the "
        "request model): assert response.status_code in (400, 422). "
        "Keep it small: at most 10 tests, each short (a few asserts, no long setup). "
        "Use only the routes and fields that backend/main.py really has. When a test "
        "needs an existing record, create it with values that satisfy the rules, and "
        "never read ['id'] of an answer that may be a 400: check the status first (or "
        "pytest.skip when the setup is refused). Every test starts with a fresh database "
        "holding only the sample records of init_db(): a unique value (a number, a code, "
        "an e-mail) must be one the sample data does not use (for example 900000001), "
        "and a test uses the id of the record it created, never a guessed one."
    ),
    TaskType.REVISION: (
        "The application is already built and works. A follow-up request from the user "
        "asks for a change on top of it. Change as little as possible: keep every table, "
        "function name, route, element id and test the other agents wrote, unless the "
        "request itself asks to change them, and make the requested change work with "
        "them. Write ONLY the files the request actually changes, complete with the "
        "change; the files you do not write stay as they are."
    ),
}

# The testing task is written in three small answers instead of one huge one: a
# local model completes each answer, and each group is checked by running pytest,
# so a failure costs one short correction, not the whole test file.
TESTING_GROUPS = (
    "the records: one short create-and-list test per record type (at most 4 tests)",
    "the actions: one test per action of the requirement, such as loan, return or "
    "reserve (at most 3 tests)",
    "the rules and counts: one test per business rule (assert the status, body "
    "shape and message the requirement defines) and "
    "one for GET /api/stats when the requirement has counts (at most 3 tests)",
)

FILE_START = "=== FILE: {path} ==="
FILE_END = "=== END FILE ==="

ANSWER_FORMAT_HEAD = (
    "Answer in exactly this format, with nothing before or after it:\n"
    "SUMMARY: one sentence about what you wrote\n"
    f"{FILE_START.format(path='<one of the allowed paths>')}\n"
    "<the whole file, exactly as it is saved>\n"
    f"{FILE_END}"
)
ANSWER_FORMAT = f"{ANSWER_FORMAT_HEAD}\nWrite one FILE block for every allowed path."


def template_text(path: str) -> str:
    """The template of one target file, or an empty string when there is none."""
    file = TEMPLATE_DIR / path
    return file.read_text(encoding="utf-8") if file.is_file() else ""


def build_messages(payload: DapTaskPayload, testing_group: str = "",
                   current_tests: str = "", schema_group: str = "",
                   current_schema: str = "", interface: str = "") -> list[dict]:
    """The messages of one task; a testing task is asked for one group at a time.

    testing_group names the group to add, and current_tests is the file written by
    the earlier groups: the answer is the whole file, old tests kept, new ones added.
    schema_group and current_schema do the same for one table of backend/database.py.
    interface is the sheet of the layers below (executor.interface_for): the tables
    and functions of database.py, or the routes of main.py with their real answers.
    With the API sheet the page does not get the backend files: the sheet says all
    the page needs, in a fraction of the prompt.
    """
    allowed = ", ".join(payload.target_files)
    # A revision task starts from the files the agents already wrote, not from the
    # template: the templates would only tempt the model to start over.
    revision = payload.type == TaskType.REVISION
    answer_format = (
        "Write one FILE block for each file you change, at least one."
        if revision else
        "Write one FILE block for every allowed path."
    )
    system = (
        f"You are the {payload.type.value} developer in a team of AI agents that builds "
        "one web application together. Each agent writes only its own files.\n"
        f"{GUIDE.get(payload.type, 'Write the files of your task.')}\n"
        f"You may write only these files: {allowed}.\n"
        + ("The task description carries the follow-up request: apply exactly that "
           "change, and keep the rest of the application as it is.\n"
           if revision else
           "The task description is a short summary: your files must cover every record, "
           "field, rule and action of the whole requirement for your part. Write every "
           "one of your files completely.\n")
        + "Rules for the files:\n"
        + ("- Start from the current files below: change only what the request needs "
           "and keep the rest exactly as it is. Do not rewrite a file that the request "
           "does not touch.\n"
           if revision else
           "- Start from the template: keep its import lines, the parts it marks as ready or "
           "required (for example the last line of backend/main.py), and follow its comments.\n")
        + "- Use exactly the function names, routes, fields and element ids of the files you "
        "get from the other agents; do not invent other names.\n"
        "- When the task description carries a BUILD CONTRACT, it is binding: exactly "
        "its table names, field names, endpoints and answer shapes, in every file. "
        "Where the template suggests another shape, the contract and the requirement "
        "win.\n"
        "- Write complete, working, modern code for the whole requirement: no placeholders, "
        "no TODO, no example code left over.\n"
        "- Inside a FILE block write plain source code: no Markdown, no ``` fences, no "
        "JSON, no escaping.\n"
        "- Do not explain and do not plan in text: answer at once with the SUMMARY line "
        "and the FILE blocks.\n"
        f"{ANSWER_FORMAT_HEAD}\n{answer_format}"
    )
    if testing_group:
        system += (
            "\nThis answer is one group of the tests. tests/test_app.py may already have "
            "tests from earlier groups: keep every one of them exactly as it is and add "
            "only the tests of this group. Answer with the whole tests/test_app.py (old "
            "and new tests), not only the new ones.")
    if schema_group:
        system += (
            "\nThis answer is one table of backend/database.py. The file already has the "
            "other tables: keep every one of them exactly as it is, and add only the "
            "table of this step (with its sample data). A link to a table that is not "
            "in the file yet stays empty (None) in the sample rows. Answer with the "
            "whole backend/database.py, not only the new part.")
    parts = [
        f"Requirement of the application:\n{payload.requirement_text.strip()}",
        f"Your task: {payload.title}\n{payload.description}",
    ]
    for path in payload.target_files:
        template = ("" if revision or (testing_group and current_tests)
                    or (schema_group and current_schema) else template_text(path))
        if template:
            parts.append(f"Template of {path} (fill it in):\n{template}")
    summarized = bool(interface) and payload.type == TaskType.FRONTEND
    for file in payload.dependency_files:
        if summarized and file.path.startswith("backend/"):
            continue  # the API sheet below says what the page needs of the backend
        parts.append(f"Already written by another agent, {file.path}:\n{file.content}")
    if interface:
        parts.append(interface)
    if payload.repo_map and not summarized:
        parts.append(f"Map of the project so far (the names you may call):\n{payload.repo_map}")
    if payload.previous_errors:
        parts.append("Earlier attempts of this task failed with (do not repeat them):\n"
                     + "\n".join(f"- {error}" for error in payload.previous_errors))
    if testing_group:
        parts.append(f"Group of tests to write now: {testing_group}.")
        if current_tests:
            parts.append("tests/test_app.py so far (keep every test in it):\n" + current_tests)
    if schema_group:
        parts.append(f"Table to add now: {schema_group} (with its columns, keys, checks "
                     "and a few sample rows).")
        if current_schema:
            parts.append("backend/database.py so far (keep every table in it):\n"
                         + current_schema)
    parts.append(f"Allowed paths: {json.dumps(payload.target_files)}")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(parts)},
    ]
