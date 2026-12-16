"""The sheets of the finished layers and the checks between the layers.

read_sheet runs the mock application of the worker; no model is called.
"""

from pathlib import Path

from dap.shared.schemas import DapTaskPayload, GeneratedFile
from dap.worker import executor, prompts
from dap.worker.executor import MOCK_FILES


def payload(kind, targets, deps):
    return DapTaskPayload(
        task_id="t", project_id="p", type=kind, title=f"{kind} task", description="d",
        requirement_text="A small app with items.", target_files=list(targets),
        dependency_files=[GeneratedFile(path=p, content=MOCK_FILES[p]) for p in deps])


def mock_sheet(tmp_path: Path) -> dict:
    executor._fill(tmp_path, [GeneratedFile(path=p, content=MOCK_FILES[p])
                              for p in ("backend/database.py", "backend/main.py")])
    return executor.read_sheet(tmp_path)


def test_the_sheet_reads_tables_functions_and_routes_from_the_running_app(tmp_path):
    sheet = mock_sheet(tmp_path)
    database = executor.database_sheet(sheet)
    assert "items: id INTEGER key, name TEXT required" in database
    assert "database.add_item(name: str) -> dict" in database
    # the mock has no sample rows: an empty list says so instead of inventing fields
    assert "database.list_items(search: str | None = None) -> list[dict]  answers a list " \
           "(empty in the sample data)" in database
    api = executor.api_sheet(sheet)
    assert "GET /api/items?search=  -> 200 a list (empty in the sample data)" in api
    assert "POST /api/items  body {name: string (required)}  -> 201" in api
    assert "DELETE /api/items/{item_id}  -> 204" in api
    assert "GET /api/stats  -> 200 {items}" in api


def test_a_backend_card_gets_the_database_sheet_and_a_page_the_api_sheet():
    backend = executor.interface_for(payload("backend", ["backend/main.py"],
                                             ["backend/database.py"]))
    assert backend.startswith("Tables of backend/database.py")
    page = executor.interface_for(payload("frontend", ["frontend/index.html"],
                                          ["backend/database.py", "backend/main.py"]))
    assert page.startswith("The API of backend/main.py")
    # the schema card builds on nothing; a revision has the files themselves
    assert executor.interface_for(payload("database", ["backend/database.py"], [])) == ""
    assert executor.interface_for(payload(
        "revision", ["backend/main.py", "backend/database.py"],
        ["backend/database.py", "backend/main.py"])) == ""


def test_with_the_api_sheet_the_page_prompt_leaves_out_the_backend_files():
    task = payload("frontend", ["frontend/index.html"], ["backend/database.py", "backend/main.py"])
    task.repo_map = "backend/main.py:\n  def list_items()"
    text = prompts.build_messages(task, interface="The API of backend/main.py ...")[1]["content"]
    assert "The API of backend/main.py ..." in text
    assert "Already written by another agent, backend/" not in text
    assert "Map of the project so far" not in text
    # without a sheet (the app did not start) the page gets the files as before
    text = prompts.build_messages(task)[1]["content"]
    assert "Already written by another agent, backend/main.py" in text
    # the tests keep the backend files: they need the sample data
    tests = payload("testing", ["tests/test_app.py"], ["backend/database.py", "backend/main.py"])
    text = prompts.build_messages(tests, interface="The API ...")[1]["content"]
    assert "The API ..." in text and "Already written by another agent, backend/main.py" in text


SHEET = {"routes": [
    {"method": "GET", "path": "/api/books", "query": ["search"], "body": [], "status": "200",
     "answer": {"list": True, "keys": ["id", "title", "member_id"]}},
    {"method": "POST", "path": "/api/books", "query": [], "status": "201", "answer": None,
     "body": [["title", True, "string"], ["member_id", True, "integer"],
              ["note", False, "string"]]},
    {"method": "PUT", "path": "/api/books/{book_id}", "query": [], "status": "200",
     "answer": None, "body": [["title", False, "string"], ["returned", False, "boolean"]]},
    {"method": "POST", "path": "/api/books/{book_id}/return", "query": [], "body": [],
     "status": "200", "answer": None},
    {"method": "GET", "path": "/api/stats", "query": [], "body": [], "status": "200",
     "answer": {"list": False, "keys": ["books", "borrowed"]}},
]}

