"""The master's acceptance check of a generated application (dap/master/core/acceptance.py)."""

import shutil

import pytest

from dap.master.core import acceptance, integrator
from dap.worker.executor import MOCK_FILES

APP_HEAD = '''from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from backend import database

app = FastAPI()
database.init_db()


@app.get("/api/stats")
def stats() -> dict:
    return {"items": len(database.list_items())}
'''
APP_TAIL = '''
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True))
'''


def make_app(tmp_path, **files):
    """The template filled with the mock files; files replaces some of them."""
    folder = tmp_path / "app"
    shutil.copytree(integrator.TEMPLATE_DIR, folder)
    for path, content in {**MOCK_FILES, **files}.items():
        (folder / path).write_text(content, encoding="utf-8")
    return folder


def results_by_step(report, record):
    return {c["step"]: c["result"] for c in report["checks"] if c["record"] == record}


def test_the_mock_application_passes_every_check(tmp_path):
    folder = make_app(tmp_path)
    report = acceptance.run(folder, ["items"])
    assert report["started"] is True
    assert report["failed"] == 0, report["checks"]
    assert results_by_step(report, "items") == {
        "list": "pass", "search": "pass", "create": "pass", "get": "pass",
        "update": "pass", "delete": "pass", "gone": "pass"}
    assert report["summary"] == f"{report['passed']} of {report['passed']} checks passed"
    assert not (folder / "app.db").exists()  # it ran on a copy


def test_an_application_that_does_not_load_has_not_started(tmp_path):
    folder = make_app(tmp_path, **{"backend/main.py": "from backend import nothing_here\n"})
    report = acceptance.run(folder, [])
    assert report["started"] is False
    assert "ImportError" in report["error"]
    assert report["summary"] == "the application does not start"


def test_a_rule_saying_no_is_not_a_failure_and_missing_records_fail(tmp_path):
    main = APP_HEAD + '''
class ItemIn(BaseModel):
    name: str


@app.get("/api/items")
def list_items(search: str | None = None) -> list[dict]:
    return database.list_items(search)


@app.post("/api/items", status_code=201)
def add_item(item: ItemIn) -> dict:
    raise HTTPException(status_code=400, detail="The shop is closed")
''' + APP_TAIL
    report = acceptance.run(make_app(tmp_path, **{"backend/main.py": main}), ["items", "loans"])
    steps = results_by_step(report, "items")
    assert steps["create"] == "rule"
    assert steps["get"] == steps["gone"] == "skipped"
    assert results_by_step(report, "loans") == {"routes": "fail"}
    assert report["rules"] == 1


def test_expected_records_come_from_the_decomposer_line():
    class T:
        description = "Build it.\nRecords: books, Loan Items. This task covers all of them."
    assert acceptance.expected_records([T()]) == ["books", "loan_items"]
    T.description = "no list"
    assert acceptance.expected_records([T()]) == []


def test_a_create_refused_by_a_rule_is_tried_again_with_realistic_values(tmp_path):
    # Trial 6 of 8 December: "Student number must be exactly 9 digits" refused the
    # made-up values, and get, update and delete were never tried.
    main = APP_HEAD + '''
class ItemIn(BaseModel):
    name: str
    item_number: str
    grade: int = Field(ge=0, le=100)


@app.get("/api/items")
def list_items(search: str | None = None) -> list[dict]:
    return database.list_items(search)


@app.post("/api/items", status_code=201)
def add_item(item: ItemIn) -> dict:
    if not (item.item_number.isdigit() and len(item.item_number) == 9) or item.grade < 10:
        raise HTTPException(status_code=400, detail="Item number must be exactly 9 digits")
    return database.add_item(item.name)
''' + APP_TAIL
    main = main.replace("from pydantic import BaseModel", "from pydantic import BaseModel, Field")
    report = acceptance.run(make_app(tmp_path, **{"backend/main.py": main}), ["items"])
    creates = [c for c in report["checks"] if c["step"] == "create"]
    assert [c["result"] for c in creates] == ["pass"], creates

def test_a_record_the_plan_names_in_the_singular_matches_its_plural_route(tmp_path):
    # Trial 7 of 8 December: "Records: student" and /api/students failed "routes",
    # and the repair task that followed had nothing it could fix.
    report = acceptance.run(make_app(tmp_path), ["item"])
    assert report["failed"] == 0, report["checks"]
    assert "routes" not in results_by_step(report, "item")

def test_a_field_with_a_pattern_gets_a_value_that_fits_it(tmp_path):
    # Trial 15 of 9 December: the backend gave the phone number the pattern
    # ^\d{3}-\d{4}$, and every made-up value was refused with 422.
    main = APP_HEAD + r"""
class ItemIn(BaseModel):
    name: str
    phone: str = Field(pattern=r"^\d{3}-\d{4}$")
    code: str = Field(pattern=r"^[A-Z]{2}\d+$")


@app.get("/api/items")
def list_items(search: str | None = None) -> list[dict]:
    return database.list_items(search)


@app.post("/api/items", status_code=201)
def add_item(item: ItemIn) -> dict:
    return database.add_item(item.name)
""" + APP_TAIL
    main = main.replace("from pydantic import BaseModel", "from pydantic import BaseModel, Field")
    report = acceptance.run(make_app(tmp_path, **{"backend/main.py": main}), ["items"])
    assert results_by_step(report, "items")["create"] == "pass", report["checks"]


def test_an_answer_that_is_not_json_fails_one_check_and_the_rest_still_run(tmp_path):
    folder = make_app(tmp_path)
    main = (folder / "backend" / "main.py").read_text()
    main = main.replace(
        'app = FastAPI(title="Generated app")',
        'app = FastAPI(title="Generated app")\n'
        'from fastapi.responses import PlainTextResponse\n\n'
        '@app.get("/api/notes")\ndef notes():\n    return PlainTextResponse("ok")\n')
    (folder / "backend" / "main.py").write_text(main)
    report = acceptance.run(folder, ["items", "notes"])
    assert report["started"] is True  # not "does not start": the check must not crash
    assert results_by_step(report, "notes")["list"] == "fail"
    assert results_by_step(report, "items")["delete"] == "pass"


def test_a_page_that_shadows_lib_or_hides_a_section_fails(tmp_path):
    html = MOCK_FILES["frontend/index.html"].replace(
        "</body>",
        '<section id="section-extra"></section>'
        '<script>function showMessage(message) { showMessage(message); }</script></body>')
    report = acceptance.run(make_app(tmp_path, **{"frontend/index.html": html}), ["items"])
    page = [c["detail"] for c in report["checks"] if c["record"] is None and c["step"] == "page"]
    assert "the page defines showMessage again: lib.js already provides it" in page
    assert '<nav id="nav"> has no link to #section-extra: the section stays hidden' in page


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_a_page_with_a_javascript_syntax_error_fails(tmp_path):
    html = MOCK_FILES["frontend/index.html"].replace(
        "</body>", "<script>function broken() { await load(); }</script></body>")
    report = acceptance.run(make_app(tmp_path, **{"frontend/index.html": html}), ["items"])
    page = [c["detail"] for c in report["checks"] if c["record"] is None and c["step"] == "page"]
    assert any("JavaScript syntax error" in detail for detail in page), page
