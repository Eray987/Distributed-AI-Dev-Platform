"""Ready test setup of the generated application. Not written by the agents.

Every test gets a fresh database file of its own (never app.db) with only the
sample records of init_db(), and the
`client` fixture, so a test may use the `client` of test_app.py directly or ask
for it as a parameter:

    def test_add(client):
        assert client.post("/api/<things>", json={...}).status_code == 201
"""

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the application folder

from backend import db  # noqa: E402

db.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"  # before the app creates its tables

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def tables(tmp_path) -> None:
    """Every test starts with a fresh database: the tables and only the sample records
    of init_db(), so ids, counts and unique values do not depend on the other tests
    (trial 8 of 8 December: /api/students/1 answered 404 and a count of 5 was 7 after
    earlier tests had deleted and added records)."""
    from backend import database

    db.DB_PATH = tmp_path / "test.db"
    database.init_db()