GOOD_PAGE = """<html><body>
<div class="stats"><span id="stat-books">0</span><span id="stat-borrowed">0</span></div>
<form id="form-books"><input name="id" type="hidden"><input name="title" required>
<select name="member_id"></select><input name="returned" type="checkbox"></form>
<div id="list-books"></div>
<script>
async function load() {
  const rows = await api("/api/books");
  renderTable("list-books", rows, [{ key: "title", label: "Title" },
    { key: "member", label: "Member", format: (v, row) => row.member_id }]);
  const stats = await api("/api/stats");
  for (const [key, value] of Object.entries(stats)) document.getElementById(`stat-${key}`).textContent = value;
}
async function save(id, data) {
  await api(id ? `/api/books/${id}` : "/api/books", { method: id ? "PUT" : "POST", body: data });
}
async function giveBack(row) { await api("/api/books/" + row.id + "/return", { method: "POST" }); }
</script></body></html>"""


def test_a_page_that_uses_the_api_as_it_is_passes():
    assert executor.check_page_against_api(GOOD_PAGE, SHEET) is None
    assert executor.check_page_against_api(GOOD_PAGE, {}) is None  # no sheet: no check


def test_a_call_with_the_wrong_method_is_reported_with_the_right_one():
    page = GOOD_PAGE.replace('"/return", { method: "POST" })', '"/return")')
    problem = executor.check_page_against_api(page, SHEET)
    assert "GET /api/books/<value>/return" in problem
    assert '{ method: "POST" }' in problem


def test_a_form_must_send_the_fields_the_api_takes_and_requires():
    page = GOOD_PAGE.replace('<select name="member_id"></select>', '<input name="author">')
    problem = executor.check_page_against_api(page, SHEET)
    assert "the form form-books has fields the API does not take: author" in problem
    assert "has no field for member_id" in problem
    assert '<select name="member_id" required>' in problem


def test_columns_and_dashboard_ids_must_be_fields_of_the_answers():
    page = GOOD_PAGE.replace('key: "title", label: "Title"', 'key: "name", label: "Name"')
    page = page.replace('id="stat-borrowed"', 'id="stat-on_loan"')
    problem = executor.check_page_against_api(page, SHEET)
    assert "renderTable columns read fields that no API answer has: name" in problem
    assert "stat-on_loan stay 0" in problem and "stat-borrowed" in problem


def test_a_column_is_not_judged_while_a_list_answers_no_record():
    empty = {"routes": [dict(SHEET["routes"][0], answer={"list": True, "keys": []}),
                        *SHEET["routes"][1:]]}
    page = GOOD_PAGE.replace('key: "title", label: "Title"', 'key: "name", label: "Name"')
    assert executor.check_page_against_api(page, empty) is None


DATABASE = '''
def add_book(title, member_id, note=None):
    pass

def update_book(book_id, **values):
    pass

def list_books(search=None, *, order="title"):
    pass
'''


def test_main_must_call_the_database_functions_with_their_parameters():
    good = ("from backend import database\n"
            "def a(book):\n"
            "    database.add_book(book.title, member_id=book.member_id)\n"
            "    database.add_book(**book.model_dump())\n"
            "    database.update_book(1, title='x', anything=2)\n"
            "    database.list_books('x', order='id')\n"
            "    database.fetch_all('SELECT 1')\n")
    assert executor.check_database_arguments(good, DATABASE) is None
    for call, mistake in [
            ("database.add_book(book.title)", "it leaves out member_id"),
            ("database.add_book(title=book.title, member=1)", "member= is not a parameter"),
            ("database.add_book(1, 2, 3, 4)", "it gives 4 values, the function takes 3"),
            ("database.list_books(sort='id')", "sort= is not a parameter")]:
        problem = executor.check_database_arguments(
            f"from backend import database\ndef a(book):\n    {call}\n", DATABASE)
        assert mistake in problem, call
        assert "line 3" in problem
