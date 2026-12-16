"""The master's deterministic gate: compile and import block, failing tests do not."""

import pytest

from dap.master.core import gate, integrator
from dap.shared.schemas import GeneratedFile


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path / "workspace")
    integrator.prepare("p1")  # a copy of the real template
    return "p1"


def test_a_syntax_error_blocks_the_commit(workspace):
    report = gate.check(workspace, [GeneratedFile(path="backend/database.py",
                                                  content="def broken(:\n    pass\n")])
    assert report["ok"] is False
    assert any(not check["ok"] and check["name"] == "compile backend/database.py"
               for check in report["checks"])


def test_a_module_that_fails_at_import_blocks_the_commit(workspace):
    report = gate.check(workspace, [GeneratedFile(
        path="backend/extra.py", content="raise RuntimeError('boom at import')\n")])
    assert report["ok"] is False
    failed = [check for check in report["checks"] if not check["ok"]]
    assert failed and failed[0]["name"] == "import backend.extra"
    assert "boom at import" in failed[0]["detail"]


def test_valid_files_pass_and_a_failing_test_is_only_reported(workspace):
    tests = ("def test_ok():\n    assert True\n\n"
             "def test_bad():\n    assert 1 == 2\n")
    report = gate.check(workspace, [GeneratedFile(path="tests/test_app.py", content=tests)])
    assert report["ok"] is True  # a failing test states a requirement: it does not block
    assert report["tests"]["ran"] is True
    assert report["tests"]["ok"] is False
    assert report["tests"]["passed"] == 1
    assert report["tests"]["failed"] == 1
