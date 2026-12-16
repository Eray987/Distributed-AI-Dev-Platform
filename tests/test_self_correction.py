"""The worker's self-correction loop: load checks and a second answer from the model.

The model is replaced by a fake chat(); no real model is called.
"""

import pytest

from dap.shared.schemas import DapTaskOutput, DapTaskPayload, GeneratedFile, LLMResponse
from dap.worker import executor
from dap.worker.executor import MOCK_FILES

GOOD_MAIN = MOCK_FILES["backend/main.py"]
# The mistake qwen2.5:7b made in the real test: the module import is gone.
BROKEN_MAIN = GOOD_MAIN.replace("from backend import database\n", "")


def payload(kind="backend", targets=("backend/main.py",), deps=("backend/database.py",)):
    return DapTaskPayload(
        task_id="t", project_id="p", type=kind, title=f"{kind} task", description="d",
        requirement_text="A small app with items.", target_files=list(targets),
        dependency_files=[GeneratedFile(path=p, content=MOCK_FILES[p]) for p in deps])


def output(**files):
    return DapTaskOutput(summary="s", files=[
        GeneratedFile(path=path.replace("__", "/").replace("_py", ".py"), content=content)
        for path, content in files.items()])


def answer(files: dict[str, str]) -> LLMResponse:
    """A model answer in the format of prompts.ANSWER_FORMAT."""
    blocks = "".join(f"=== FILE: {path} ===\n{content}=== END FILE ===\n"
                     for path, content in files.items())
    return LLMResponse(text=f"SUMMARY: done\n{blocks}", prompt_tokens=10,
                       completion_tokens=20, duration_ms=30)


def test_verify_finds_the_missing_import_of_the_real_test():
    problem = executor.verify(payload(), output(backend__main_py=BROKEN_MAIN))
    assert "backend/main.py fails when it is loaded" in problem
    assert "NameError: name 'database' is not defined" in problem


def test_verify_accepts_files_that_load():
    assert executor.verify(payload(), output(backend__main_py=GOOD_MAIN)) is None


def test_verify_loads_tests_with_every_earlier_file():
    task = payload("testing", ["tests/test_app.py"],
                   ["backend/database.py", "backend/main.py", "frontend/index.html"])
    assert executor.verify(task, output(tests__test_app_py=MOCK_FILES["tests/test_app.py"])) is None


def test_verify_skips_files_that_are_not_python():
    task = payload("frontend", ["frontend/index.html"], ["backend/main.py"])
    assert executor.verify(task, output(frontend__index_html="<p>not python</p>")) is None


@pytest.fixture
def real_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MOCK", "0")
    monkeypatch.setattr(executor, "REJECTED_DIR", tmp_path / "rejected")
    calls = []
    temperatures = []  # None: chat's default

    def use(*answers):
        replies = iter(answers)

        def fake_chat(messages, json_mode, **options):
            calls.append(messages)
            temperatures.append(options.get("temperature"))
            return next(replies)

        monkeypatch.setattr(executor, "chat", fake_chat)
        use.temperatures = temperatures
        return calls

    return use


def test_a_wrong_answer_is_corrected_with_the_error_message(real_mode):
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": GOOD_MAIN}))
    result = executor.execute(payload())
    assert len(calls) == 2
    feedback = calls[1][-1]["content"]
    assert "NameError: name 'database' is not defined" in feedback
    assert calls[1][-2]["role"] == "assistant"
    assert result.files[0].content == GOOD_MAIN
    assert result.summary.startswith("done (corrected 1x)")
    assert (result.prompt_tokens, result.completion_tokens, result.duration_ms) == (20, 40, 60)


def test_a_right_first_answer_needs_no_correction(real_mode):
    calls = real_mode(answer({"backend/main.py": GOOD_MAIN}))
    assert executor.execute(payload()).summary == "done"
    assert len(calls) == 1


def test_broken_json_and_empty_files_are_also_sent_back(real_mode):
    broken = LLMResponse(text="not json at all", prompt_tokens=1, completion_tokens=1,
                         duration_ms=1)
    calls = real_mode(broken, answer({"backend/main.py": ""}), answer({"backend/main.py": GOOD_MAIN}))
    assert executor.execute(payload()).summary.startswith("done (corrected 2x)")
    assert "the answer has no '=== FILE: <path> ===' blocks" in calls[1][-1]["content"]
    assert "empty file: backend/main.py" in calls[2][-1]["content"]


def test_still_wrong_after_the_corrections_fails_the_task(real_mode):
    calls = real_mode(*[answer({"backend/main.py": BROKEN_MAIN})] * 3)
    with pytest.raises(ValueError, match="(?s)still wrong after 2 corrections: .*NameError"):
        executor.execute(payload())
    assert len(calls) == 1 + executor.FIX_ROUNDS


def test_only_the_last_answer_goes_back_to_the_model(real_mode):
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert len(calls[1]) == len(calls[2]) == len(calls[0]) + 2


def test_the_same_answer_again_is_named_and_asked_with_more_variety(real_mode):
    # Pre-test of 17 November: three identical answers with the same SQL mistake.
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert "exactly the same as your previous one" not in calls[1][-1]["content"]
    assert "exactly the same as your previous one" in calls[2][-1]["content"]
    assert real_mode.temperatures == [None, None, executor.REPEAT_TEMPERATURE]


def test_a_known_mistake_gets_its_likely_cause():
    problem = 'sqlite3.OperationalError: near "WHERE": syntax error'
    assert "WHERE part comes before ORDER BY" in executor.hint(problem)
    assert "order of the SQL parts" in executor.hint('near "FROM": syntax error')
    assert executor.hint("NameError: name 'x' is not defined") == ""


def test_the_where_mistake_of_the_pre_test_is_sent_back_with_its_cause(real_mode):
    database = GOOD_DATABASE.replace(
        '"SELECT id, name FROM items WHERE name LIKE ? ORDER BY id"',
        '"SELECT id, name FROM items ORDER BY id WHERE name LIKE ?"')
    calls = real_mode(answer({"backend/database.py": database}),
                      answer({"backend/database.py": GOOD_DATABASE}))
    executor.execute(database_task())
    assert 'near "WHERE": syntax error' in calls[1][-1]["content"]
    assert "WHERE part comes before ORDER BY" in calls[1][-1]["content"]


# ---------------------------------------- the checks of what the next agents rely on

GOOD_DATABASE = MOCK_FILES["backend/database.py"]


def database_task():
    return payload("database", ["backend/database.py"], [])


def test_database_whose_init_db_fails_on_a_restart_is_sent_back():
    # The mistake of round 2: the sample data is inserted again at every start.
    database = GOOD_DATABASE.replace(
        "name TEXT NOT NULL)\"\n        )",
        "name TEXT NOT NULL UNIQUE)\"\n        )\n"
        "        connection.execute(\"INSERT INTO items (name) VALUES ('first')\")")
    problem = executor.verify(database_task(), output(backend__database_py=database))
    assert "init_db() fails when it runs a second time" in problem
    assert "UNIQUE constraint failed" in problem


