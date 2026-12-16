"""The per-task check of a finished task's files (dap/master/core/taskcheck.py)."""

import shutil

import pytest

from dap.master.core import taskcheck
from dap.shared.enums import TaskType
from dap.shared.schemas import GeneratedFile

DATABASE = '''
def init_db():
    conn.execute("CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY)")

def list_book(): ...
def get_book(id): ...
def add_book(data): ...
def update_book(id, data): ...
def delete_book(id): ...
'''

BACKEND = '''
@app.get("/api/books")
def list_books(): ...
@app.post("/api/books")
def add_book(): ...
@app.get("/api/books/{book_id}")
def get_book(book_id): ...
@app.put("/api/books/{book_id}")
def update_book(book_id): ...
@app.delete("/api/books/{book_id}")
def delete_book(book_id): ...
@app.get("/api/stats")
def stats(): ...
'''

FRONTEND = '''<nav id="nav"><a href="#section-books">Books</a></nav>
<section id="section-books"><input id="search-books">
<form id="form-books"></form><ul id="list-books"></ul><div id="stat-books"></div></section>'''

TESTING = '''
def test_books_list():
    client.get("/api/books")
'''


def files(**by_path):
    """Keyword names stand for paths: tests__test_app_py is tests/test_app.py."""
    paths = [p.replace("__", "/").replace("_py", ".py").replace("_html", ".html")
             for p in by_path]
    return [GeneratedFile(path=p, content=c) for p, c in zip(paths, by_path.values())]


def conforming(task_type):
    """One task's output that the sketch accepts for the record "books"."""
    path, text = {
        TaskType.DATABASE: ("backend/database.py", DATABASE),
        TaskType.BACKEND: ("backend/main.py", BACKEND),
        TaskType.FRONTEND: ("frontend/index.html", FRONTEND),
        TaskType.TESTING: ("tests/test_app.py", TESTING),
    }[task_type]
    return [GeneratedFile(path=path, content=text)]


def test_output_that_matches_the_sketch_has_no_problems():
    for task_type in (TaskType.DATABASE, TaskType.BACKEND, TaskType.FRONTEND, TaskType.TESTING):
        assert taskcheck.check_task(task_type, conforming(task_type), ["books"]) == []


def test_a_missing_or_empty_target_file_is_a_problem():
    problems = taskcheck.check_task(TaskType.BACKEND, [], ["books"])
    assert problems == ["the answer has no backend/main.py; the task fills exactly that file"]
    empty = taskcheck.check_task(TaskType.BACKEND, files(backend__main_py="  \n"), ["books"])
    assert empty == ["backend/main.py is empty"]


def test_python_that_does_not_compile_is_reported_and_the_rules_are_skipped():
    problems = taskcheck.check_task(TaskType.DATABASE,
                                    files(backend__database_py="def init_db(:\n"), ["books"])
    assert len(problems) == 1 and problems[0].startswith("backend/database.py is not valid Python")


def test_database_rules_name_the_missing_table_and_functions():
    text = DATABASE.replace("def delete_book(id): ...", "")
    text = text.replace("CREATE TABLE IF NOT EXISTS books", "CREATE TABLE IF NOT EXISTS tomes")
    problems = taskcheck.check_task(TaskType.DATABASE, files(backend__database_py=text), ["books"])
    assert "backend/database.py does not create the table books" in problems[0]
    assert "delete_book()" in problems[1]
    assert len(problems) == 2


def test_backend_routes_may_name_the_placeholder_freely():
    text = BACKEND.replace("{book_id}", "{id}")
    assert taskcheck.check_task(TaskType.BACKEND, files(backend__main_py=text), ["books"]) == []


def test_a_missing_backend_route_and_stats_are_reported():
    text = BACKEND.replace('@app.delete("/api/books/{book_id}")\ndef delete_book(book_id): ...\n', "")
    text = text.replace('@app.get("/api/stats")', "@app.get('/api/other')")
    problems = taskcheck.check_task(TaskType.BACKEND, files(backend__main_py=text), ["books"])
    assert problems == ["backend/main.py has no GET /api/stats route",
                        "backend/main.py has no DELETE /api/books/{id} route for the record books"]


def test_frontend_ids_are_checked_per_record():
    text = FRONTEND.replace('id="list-books"', 'id="items"')
    problems = taskcheck.check_task(TaskType.FRONTEND, files(frontend__index_html=text), ["books"])
    assert problems == ['frontend/index.html has no element with id="list-books"']


def test_frontend_must_not_shadow_a_lib_helper():
    text = FRONTEND + """
<script>
  function showMessage(message) { showMessage(message); }
</script>"""
    problems = taskcheck.check_task(TaskType.FRONTEND, files(frontend__index_html=text), ["books"])
    assert problems == ["frontend/index.html defines showMessage again: lib.js already "
                        "provides it - call it, do not shadow it"]


def test_frontend_nav_must_link_every_section_and_the_stats():
    text = FRONTEND.replace('<nav id="nav"><a href="#section-books">Books</a></nav>',
                            '<nav id="nav"></nav>').replace(
        '<section id="section-books">', '<div class="stats"></div><section id="section-books">')
    problems = taskcheck.check_task(TaskType.FRONTEND, files(frontend__index_html=text), ["books"])
    assert problems == [
        'frontend/index.html: <nav id="nav"> has no link to #section-books; '
        "lib.js hides every section without one",
        'frontend/index.html: <nav id="nav"> has no link to #dashboard; '
        "lib.js hides the stats without one",
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_frontend_inline_script_must_parse():
    text = FRONTEND + "\n<script>\nfunction init() { await load(); }\n</script>"
    problems = taskcheck.check_task(TaskType.FRONTEND, files(frontend__index_html=text), ["books"])
    assert any("JavaScript syntax error" in problem for problem in problems)


def test_testing_must_call_every_route_of_every_record():
    problems = taskcheck.check_task(TaskType.TESTING, files(tests__test_app_py="x = 1\n"),
                                    ["books", "loans"])
    assert "tests/test_app.py has no test function" in problems[0]
    assert "tests/test_app.py never calls /api/books" in problems[1]
    assert "tests/test_app.py never calls /api/loans" in problems[2]


def test_a_revision_only_has_its_python_files_compiled():
    bad = files(backend__main_py="def (:\n", frontend__index_html="<html")
    problems = taskcheck.check_task(TaskType.REVISION, bad, ["books"])
    assert [p.split(" is not")[0] for p in problems] == ["backend/main.py"]


def test_without_records_only_the_fixed_parts_are_checked():
    # The mock output has no records: the database and backend still need their fixed parts.
    assert taskcheck.check_task(TaskType.DATABASE, conforming(TaskType.DATABASE), []) == []
    text = DATABASE.replace("def init_db():", "def start():")
    problems = taskcheck.check_task(TaskType.DATABASE, files(backend__database_py=text), [])
    assert problems == ["backend/database.py does not define init_db()"]


def test_singular_names_of_records():
    assert [taskcheck._singular(n) for n in ("customers", "categories", "boxes", "address")] == [
        "customer", "category", "box", "address"]
