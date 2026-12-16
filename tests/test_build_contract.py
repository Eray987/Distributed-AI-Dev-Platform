"""The build contract: names and shapes the planner fixes once, for every agent.

plan.normalize_brief keeps the special endpoints and the error format;
plan.contract_text renders them with the records and their fields; the
decomposer appends that text to every card; the executor reads it back from
the task description and refuses a schema or routes that drop a contract
field / endpoint (check_contract_fields, check_contract_endpoints).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dap.master.core import decomposer, plan
from dap.shared.enums import TaskType
from dap.shared.schemas import LLMResponse, TaskCreate
from dap.worker import executor, prompts

BRIEF = {
    "goal": "A library",
    "records": [{"name": "books", "fields": ["title", "author"]}],
    "endpoints": [
        {"method": "get", "path": "/api/books/recent",
         "response": '{"count": 3, "books": [...]}'},
        {"method": "DELETE", "path": "/api/books/{id}/borrow", "response": "the loan"},
        {"method": "FETCH", "path": "/api/nope", "response": "bad method"},
        {"method": "GET", "path": "no-slash", "response": "bad path"},
    ],
    "error_format": '{"error": "<message>"} with 400 invalid, 409 duplicate',
}


# --- the brief ---------------------------------------------------------------

def test_normalize_keeps_only_well_formed_endpoints():
    brief = plan.normalize_brief(BRIEF)
    assert brief["endpoints"] == [
        {"method": "GET", "path": "/api/books/recent",
         "response": '{"count": 3, "books": [...]}'},
        {"method": "DELETE", "path": "/api/books/{id}/borrow", "response": "the loan"},
    ]
    assert brief["error_format"] == '{"error": "<message>"} with 400 invalid, 409 duplicate'


def test_no_contract_without_records_endpoints_or_errors():
    assert plan.contract_text(plan.EMPTY_BRIEF) == ""
    assert plan.contract_text(plan.normalize_brief({"goal": "x"})) == ""


def test_contract_text_lists_fields_endpoints_and_errors():
    text = plan.contract_text(plan.normalize_brief(BRIEF))
    assert "BUILD CONTRACT" in text
    assert "- books: title, author" in text
    assert '- GET /api/books/recent -> {"count": 3, "books": [...]}' in text
    assert '- Errors: {"error": "<message>"} with 400 invalid, 409 duplicate' in text


def test_brief_text_carries_endpoints_and_errors_to_the_decomposer():
    text = plan.brief_text(plan.normalize_brief(BRIEF))
    assert "Endpoints: GET /api/books/recent" in text
    assert 'Errors: {"error": "<message>"}' in text


# --- every card carries it ---------------------------------------------------

def _card(kind: TaskType) -> TaskCreate:
    return TaskCreate(id=f"id-{kind.value}", title=kind.value,
                      description="Do the thing.", type=kind)


def test_with_contract_appends_it_to_every_card():
    brief = plan.normalize_brief(BRIEF)
    cards = decomposer._with_contract([_card(t) for t in TaskType
                                       if t.value in ("database", "backend",
                                                      "frontend", "testing")], brief)
    assert cards and all("BUILD CONTRACT" in c.description and "author" in c.description
                         for c in cards)


def test_with_contract_leaves_descriptions_alone_without_a_brief():
    cards = [_card(TaskType.DATABASE)]
    assert decomposer._with_contract(cards, plan.EMPTY_BRIEF) == cards


def test_planned_cards_carry_the_contract_end_to_end(monkeypatch):
    brief = plan.normalize_brief(BRIEF)
    monkeypatch.setattr(plan, "reflect", lambda requirement: brief)
    answer = {"records": ["books"], "tasks": [
        {"key": "T1", "title": "Schema", "description": "tables", "type": "database",
         "depends_on": []},
        {"key": "T2", "title": "Routes", "description": "routes", "type": "backend",
         "depends_on": ["T1"]},
        {"key": "T3", "title": "Page", "description": "page", "type": "frontend",
         "depends_on": ["T2"]},
        {"key": "T4", "title": "Tests", "description": "tests", "type": "testing",
         "depends_on": ["T2", "T3"]},
    ]}
    monkeypatch.setattr(decomposer, "chat",
                        lambda *a, **k: LLMResponse(text=json.dumps(answer), prompt_tokens=0,
                                                    completion_tokens=0, duration_ms=0))
    cards = decomposer.decompose("A library app.")
    assert cards and all("BUILD CONTRACT" in c.description for c in cards)
    assert all("/api/books/recent" in c.description for c in cards)


# --- the executor reads it back and enforces it ------------------------------

def test_contract_round_trips_through_a_description():
    description = "Write the file." + plan.contract_text(plan.normalize_brief(BRIEF))
    contract = executor.contract_from_description(description)
    assert contract["records"] == {"books": ["title", "author"]}
    assert contract["endpoints"] == [("GET", "/api/books/recent"),
                                     ("DELETE", "/api/books/{id}/borrow")]
    assert contract["error_format"].startswith('{"error"')


def test_no_contract_in_a_plain_description():
    contract = executor.contract_from_description("Just write the file.")
    assert contract == {"records": {}, "endpoints": [], "error_format": ""}


def test_a_missing_contract_field_is_refused():
    source = ('CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY, '
              'title TEXT NOT NULL, created_at TEXT)')
    tables = executor.contract_tables(source)
    contract = {"records": {"books": ["title", "author"]}, "endpoints": [], "error_format": ""}
    problem = executor.check_contract_fields(contract, tables, require_tables=True)
    assert problem and "author" in problem and "books" in problem


def test_a_complete_schema_passes_and_concatenated_sql_is_read():
    source = ('"CREATE TABLE IF NOT EXISTS books (" +\n'
              '    "id INTEGER PRIMARY KEY, title TEXT, author TEXT, created_at TEXT)"')
    tables = executor.contract_tables(source)
    assert {"title", "author"} <= tables["books"]
    contract = {"records": {"books": ["title", "author"]}, "endpoints": [], "error_format": ""}
    assert executor.check_contract_fields(contract, tables, require_tables=True) is None


def test_an_unreadable_table_is_skipped_and_a_missing_one_flagged_only_at_the_end():
    # Typeless columns: the parser sees no typed column and must not guess.
    tables = executor.contract_tables("CREATE TABLE IF NOT EXISTS books (title, author)")
    contract = {"records": {"books": ["title", "author"]}, "endpoints": [], "error_format": ""}
    assert executor.check_contract_fields(contract, tables, require_tables=True) is None
    assert executor.check_contract_fields(contract, {}, require_tables=False) is None
    problem = executor.check_contract_fields(contract, {}, require_tables=True)
    assert problem and "books" in problem


def test_contract_endpoints_must_exist_with_any_parameter_name():
    contract = {"records": {}, "error_format": "",
                "endpoints": [("GET", "/api/books/recent"),
                              ("POST", "/api/books/{id}/borrow"),
                              ("DELETE", "/api/books/{id}/borrow")]}
    routes = [("get", "/api/books/recent"), ("post", "/api/books/{book_id}/borrow")]
    problem = executor.check_contract_endpoints(contract, routes)
    assert problem and "DELETE /api/books/{id}/borrow" in problem
    assert "recent" not in problem and "POST" not in problem
    assert executor.check_contract_endpoints(contract, routes + [
        ("delete", "/api/books/{book_id}/borrow")]) is None


def test_contract_endpoint_query_string_matches_the_plain_route():
    # The contract may write GET /api/books?search=<text> while the route is
    # the plain GET /api/books with a query parameter (trial: the checker
    # rejected a correct backend for the '?search=' suffix alone).
    contract = {"records": {}, "error_format": "",
                "endpoints": [("GET", "/api/books?search=<text>")]}
    assert executor.check_contract_endpoints(contract, [("get", "/api/books")]) is None


# --- the page must read list answers as they really are ----------------------

_SHEET_BARE_LIST = {"routes": [
    {"method": "GET", "path": "/api/books", "body": [],
     "answer": {"list": True, "keys": ["id", "title", "created_at"]}}]}


def _page(script: str) -> str:
    return ('<html><body><div id="list-books"></div>'
            f'<script>{script}</script></body></html>')


def test_an_envelope_key_read_off_a_bare_list_is_refused():
    page = _page('api("/api/books").then((data) => renderTable("list-books", data.books, cols));')
    problem = executor.check_page_against_api(page, _SHEET_BARE_LIST)
    assert problem and "data.books" in problem and "apiList(data)" in problem


def test_api_list_and_the_bare_list_itself_are_accepted():
    wrapped = _page('api("/api/books").then((data) => '
                    'renderTable("list-books", apiList(data), cols));')
    bare = _page('api("/api/books").then((data) => renderTable("list-books", data, cols));')
    assert executor.check_page_against_api(wrapped, _SHEET_BARE_LIST) is None
    assert executor.check_page_against_api(bare, _SHEET_BARE_LIST) is None


# --- the prompts and the page helpers ----------------------------------------

def test_the_guides_make_the_contract_binding():
    assert "BUILD CONTRACT" in prompts.GUIDE[TaskType.DATABASE]
    assert "BUILD CONTRACT" in prompts.GUIDE[TaskType.BACKEND]
    assert "apiList(data)" in prompts.GUIDE[TaskType.FRONTEND]


def test_lib_js_unwraps_lists_and_accepts_ids_or_elements():
    lib = (Path(__file__).parent.parent / "templates" / "webapp" / "frontend" / "lib.js")
    text = lib.read_text(encoding="utf-8")
    assert "function apiList(data)" in text
    assert "rows = apiList(rows)" in text          # renderTable tolerates envelopes
    assert "_targetOf(elementId)" in text          # id string or the element itself
    node = shutil.which("node")
    if node:
        result = subprocess.run([node, "--check", str(lib)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