def test_database_without_the_functions_of_a_table_is_sent_back():
    # The other mistake of round 2: only the tables, none of the functions.
    database = GOOD_DATABASE.split("\n\ndef list_items")[0] + "\n"
    problem = executor.verify(database_task(), output(backend__database_py=database))
    assert ("does not define these functions: list_items, get_item, add_item, update_item, "
            "delete_item") in problem


def test_the_schema_stage_does_not_ask_for_the_functions_yet():
    schema_only = GOOD_DATABASE.split("\n\ndef list_items")[0] + "\n"
    task = database_task()
    assert "does not define these functions" in (
        executor.verify(task, output(backend__database_py=schema_only)) or "")
    schema_task = task.model_copy(update={"stage": "schema"})
    assert executor.verify(schema_task, output(backend__database_py=schema_only)) is None


def test_the_mock_database_passes_every_check():
    assert executor.verify(database_task(), output(backend__database_py=GOOD_DATABASE)) is None


def test_backend_that_calls_a_missing_database_function_is_sent_back():
    main = GOOD_MAIN.replace("database.add_item(item.name)", "database.add_task(item.name)")
    problem = executor.verify(payload(), output(backend__main_py=main))
    assert "uses database.add_task, which backend/database.py does not define" in problem
    assert "list_items" in problem


def test_backend_whose_get_route_fails_is_sent_back():
    main = GOOD_MAIN.replace("return database.list_items(search)", "return 1 / 0")
    problem = executor.verify(payload(), output(backend__main_py=main))
    assert "GET /api/items fails: ZeroDivisionError" in problem


def frontend_task():
    return payload("frontend", ["frontend/index.html"],
                   ["backend/database.py", "backend/main.py"])


def test_the_mock_frontend_passes_its_checks():
    files = output(frontend__index_html=MOCK_FILES["frontend/index.html"])
    assert executor.verify(frontend_task(), files) is None


def test_frontend_routes_and_ids_must_exist():
    page = MOCK_FILES["frontend/index.html"].replace('fetch("/api/items")', 'fetch("/api/tasks")')
    page = page.replace("    load();\n  </script>", '    load();\n    document.getElementById("summary");\n  </script>')
    problem = executor.check_frontend(page, GOOD_MAIN)
    assert "frontend/index.html calls /api/tasks, which backend/main.py does not have" in problem
    assert "element ids that the page does not have: summary" in problem


def test_comments_and_placeholders_of_the_template_are_not_calls():
    # Simple to-do round: the kept template comment '"/api/<things>"' was taken for a call.
    page = ('<!-- fetch("/api/books") is an example -->\n<script>\n'
            '  // relative paths such as "/api/<things>"\n'
            '  /* api("/api/old") */\n  api("/api/items");\n</script>\n')
    assert executor.check_frontend(page, GOOD_MAIN) is None
    assert executor.check_frontend('<script>api("/api/<things>")</script>', GOOD_MAIN) is None


def test_frontend_paths_with_parameters_match_the_routes():
    main = '@app.get("/api/tasks/{task_id}")\n@app.post("/api/tasks/{id}/complete")\n'
    app_js = ("api(`/api/tasks/${row.id}`); api(`/api/tasks/${id}/complete`, {});"
              ' api("/api/tasks/" + id); api(`/api/tasks/${id}?full=1`);')
    assert executor.check_frontend(f"<script>{app_js}</script>", main) is None


FAILING_TEST = '''

def test_a_route_that_does_not_exist():
    assert client.get("/api/nothing").status_code == 200
'''


def make_testing_payload():
    return payload("testing", ["tests/test_app.py"],
                   ["backend/database.py", "backend/main.py"])


def test_the_generated_tests_run_and_failures_are_sent_back():
    tests = MOCK_FILES["tests/test_app.py"] + FAILING_TEST
    problem = executor.verify(make_testing_payload(), output(tests__test_app_py=tests))
    assert problem.startswith(f"{executor.TESTS_FAIL}: 1 of 2 pass.")
    assert "test_a_route_that_does_not_exist" in problem


def test_a_group_whose_new_tests_still_fail_keeps_only_the_passing_ones(real_mode):
    # One correction per group, then the new tests that still fail (not because of
    # the application) are dropped: the group is done in two answers at most.
    tests = MOCK_FILES["tests/test_app.py"] + FAILING_TEST
    groups = len(executor.prompts.TESTING_GROUPS)
    rounds = 1 + executor.TEST_FIX_ROUNDS
    calls = real_mode(*[answer({"tests/test_app.py": tests})] * (groups * rounds))
    result = executor.execute(make_testing_payload())
    assert len(calls) == groups * rounds
    assert result.summary == f"testing task: {groups} of {groups} groups of tests written"
    assert "test_a_route_that_does_not_exist" not in result.files[0].content
    assert result.files[0].content.strip() == MOCK_FILES["tests/test_app.py"].strip()


def test_the_tests_are_written_in_small_groups(real_mode):
    good = MOCK_FILES["tests/test_app.py"]
    groups = len(executor.prompts.TESTING_GROUPS)
    calls = real_mode(*[answer({"tests/test_app.py": good})] * groups)
    result = executor.execute(make_testing_payload())
    assert len(calls) == groups
    assert "groups of tests written" in result.summary
    # Each group is asked for its own part, on top of the tests written so far.
    assert "Group of tests to write now" in calls[1][-1]["content"]
    assert good in calls[1][-1]["content"]


# The error is raised inside backend/ (the table is gone, so the app's query fails).
APP_FAULT_TEST = '''

def test_the_list_after_the_table_is_gone():
    import sqlite3
    from backend import db
    with sqlite3.connect(db.DB_PATH) as connection:
        connection.execute("DROP TABLE items")
    assert client.get("/api/items").status_code == 200
'''

# The error is raised inside the test: ["id"] of a refused answer (422).
TEST_FAULT_TEST = '''

def test_reads_the_id_of_a_refused_answer():
    assert client.post("/api/items", json={}).json()["id"]
'''


def test_an_application_fault_is_accepted_at_once(real_mode):
    # Re-asking the model to fix the tests cannot repair the application.
    tests = MOCK_FILES["tests/test_app.py"] + APP_FAULT_TEST
    groups = len(executor.prompts.TESTING_GROUPS)
    calls = real_mode(*[answer({"tests/test_app.py": tests})] * groups)
    result = executor.execute(make_testing_payload())
    assert len(calls) == groups  # one answer per group, no correction
    assert "groups of tests written" in result.summary


def test_a_key_error_inside_a_test_is_the_tests_fault():
    # A KeyError used to count as an application fault wherever it was raised, so a
    # test reading ["id"] of a refused answer was accepted without a correction.
    root_tests = MOCK_FILES["tests/test_app.py"] + TEST_FAULT_TEST
    problem = executor.verify(make_testing_payload(), output(tests__test_app_py=root_tests))
    assert problem.startswith(executor.TESTS_FAIL)
    assert not executor.app_fault(problem)
    assert "Fix the tests" in problem
    app_problem = executor.verify(make_testing_payload(), output(
        tests__test_app_py=MOCK_FILES["tests/test_app.py"] + APP_FAULT_TEST))
    assert executor.app_fault(app_problem)
    assert "backend/db.py" in app_problem


