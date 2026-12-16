"""Runs before any test module is imported.

Keeps tests away from the real database (data/dap.db) and from a real LLM.
"""

import atexit
import os
from pathlib import Path

# One database file per test run: two pytest processes at the same time (two
# members, two agents, a CI run next to a local one) used to share data/test.db,
# delete each other's tables at import and fail with "attempt to write a readonly
# database". Subprocesses of the tests inherit DATABASE_URL and use the same file;
# it is removed when the run ends.
TEST_DB = Path("data") / f"test-{os.getpid()}.db"
TEST_DB.parent.mkdir(exist_ok=True)
TEST_DB.unlink(missing_ok=True)
atexit.register(TEST_DB.unlink, missing_ok=True)

os.environ["DATABASE_URL"] = f"sqlite:///./{TEST_DB.as_posix()}"
os.environ["LLM_MOCK"] = "1"
# The tests must not inherit the operator's .env choices: RUN_MODE changes the
# order tasks run in (parallel starts testing while frontend still runs), which
# makes payload-order tests flaky. The parallel test sets it itself with
# monkeypatch; load_dotenv cannot override an existing variable.
os.environ["RUN_MODE"] = "sequential"

import httpx  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture
def master_http() -> httpx.Client:
    """A real httpx.Client whose requests go to the master app, without a network.

    Workers and scripts use httpx; FastAPI's TestClient is built on httpx2, whose
    errors are not httpx errors, so TestClient cannot stand in for their client.
    """
    from fastapi.testclient import TestClient

    from dap.master.main import app

    master = TestClient(app)

    def forward(request: httpx.Request) -> httpx.Response:
        answer = master.request(
            request.method, request.url.raw_path.decode(),
            content=request.content, headers=dict(request.headers),
        )
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(forward))