def test_a_patch_that_does_not_match_asks_for_the_whole_file(real_mode):
    bad_patch = LLMResponse(
        text=("SUMMARY: patch\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              "this line is not in the file\n=======\nother\n>>>>>>> REPLACE\n"
              "=== END PATCH ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}), bad_patch,
                      answer({"backend/main.py": GOOD_MAIN}))
    assert executor.execute(payload()).summary.startswith("done (corrected 2x)")
    assert "whole corrected file" in calls[2][-1]["content"]


def test_a_patch_is_matched_by_lines_when_only_the_spaces_differ():
    from dap.shared.schemas import DapTaskOutput, GeneratedFile

    previous = DapTaskOutput(summary="s", files=[GeneratedFile(
        path="backend/main.py",
        content="def a():\n    return 1   \n    x = 2\ndef b():\n    return 2\n")])
    text = ("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
            "def a():\n    return 1\n    x = 2\n=======\ndef a():\n    return 3\n    x = 2\n"
            ">>>>>>> REPLACE\n=== END PATCH ===\n")
    result = executor._read_patches(text, previous)
    content = result.files[0].content
    assert "return 3" in content
    assert "def b():" in content


def test_a_patch_that_changes_nothing_is_refused():
    previous = DapTaskOutput(summary="s", files=[GeneratedFile(
        path="backend/main.py", content="def a():\n    return 1\n")])
    text = ("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
            "def a():\n    return 1\n=======\ndef a():\n    return 1\n"
            ">>>>>>> REPLACE\n=== END PATCH ===\n")
    with pytest.raises(ValueError, match="changes nothing"):
        executor._read_patches(text, previous)


def test_a_file_answer_wins_over_a_broken_patch(real_mode):
    mixed = LLMResponse(
        text=("SUMMARY: rewritten\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              "not in the file\n=======\nother\n>>>>>>> REPLACE\n=== END PATCH ===\n"
              f"=== FILE: backend/main.py ===\n{GOOD_MAIN}=== END FILE ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    real_mode(answer({"backend/main.py": BROKEN_MAIN}), mixed)
    assert executor.execute(payload()).summary.startswith("rewritten")


def test_backend_without_the_routes_of_a_table_is_sent_back():
    # Pre-test of 17 November: database.py had borrowed_books, main.py left it out.
    database = (GOOD_DATABASE.replace("name TEXT NOT NULL)\"", "name TEXT NOT NULL)\"\n"
                                      "        )\n        connection.execute(\"CREATE "
                                      "TABLE IF NOT EXISTS loans (id INTEGER PRIMARY KEY)\"")
                + "\n\ndef list_loans(search=None):\n    return []\n")
    problem = executor.check_routes_cover_tables(GOOD_MAIN, database)
    assert problem.startswith("backend/main.py has no routes for loans")
    assert executor.check_routes_cover_tables(GOOD_MAIN, GOOD_DATABASE) is None


def test_a_list_function_of_a_report_needs_no_routes_of_its_own():
    # list_overdue_items() answers some items: it is not a table with five routes.
    database = GOOD_DATABASE + "\n\ndef list_overdue_items():\n    return []\n"
    assert executor.check_routes_cover_tables(GOOD_MAIN, database) is None


def test_a_report_route_without_search_is_not_sent_back():
    main = GOOD_MAIN.replace('@app.get("/api/stats")', '@app.get("/api/overdue")\n'
                             'def overdue() -> list[dict]:\n    return database.list_items()'
                             '\n\n\n@app.get("/api/stats")')
    database = GOOD_DATABASE.replace(
        "name TEXT NOT NULL)\"\n        )",
        "name TEXT NOT NULL)\"\n        )\n        connection.execute(\"INSERT INTO items "
        "(name) SELECT 'Sample' WHERE NOT EXISTS (SELECT 1 FROM items)\")")
    assert database != GOOD_DATABASE
    assert executor.verify(payload(), output(backend__main_py=main,
                                             backend__database_py=database)) is None


def test_a_sample_name_with_date_inside_is_not_a_date():
    source = executor._CHECK_DATABASE
    namespace: dict = {}
    exec(source[source.index("def sample"):source.index("added = []")], namespace)
    import inspect

    def value(name):
        return namespace["sample"](inspect.Parameter(
            name, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str))
    assert value("candidate_name") == "Check value"
    assert value("due_date") == "2030-01-01"


def test_a_page_calling_missing_routes_is_told_to_drop_that_part():
    assert "Delete from the page every part" in executor.hint(
        "frontend/index.html calls /api/loans, which backend/main.py does not have.")


def test_tests_without_the_ready_lines_still_get_their_client():
    # Pre-test of 17 November: the model dropped the top of test_app.py and wrote
    # def test_x(client); the ready tests/conftest.py now gives that fixture.
    tests = ('def test_add_and_list_items(client):\n'
             '    assert client.post("/api/items", json={"name": "A"}).status_code == 201\n'
             '    assert any(i["name"] == "A" for i in client.get("/api/items").json())\n')
    assert executor.verify(make_testing_payload(), output(tests__test_app_py=tests)) is None


def test_a_test_that_errors_in_its_setup_is_sent_back_with_the_cause():
    tests = MOCK_FILES["tests/test_app.py"] + "\n\ndef test_x(member):\n    assert member\n"
    problem = executor.verify(make_testing_payload(), output(tests__test_app_py=tests))
    assert problem.startswith(f"{executor.TESTS_FAIL}: 1 of 2 pass.")
    assert "ERROR tests/test_app.py::test_x" in problem
    assert "fixture 'member' not found" in problem


def test_tests_that_cannot_run_are_a_real_problem():
    tests = MOCK_FILES["tests/test_app.py"].replace("def test_add_and_list_items", "def check_x")
    problem = executor.verify(make_testing_payload(), output(tests__test_app_py=tests))
    assert problem == "tests/test_app.py has no test functions (def test_...)"


# ------------------------------------------------- the FILE block answer format


def test_file_blocks_are_read_with_their_summary():
    text = ("Here you go.\nSUMMARY: two files\n"
            "=== FILE: frontend/index.html ===\n<h1>Hi</h1>\n=== END FILE ===\n"
            "=== FILE: frontend/app.js ===\n```javascript\nconst a = \"x\";\n```\n=== END FILE ===\n")
    result = executor._read_answer(text, payload("frontend", ["frontend/index.html", "frontend/app.js"], []))
    assert result.summary == "two files"
    assert [(f.path, f.content) for f in result.files] == [
        ("frontend/index.html", "<h1>Hi</h1>\n"), ("frontend/app.js", 'const a = "x";')]


def test_code_with_quotes_and_backslashes_needs_no_escaping():
    # What broke the JSON answers of qwen2.5-coder: docstrings, quotes and \n in code.
    code = 'def f():\n    """Doc."""\n    return "a\\nb"\n'
    result = executor._read_answer(
        f"SUMMARY: s\n=== FILE: backend/database.py ===\n{code}=== END FILE ===\n", database_task())
    assert result.files[0].content == code


def test_an_unclosed_file_block_is_reported():
    with pytest.raises(ValueError, match="has no '=== END FILE ===' line"):
        executor._read_answer("SUMMARY: s\n=== FILE: backend/main.py ===\nimport os\n",
                              payload())


def test_the_older_json_answer_is_still_read():
    text = '{"summary": "old", "files": [{"path": "backend/main.py", "content": "x = 1\\n"}]}'
    result = executor._read_answer(text, payload())
    assert (result.summary, result.files[0].content) == ("old", "x = 1\n")


def test_the_model_is_asked_without_json_mode(real_mode, monkeypatch):
    modes = []
    monkeypatch.setattr(executor, "chat", lambda messages, json_mode, **options: (
        modes.append(json_mode), answer({"backend/main.py": GOOD_MAIN}))[1])
    executor.execute(payload())
    assert modes == [False]


def test_the_problem_shows_the_line_of_the_generated_file():
    # Round 3d: qwen2.5-coder passed the connection to the ready execute() helper.
    database = GOOD_DATABASE.replace(
        '    with connect() as connection:\n        connection.execute(\n',
        '    with connect() as connection:\n        execute(connection,\n')
    problem = executor.verify(database_task(), output(backend__database_py=database))
    assert 'Your line: File "backend/database.py"' in problem
    assert "execute(connection," in problem
    assert "must be str, not sqlite3.Connection" in problem


def test_a_syntax_error_shows_the_wrong_line():
    # Round 3f: three answers kept the same broken signature; the line is now in the problem.
    database = GOOD_DATABASE + "\n\ndef add_task(title: str, note: str = None, project_id: int):\n    pass\n"
    with pytest.raises(ValueError) as error:
        executor.check_output(database_task(), output(backend__database_py=database))
    # The wording differs between Python versions (3.11 vs 3.12+).
    message = str(error.value)
    assert ("parameter without a default follows parameter with a default" in message
            or "non-default argument follows default argument" in message)
    assert "def add_task(title: str, note: str = None, project_id: int):" in message


# The database.py of the simple to-do round: names right, but two functions break.
ROUND_DATABASE = '''from backend.db import connect, execute, fetch_all, fetch_one


def init_db() -> None:
    execute("CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL)")


def list_tasks(search: str | None = None) -> list[dict]:
    if search:
        sql = "SELECT * FROM tasks WHERE title LIKE ?"
        params = (f"%{search}%",)
    else:
        sql = "SELECT * FROM tasks"
    return fetch_all(sql, params)


def get_task(task_id: int) -> dict | None:
    return fetch_one("SELECT * FROM tasks WHERE id = ?", (task_id,))


def add_task(title: str) -> dict:
    execute("INSERT INTO tasks (title) VALUES (?)", (title,))
    return get_task(fetch_one("SELECT last_insert_rowid()")[0])


def update_task(task_id: int, title: str) -> dict | None:
    execute("UPDATE tasks SET title = ? WHERE id = ?", (title, task_id))
    return get_task(task_id)


def delete_task(task_id: int) -> bool:
    return execute("DELETE FROM tasks WHERE id = ?", (task_id,)) > 0
'''


def test_the_database_functions_are_really_called():
    problem = executor.verify(database_task(), output(backend__database_py=ROUND_DATABASE))
    assert "list_tasks() fails: UnboundLocalError" in problem
    assert 'Your line: File "backend/database.py"' in problem
    fixed = ROUND_DATABASE.replace('        sql = "SELECT * FROM tasks"',
                                   '        sql, params = "SELECT * FROM tasks", ()')
    problem = executor.verify(database_task(), output(backend__database_py=fixed))
    assert "add_task('Check value') fails: KeyError" in problem


def test_an_error_in_another_agents_file_is_named_as_such():
    task = payload("backend", ["backend/main.py"], [])
    task.dependency_files = [GeneratedFile(path="backend/database.py", content=ROUND_DATABASE)]
    main = GOOD_MAIN.replace("database.list_items(", "database.list_tasks(")
    main = main.replace("_item(", "_task(")  # get_, add_, update_, delete_item -> _task
    main = main.replace("/api/items", "/api/tasks")  # routes for the tasks table
    problem = executor.verify(task, output(backend__main_py=main))
    assert "The error is inside backend/database.py, which another agent wrote" in problem


def test_backend_without_the_stats_route_is_sent_back():
    # Simple to-do round: the page called /api/stats, which the backend had left out.
    main = GOOD_MAIN.split('@app.get("/api/stats")')[0] + (
        'app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True))\n')
    problem = executor.verify(payload(), output(backend__main_py=main))
    assert "backend/main.py has no GET /api/stats route" in problem


def test_a_correction_names_the_files_the_agent_may_change(real_mode):
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert "You may change only backend/main.py." in calls[1][-1]["content"]


def test_the_page_is_read_as_a_browser_reads_it():
    # Ids without quotes are real ids; markup the script builds counts too.
    page = ('<span id=stat-tasks>0</span>\n<script>\n'
            '  document.getElementById("stat-tasks").textContent = 3;\n'
            '  list.innerHTML = `<p id="row-${n}"></p><b id="total"></b>`;\n'
            '  document.getElementById("total");\n</script>\n')
    assert executor.check_frontend(page, GOOD_MAIN) is None


def test_an_element_inside_an_unclosed_comment_does_not_count():
    page = ('<!-- the dashboard\n<span id="stat-tasks">0</span>\n'
            '<script>document.getElementById("stat-tasks");</script>\n')
    assert "looks up element ids that the page does not have: stat-tasks" in (
        executor.check_frontend(page, GOOD_MAIN) or "")


def test_a_rejected_answer_is_kept_for_a_person_to_read(real_mode):
    real_mode(answer({"backend/main.py": BROKEN_MAIN}), answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    kept = executor.REJECTED_DIR / "t-answer1.txt"
    assert "=== FILE: backend/main.py ===" in kept.read_text(encoding="utf-8")


def test_the_page_may_call_the_ready_router_routes():
    main = "from backend import auth\napp.include_router(auth.router)\n"
    auth = ('router = APIRouter(prefix="/api/auth")\n'
            '@router.post("/login")\ndef login():\n    pass\n'
            '@router.get("/me")\ndef me():\n    pass\n')
    page = '<script>fetch("/api/auth/me"); fetch("/api/auth/login", {method: "POST"});</script>'
    assert executor.check_frontend(page, main) is not None  # unknown without the router
    assert executor.check_frontend(page, main, auth) is None


SCHEMA_FIRST = '''from backend.db import connect


def init_db() -> None:
    with connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS patients ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")
'''

SCHEMA_SECOND = SCHEMA_FIRST + '''        connection.execute(
            "CREATE TABLE IF NOT EXISTS doctors ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")
'''


def test_the_schema_is_written_one_table_per_answer(real_mode):
    task = DapTaskPayload(
        task_id="t", project_id="p", type="database", stage="schema",
        title="Database: schema", description="Records: patients, doctors. This task covers all of them.",
        requirement_text="A clinic.", target_files=["backend/database.py"],
        dependency_files=[])
    calls = real_mode(answer({"backend/database.py": SCHEMA_FIRST}),
                      answer({"backend/database.py": SCHEMA_SECOND}))
    result = executor.execute(task)
    assert len(calls) == 2  # one answer per table
    assert "CREATE TABLE IF NOT EXISTS patients" in result.files[0].content
    assert "CREATE TABLE IF NOT EXISTS doctors" in result.files[0].content
    assert "2 of 2 tables written" in result.summary


def test_a_literal_route_after_a_parameterized_one_is_sent_back():
    main = ('@app.get("/api/items/{item_id}")\ndef one(item_id: int):\n    return {}\n'
            '@app.get("/api/items/export.csv")\ndef export():\n    return {}\n')
    problem = executor.check_route_order(main)
    assert "is declared before /api/items/export.csv" in problem
    assert executor.check_route_order(
        '@app.get("/api/items/export.csv")\n@app.get("/api/items/{item_id}")\n') is None
    assert executor.check_route_order(
        '@app.get("/api/items/{item_id}")\n@app.post("/api/items/export.csv")\n') is None


# ------------------------------------- mistakes of the bonsai-2:9b test of 8 December


def test_a_patch_without_its_closing_line_is_still_applied(real_mode):
    # The model wrote the right fix but no "=== END PATCH ===": it was read as JSON.
    patch = LLMResponse(
        text=("SUMMARY: import added\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              f"{BROKEN_MAIN}=======\n{GOOD_MAIN}>>>>>>> REPLACE\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    real_mode(answer({"backend/main.py": BROKEN_MAIN}), patch)
    result = executor.execute(payload())
    assert result.files[0].content == GOOD_MAIN
    assert "(patched backend/main.py)" in result.summary


def test_code_without_file_blocks_gets_the_format_not_a_json_error():
    # Code with { } in it was parsed as JSON: "Expecting property name ..." and
    # "the model did not write: tests/test_app.py" told the model nothing.
    code = 'SUMMARY: s\ndef f():\n    return {"a": 1}\n'
    with pytest.raises(ValueError, match="has no '=== FILE: <path> ===' blocks") as error:
        executor._read_answer(code, payload())
    assert "Expecting" not in str(error.value)
    patch_only = "SUMMARY: s\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n"
    with pytest.raises(ValueError, match="a PATCH needs a file you already wrote"):
        executor._read_answer(patch_only, payload())


def test_a_table_named_in_the_singular_keeps_its_plural_list_function():
    # The table was "student" and list_students was rejected for list_student.
    database = GOOD_DATABASE.replace(" items", " item")
    assert "CREATE TABLE IF NOT EXISTS item (" in database
    assert executor.verify(database_task(), output(backend__database_py=database)) is None
    schema_only = database.split("\n\ndef list_items")[0] + "\n"
    problem = executor.verify(database_task(), output(backend__database_py=schema_only))
    assert "does not define these functions: list_items, get_item" in problem
    assert "The table item is named in the singular" in problem


def test_the_sql_mistakes_of_the_test_get_their_likely_cause():
    assert "ORDER BY is written twice or too early" in executor.hint(
        'sqlite3.OperationalError: near "ORDER": syntax error')
    assert "no Python functions such as str()" in executor.hint(
        "sqlite3.OperationalError: no such function: REGEXP")
    assert "wildcard is _ (not ?)" in executor.hint(
        "sqlite3.IntegrityError: CHECK constraint failed: student_number LIKE '?????????'")


def test_the_same_answer_again_is_asked_as_a_whole_file(real_mode):
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": BROKEN_MAIN}),
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert "PATCH blocks" in calls[1][-1]["content"]
    assert "whole corrected file" in calls[2][-1]["content"]


def test_after_a_patch_the_model_sees_the_patched_file_not_its_patch(real_mode):
    # Second run of 8 December: the model copied the old SEARCH lines of its own
    # patch into the next patch, because the patch was all it was shown.
    still_broken = BROKEN_MAIN + "# patched once\n"
    patch = LLMResponse(
        text=("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              f"{BROKEN_MAIN}=======\n{still_broken}>>>>>>> REPLACE\n=== END PATCH ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}), patch,
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    shown = calls[2][-2]["content"]
    assert calls[2][-2]["role"] == "assistant"
    assert "=== FILE: backend/main.py ===" in shown and "# patched once" in shown
    assert "<<<<<<< SEARCH" not in shown


def test_a_variable_set_only_inside_an_if_gets_its_likely_cause():
    assert "Give it a value before the if" in executor.hint(
        "UnboundLocalError: cannot access local variable 'params' where it is not "
        "associated with a value")


def test_a_list_written_with_the_ready_search_rows_passes_every_check():
    # The SQL of a list (WHERE before ORDER BY) was the most common mistake; the
    # ready helper builds it, so the list is one line.
    database = GOOD_DATABASE.replace(
        "from backend.db import connect, execute, fetch_all, fetch_one",
        "from backend.db import connect, execute, fetch_all, fetch_one, search_rows",
    ).replace(
        '    return fetch_all("SELECT id, name FROM items WHERE name LIKE ? ORDER BY id",\n'
        "                     (f\"%{search or ''}%\",))",
        '    return search_rows("items", ["name"], search)')
    assert 'search_rows("items", ["name"], search)' in database
    assert executor.verify(database_task(), output(backend__database_py=database)) is None


def test_search_rows_builds_the_sql_in_the_right_order(tmp_path, monkeypatch):
    import importlib.util
    import shutil

    # A copy: loading the template itself would leave a __pycache__ in templates/.
    copy = shutil.copy(executor.prompts.TEMPLATE_DIR / "backend" / "db.py", tmp_path / "db.py")
    spec = importlib.util.spec_from_file_location("template_db", copy)
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "app.db")
    db.execute("CREATE TABLE students (id INTEGER PRIMARY KEY AUTOINCREMENT, "
               "full_name TEXT, student_number TEXT)")
    for name, number in (("Ada Lovelace", "123456789"), ("Alan Turing", "987654321")):
        db.execute("INSERT INTO students (full_name, student_number) VALUES (?, ?)",
                   (name, number))
    columns = ["full_name", "student_number"]
    assert [r["full_name"] for r in db.search_rows("students", columns)] == [
        "Alan Turing", "Ada Lovelace"]  # newest first
    assert [r["full_name"] for r in db.search_rows("students", columns, "9876")] == [
        "Alan Turing"]
    assert db.search_rows("students", columns, "zzqxjv77") == []


STUDENTS_DATABASE = '''from backend.db import connect, execute, fetch_all, fetch_one, search_rows


def init_db() -> None:
    execute("CREATE TABLE IF NOT EXISTS students (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "student_number INTEGER NOT NULL UNIQUE, full_name TEXT NOT NULL, "
            "grade INTEGER NOT NULL)")


def list_students(search: str | None = None) -> list[dict]:
    return search_rows("students", ["full_name"], search)


def get_student(student_id: int) -> dict | None:
    return fetch_one("SELECT * FROM students WHERE id = ?", (student_id,))


def add_student(student_number: int, full_name: str, grade: int) -> dict:
    if len(str(student_number)) != 9:
        raise ValueError("Student number must be exactly 9 digits")
    if not 0 <= grade <= 100:
        raise ValueError("Grade must be from 0 to 100")
    return get_student(execute(
        "INSERT INTO students (student_number, full_name, grade) VALUES (?, ?, ?)",
        (student_number, full_name, grade)))


def update_student(student_id: int, full_name: str) -> dict | None:
    execute("UPDATE students SET full_name = ? WHERE id = ?", (full_name, student_id))
    return get_student(student_id)


def delete_student(student_id: int) -> bool:
    return execute("DELETE FROM students WHERE id = ?", (student_id,)) > 0
'''


def test_an_add_whose_rules_refuse_the_first_samples_gets_realistic_ones():
    # Third run of 8 December: add_student rightly refused student_number=1 and the
    # check reported "answered None without an error", which no answer could fix.
    assert executor.verify(database_task(), output(backend__database_py=STUDENTS_DATABASE)) is None
    always_refuses = STUDENTS_DATABASE.replace(
        '    if len(str(student_number)) != 9:', '    if True:')
    assert executor.verify(database_task(), output(backend__database_py=always_refuses)) is None
    returns_none = STUDENTS_DATABASE.replace("    return get_student(execute(", "    execute(")
    returns_none = returns_none.replace("(student_number, full_name, grade)))",
                                        "(student_number, full_name, grade))")
    problem = executor.verify(database_task(), output(backend__database_py=returns_none))
    assert "add_student(...) answered None without an error" in problem


def test_several_rows_in_one_execute_get_their_likely_cause():
    assert "for row in" in executor.hint(
        "TypeError: execute() takes from 1 to 2 positional arguments but 6 were given")


def test_an_answer_stuck_in_a_loop_is_not_applied_and_the_whole_file_is_asked(real_mode):
    # Fourth run of 8 December: 428 lines, 31 different; its patches then matched
    # 51 times and the task failed.
    looping = LLMResponse(
        text="SUMMARY: s\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\nx\n=======\n"
             + 'execute("INSERT INTO items (name) VALUES (?)", ("a",))\n' * 120,
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}), looping,
                      answer({"backend/main.py": GOOD_MAIN}))
    assert executor.execute(payload()).files[0].content == GOOD_MAIN
    assert executor.LOOPING in calls[2][-1]["content"]
    assert "whole corrected file" in calls[2][-1]["content"]
    assert not executor._looping(GOOD_DATABASE * 3)


def test_a_second_separator_line_closes_the_new_lines_and_never_lands_in_the_file():
    # Trial 2 of 8 December: "=======" instead of ">>>>>>> REPLACE" went into database.py.
    previous = DapTaskOutput(summary="s", files=[GeneratedFile(
        path="backend/main.py", content="a = 1\nb = 2\n")])
    text = ("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\na = 1\n"
            "=======\na = 3\n=======\n=== END PATCH ===\n")
    assert executor._read_patches(text, previous).files[0].content == "a = 3\nb = 2\n"


def test_a_patch_that_changes_nothing_is_sent_back_for_the_whole_file(real_mode):
    same = LLMResponse(
        text=("SUMMARY: fixed\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              f"{BROKEN_MAIN}=======\n{BROKEN_MAIN}>>>>>>> REPLACE\n=== END PATCH ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}), same,
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert "your PATCH changes nothing" in calls[2][-1]["content"]
    assert "whole corrected file" in calls[2][-1]["content"]


def test_a_comma_inside_a_long_sql_string_gets_its_likely_cause():
    assert "WITHOUT a comma" in executor.hint(
        "TypeError: execute() takes from 1 to 2 positional arguments but 4 were given")
    assert "without commas" in executor.hint("sqlite3.OperationalError: incomplete input")


def test_the_mount_line_written_as_a_decorator_is_repaired(real_mode):
    # Trial 3 of 8 December: "@app.mount(...)" as the last line, a syntax error.
    assert "\napp.mount(" in GOOD_MAIN
    decorated = GOOD_MAIN.replace("\napp.mount(", "\n@app.mount(")
    calls = real_mode(answer({"backend/main.py": decorated}))
    result = executor.execute(payload())
    assert len(calls) == 1
    assert "@app.mount(" not in result.files[0].content
    assert "\napp.mount(" in result.files[0].content


def test_a_database_function_called_without_its_module_gets_its_likely_cause():
    problem = "GET /api/stats fails: NameError: name 'list_items' is not defined"
    assert "call it as database.list_items(...)" in executor.name_hint(problem, payload())
    assert executor.name_hint("NameError: name 'nothing_here' is not defined", payload()) == ""


def test_python_functions_inside_sql_get_their_likely_cause():
    assert "no Python functions such as str()" in executor.hint(
        "sqlite3.OperationalError: no such function: str")


def test_a_task_sent_again_starts_with_more_variety(real_mode):
    real_mode(answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload().model_copy(update={"previous_errors": ["still wrong"]}))
    assert real_mode.temperatures == [executor.REPEAT_TEMPERATURE]


def test_closing_lines_without_their_last_equals_signs_are_still_read():
    # Trial 4 of 8 December: "=== END PATCH" (no "===") landed in main.py.
    previous = DapTaskOutput(summary="s", files=[GeneratedFile(
        path="backend/main.py", content="a = 1\nb = 2\n")])
    text = ("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\na = 1\n"
            "=======\na = 3\n>>>>>>> REPLACE\n=== END PATCH\n")
    assert executor._read_patches(text, previous).files[0].content == "a = 3\nb = 2\n"
    read = executor._read_answer("SUMMARY: s\n=== FILE: a.py ===\nx = 1\n=== END FILE\n",
                                 payload())
    assert read.files[0].content == "x = 1\n"


def test_the_database_check_runs_update_and_the_functions_without_arguments():
    # Trial 4 of 8 December: get_class_summary() read s["average"], update_student
    # wrote "UPDATE ... VALUES", add_student answered {"id": ...}; all passed the check.
    summary = STUDENTS_DATABASE + (
        "\n\ndef get_class_summary() -> dict:\n"
        "    students = fetch_all(\"SELECT * FROM students\")\n"
        "    return {\"average\": sum(s[\"average\"] for s in students)}\n")
    problem = executor.verify(database_task(), output(backend__database_py=summary))
    assert "get_class_summary() fails: KeyError: 'average'" in problem
    assert "compute other values" in executor.hint(problem)
    broken_update = STUDENTS_DATABASE.replace(
        '"UPDATE students SET full_name = ? WHERE id = ?"',
        '"UPDATE students SET full_name VALUES (?), WHERE id = ?"')
    problem = executor.verify(database_task(), output(backend__database_py=broken_update))
    assert "update_student(" in problem and "OperationalError" in problem
    assert "UPDATE <table> SET <column> = ?" in executor.hint(problem)
    only_id = STUDENTS_DATABASE.replace(
        "    return get_student(execute(", "    return {\"id\": execute(").replace(
        "(student_number, full_name, grade)))", "(student_number, full_name, grade))}")
    problem = executor.verify(database_task(), output(backend__database_py=only_id))
    assert "add_student(...) answers only {'id': " in problem

def test_a_missing_element_id_is_shown_as_the_html_to_write():
    # Trial 5 of 8 December: the page had only a script; three answers changed the
    # script alone, as the message did not say what to write.
    page = ('<script>document.getElementById("stat-total_students").textContent = 1;\n'
            'api("/api/items"); document.getElementById("list-items");</script>')
    problem = executor.check_frontend(page, GOOD_MAIN)
    assert "Write the elements in the HTML body" in problem
    assert '<span id="stat-total_students">0</span><small>Total students</small>' in problem
    assert '<div id="list-items"></div>' in problem

def test_the_test_mistakes_of_trial_6_get_their_likely_cause():
    assert "read its body with .json()" in executor.hint(
        "TypeError: object of type 'Response' has no len()")
    assert "read its body with .json()" in executor.hint(
        "TypeError: 'Response' object is not subscriptable")
    assert "use the \"id\" of the create answer" in executor.hint("E   assert 404 == 200")

def test_update_row_changes_the_given_columns_and_answers_the_row(tmp_path, monkeypatch):
    import importlib.util
    import shutil

    copy = shutil.copy(executor.prompts.TEMPLATE_DIR / "backend" / "db.py", tmp_path / "db.py")
    spec = importlib.util.spec_from_file_location("template_db", copy)
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "app.db")
    db.execute("CREATE TABLE students (id INTEGER PRIMARY KEY AUTOINCREMENT, "
               "full_name TEXT, grade INTEGER)")
    new_id = db.execute("INSERT INTO students (full_name, grade) VALUES (?, ?)", ("Ada", 40))
    row = db.update_row("students", new_id, {"grade": 90, "full_name": None})
    assert row == {"id": new_id, "full_name": "Ada", "grade": 90}
    assert db.update_row("students", 999, {"grade": 1}) is None


def test_an_update_with_keyword_fields_and_one_with_update_row_are_both_checked():
    # Trial 7 of 8 December: update_student(student_id, **kwargs) built
    # "UPDATE ... SET a, b VALUES (...)" and the check called it with no field.
    kwargs_update = STUDENTS_DATABASE.replace(
        "def update_student(student_id: int, full_name: str) -> dict | None:\n"
        '    execute("UPDATE students SET full_name = ? WHERE id = ?", (full_name, student_id))',
        "def update_student(student_id: int, **kwargs) -> dict | None:\n"
        "    if kwargs:\n"
        '        execute(f"UPDATE students SET {\', \'.join(kwargs)} VALUES (?)", '
        "tuple(kwargs.values()))")
    assert "**kwargs" in kwargs_update
    problem = executor.verify(database_task(), output(backend__database_py=kwargs_update))
    assert "update_student(" in problem and "OperationalError" in problem
    with_helper = STUDENTS_DATABASE.replace(
        '    execute("UPDATE students SET full_name = ? WHERE id = ?", (full_name, student_id))\n'
        "    return get_student(student_id)",
        '    return update_row("students", student_id, {"full_name": full_name})').replace(
        "fetch_one, search_rows\n", "fetch_one, search_rows, update_row\n")
    assert "update_row(" in with_helper
    assert executor.verify(database_task(), output(backend__database_py=with_helper)) is None


def test_tests_that_expect_one_status_for_refused_input_accept_both():
    # Trial 7 of 8 December: four tests asserted 400 where the request model said 422.
    tests = output(tests__test_app_py="assert r.status_code == 400\nassert r.status_code == 422\n"
                   "assert r.status_code == 201\n")
    executor.repair_known_mistakes(tests)
    assert tests.files[0].content == ("assert r.status_code in (400, 422)\n"
                                      "assert r.status_code in (400, 422)\n"
                                      "assert r.status_code == 201\n")

def test_an_earlier_answer_with_some_failing_tests_is_kept_when_later_ones_break(real_mode):
    # Trial 8 of 8 December: 12 of 16 tests passed, the corrections were unusable
    # patches, and the whole group (then the task) was thrown away.
    tests = MOCK_FILES["tests/test_app.py"] + FAILING_TEST
    unusable = LLMResponse(
        text=("SUMMARY: p\n=== PATCH: tests/test_app.py ===\n<<<<<<< SEARCH\n"
              "not in the file at all\n=======\nx = 1\n>>>>>>> REPLACE\n=== END PATCH ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    rounds = executor.TEST_FIX_ROUNDS
    groups = len(executor.prompts.TESTING_GROUPS)
    real_mode(*([answer({"tests/test_app.py": tests})] + [unusable] * rounds) * groups)
    result = executor.execute(make_testing_payload())
    assert "def test_a_route_that_does_not_exist" not in result.files[0].content
    assert result.summary == f"testing task: {groups} of {groups} groups of tests written"

def test_a_page_that_kept_the_empty_template_body_is_sent_back_for_the_whole_file(real_mode):
    # Trials 5 and 9: the placeholder comment stayed, only the script was written.
    empty = ('<div class="content">\n  <p id="message"></p>\n'
             "  <!-- the stats, then one section per record type -->\n</div>\n"
             '<script>api("/api/items");</script>\n')
    problem = executor.check_frontend(empty, GOOD_MAIN)
    assert "the page body is still empty" in problem
    written = empty.replace("-->\n</div>", '-->\n  <div class="stats"></div>\n</div>')
    assert executor.check_frontend(written, GOOD_MAIN) is None
    calls = real_mode(answer({"frontend/index.html": empty}),
                      answer({"frontend/index.html": MOCK_FILES["frontend/index.html"]}))
    executor.execute(frontend_task())
    assert "the page body is still empty" in calls[1][-1]["content"]
    assert "whole corrected file" in calls[1][-1]["content"]


def test_a_search_part_without_its_separator_asks_for_the_whole_file(real_mode):
    # Trial 9: twice "<<<<<<< SEARCH" with the whole page under it and no "=======".
    no_separator = LLMResponse(
        text=("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\n"
              f"{GOOD_MAIN}=== END PATCH ===\n"),
        prompt_tokens=1, completion_tokens=1, duration_ms=1)
    calls = real_mode(answer({"backend/main.py": BROKEN_MAIN}), no_separator,
                      answer({"backend/main.py": GOOD_MAIN}))
    executor.execute(payload())
    assert "has no ======= line" in calls[2][-1]["content"]
    assert "whole corrected file" in calls[2][-1]["content"]

def test_db_completes_a_create_table_and_knows_regexp(tmp_path, monkeypatch):
    # Trial 11 of 9 December: the last ")" of CREATE TABLE was missing again
    # ("incomplete input"), and a CHECK used REGEXP, which SQLite does not have.
    import importlib.util
    import shutil
    import sqlite3

    copy = shutil.copy(executor.prompts.TEMPLATE_DIR / "backend" / "db.py", tmp_path / "db.py")
    spec = importlib.util.spec_from_file_location("template_db", copy)
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "app.db")
    db.execute("CREATE TABLE IF NOT EXISTS technicians (id INTEGER PRIMARY KEY, "
               "phone TEXT CHECK (length(phone) = 10 AND phone REGEXP '^[0-9]+$')")
    assert db.execute("INSERT INTO technicians (phone) VALUES (?)", ("0123456789",)) == 1
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO technicians (phone) VALUES (?)", ("01234abcde",))

def test_the_schema_mistakes_of_trial_12_are_handled():
    assert "phone REGEXP" in executor.hint('sqlite3.OperationalError: near "(": syntax error')
    assert "Leave that link empty" in executor.hint(
        "sqlite3.OperationalError: no such table: main.technicians")
    assert "does not create" in executor.hint("no such table: tasks")
    assert "one value per ?" in executor.hint(
        "sqlite3.ProgrammingError: Incorrect number of bindings supplied.")
    previous = DapTaskOutput(summary="s", files=[GeneratedFile(
        path="backend/main.py", content="a = 1\nb = 2\n")])
    text = ("SUMMARY: p\n=== PATCH: backend/main.py ===\n<<<<<<< SEARCH\na = 1\n"
            "=======\na = 3\n<<<<<<< REPLACE\n=== END PATCH ===\n")
    assert executor._read_patches(text, previous).files[0].content == "a = 3\nb = 2\n"


def test_a_group_keeps_at_most_five_new_tests_and_a_failure_of_the_app_stays():
    # Shopping List of 9 December: 16 tests in a group that asked for 4.
    many = "".join(f"\n\ndef test_number_{i}():\n    assert True\n" for i in range(8))
    kept = "def test_old():\n    assert True\n"
    files = output(tests__test_app_py=kept + many)
    executor.cap_new_tests(files, kept, executor.MAX_NEW_TESTS)
    content = files.files[0].content
    assert "def test_old" in content and "def test_number_4" in content
    assert "def test_number_5" not in content and "def test_number_7" not in content
    problem = (f"{executor.TESTS_FAIL}: 1 of 2 pass.\nFAILED tests/test_app.py::test_number_0 - x\n"
               "The application itself fails, not the tests (backend/database.py ...).")
    assert executor.drop_failing_new_tests(files, problem, kept) == 0
    assert executor.drop_failing_new_tests(
        files, problem.replace("The application itself fails", "Fix the tests"), kept) == 1
    assert "def test_number_0" not in files.files[0].content
    assert executor.drop_failing_new_tests(files, "FAILED tests/test_app.py::test_old", kept) == 0


def test_the_database_check_passes_a_field_called_name_by_keyword():
    # Trial 16 of 9 December: update_contact(contact_id, **fields) with a "name" field
    # crashed the check itself ("call() got multiple values for argument 'name'").
    database = MOCK_FILES["backend/database.py"].replace(
        'def update_item(item_id: int, name: str) -> dict | None:\n'
        '    execute("UPDATE items SET name = ? WHERE id = ?", (name, item_id))',
        'def update_item(item_id: int, **fields) -> dict | None:\n'
        '    execute("UPDATE items SET name = ? WHERE id = ?", (fields["name"], item_id))')
    assert "**fields" in database
    task = payload("database", targets=("backend/database.py",), deps=())
    assert executor.verify(task, output(backend__database_py=database)) is None


def test_a_list_route_must_answer_the_list_itself():
    # Trial 17 of 9 December: GET /api/contacts answered {"contacts": [...]}, and the
    # page, the search and the acceptance check all failed on it.
    wrapped = GOOD_MAIN.replace(
        "def list_items(search: str | None = None) -> list[dict]:\n"
        "    return database.list_items(search)",
        "def list_items(search: str | None = None) -> dict:\n"
        "    return {\"items\": database.list_items(search)}")
    assert wrapped != GOOD_MAIN
    problem = executor.verify(payload(), output(backend__main_py=wrapped))
    assert "GET /api/items answers an object with the keys ['items'], not a list" in problem
    assert executor.verify(payload(), output(backend__main_py=GOOD_MAIN)) is None


def test_an_add_function_written_with_insert_row_passes_and_update_row_gets_a_hint():
    # Trial 18 of 9 December: add_bookmark was written as update_row("bookmarks", 0, ...).
    base = MOCK_FILES["backend/database.py"].replace(
        "from backend.db import connect, execute, fetch_all, fetch_one",
        "from backend.db import connect, execute, fetch_all, fetch_one, insert_row, update_row")
    old = ('def add_item(name: str) -> dict:\n'
           '    return get_item(execute("INSERT INTO items (name) VALUES (?)", (name,)))')
    assert old in base
    task = payload("database", targets=("backend/database.py",), deps=())
    good = base.replace(old, 'def add_item(name: str) -> dict:\n'
                             '    return insert_row("items", {"name": name})')
    assert executor.verify(task, output(backend__database_py=good)) is None
    wrong = base.replace(old, 'def add_item(name: str) -> dict:\n'
                              '    return update_row("items", 0, {"name": name})')
    problem = executor.verify(task, output(backend__database_py=wrong))
    assert "answered None without an error" in problem
    assert 'insert_row("<things>"' in executor.hint(problem)


FIELD_PAGE = '''<!doctype html><html><body>
<!-- a hidden <input name="id"> keeps the record id -->
<form id="form-items"><input name="id" type="hidden"><input name="name"></form>
<script>
  const idInput = document.getElementById("id");
</script></body></html>
'''


def test_a_named_field_gets_the_id_the_script_looks_it_up_by():
    # Plant Log of 9 December: three answers read <input name="id"> with getElementById("id").
    repaired = executor.repair_field_ids(FIELD_PAGE)
    assert '<input id="id" name="id" type="hidden">' in repaired
    assert '<!-- a hidden <input name="id"> keeps' in repaired  # the comment stays
    assert executor.check_frontend(repaired, GOOD_MAIN) is None


def test_two_fields_of_one_name_get_a_hint_instead_of_a_repair():
    page = FIELD_PAGE.replace("</form>", '</form><form id="f2"><input name="id"></form>')
    assert executor.repair_field_ids(page) == page
    problem = executor.check_frontend(page, GOOD_MAIN)
    assert 'give it id="id" too, or read it as form.elements.id' in problem
