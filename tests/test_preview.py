"""Open the app: the master runs a generated application (dap/master/core/preview.py)."""

import shutil
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from dap.master.core import integrator, preview
from dap.master.main import app
from dap.worker.executor import MOCK_FILES


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path / "workspace")

    def make(project_id: str, **files) -> None:
        folder = integrator.project_dir(project_id)
        shutil.copytree(integrator.TEMPLATE_DIR, folder)
        for path, content in {**MOCK_FILES, **files}.items():
            (folder / path).write_text(content, encoding="utf-8")

    yield make
    preview.stop()


def test_each_project_gets_its_own_port_and_keeps_running(workspace):
    """Opening a second project must not replace the first in its browser tab:
    with one shared port every tab pointed at the newest application (Hamza's
    restart report). Now every project answers on a port of its own."""
    workspace("first")
    workspace("second")
    first, second = free_port(), free_port()
    assert preview.start("first", first) == first
    assert preview.running() == "first"
    assert preview.start("second", second) == second
    assert preview.running() == "second"
    # both applications stay open, each on its own port
    assert httpx.get(f"http://127.0.0.1:{first}/api/items").status_code == 200
    assert httpx.get(f"http://127.0.0.1:{second}/api/stats").status_code == 200
    # reopening a project answers with the port it already runs on, without a restart
    assert preview.start("first", first) == first
    assert preview.port_of("first") == first
    assert preview.port_of("second") == second
    preview.stop()
    assert preview.running() is None
    assert preview.port_of("first") is None


def _port_answers(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


def test_the_next_port_skips_a_taken_one(workspace):
    """A port something already answers on (an orphan of an earlier master run)
    is skipped instead of failing the request or serving the wrong application."""
    import subprocess as _sp
    import sys as _sys
    import time as _time

    workspace("taken")
    workspace("project")
    busy = free_port()
    orphan = _sp.Popen([_sys.executable, "-m", "http.server", str(busy)],
                       stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    try:
        end = _time.monotonic() + 10
        while _time.monotonic() < end and not _port_answers(busy):
            _time.sleep(0.1)
        port = preview.start("project", busy)
        assert port != busy
        assert httpx.get(f"http://127.0.0.1:{port}/api/items").status_code == 200
    finally:
        preview.stop()
        orphan.terminate()
        orphan.wait(5)


def test_an_app_that_does_not_start_says_why(workspace):
    workspace("broken", **{"backend/main.py": "from backend import nothing_here\n"})
    with pytest.raises(preview.PreviewError, match="ImportError"):
        preview.start("broken", free_port())
    assert preview.running() is None


def test_a_project_without_backend_has_nothing_to_open(workspace):
    integrator.project_dir("empty").mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        preview.start("empty", free_port())


def test_the_endpoint_answers_with_the_port(monkeypatch):
    client = TestClient(app)
    pid = client.post("/api/v1/projects", json={
        "name": "Preview", "requirement_text": "A small app with items to list and add."}).json()["id"]
    monkeypatch.setattr(preview, "start", lambda project_id: 8100)
    assert client.post(f"/api/v1/projects/{pid}/preview").json() == {"project_id": pid, "port": 8100}

    def missing(project_id):
        raise FileNotFoundError("the project has no backend/main.py yet")

    monkeypatch.setattr(preview, "start", missing)
    answer = client.post(f"/api/v1/projects/{pid}/preview")
    assert answer.status_code == 409
    assert "backend/main.py" in answer.json()["detail"]
    assert client.post("/api/v1/projects/no-such-project/preview").status_code == 404


def test_startup_stops_the_preview_servers_of_an_earlier_run(tmp_path, monkeypatch):
    """A killed master leaves its uvicorn children serving old applications; the
    master startup must stop them, or every old project gets a second copy and
    stale RAM waste (Hamza's restart report)."""
    import subprocess as _sp
    import sys as _sys
    import time as _time
    from pathlib import Path as _Path

    if not _Path("/proc").is_dir():
        pytest.skip("only meaningful where /proc exists (Linux)")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "leftover"
    project.mkdir()
    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", workspace)
    # a fake orphan: sleeps for a minute, its argv names our exact uvicorn call,
    # its working directory is the project folder of an old master run
    orphan = _sp.Popen(
        [_sys.executable, "-c", "import time; time.sleep(60)",
         "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8123"],
        cwd=project, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    try:
        end = _time.monotonic() + 5
        while _time.monotonic() < end and not orphan.poll():
            _time.sleep(0.1)  # give /proc/<pid>/cwd time to point at the folder
        assert preview.cleanup_orphans() == 1
        assert orphan.wait(5) is not None, "the orphan of the old run must be stopped"
        assert preview.cleanup_orphans() == 0  # a second sweep finds nothing
    finally:
        if orphan.poll() is None:
            orphan.terminate()


def test_at_most_five_previews_stay_alive_the_oldest_is_stopped(workspace):
    """Every project keeps its application - but the master must not collect an
    uvicorn process per project: beyond MAX_LIVE_PREVIEWS the oldest is stopped."""
    import time as _time

    names = [f"p{i}" for i in range(6)]
    for name in names:
        workspace(name)
    ports = {}
    for name in names:
        ports[name] = preview.start(name, free_port())
        _time.sleep(0.05)
    assert len(preview._previews) == 5  # the cap
    assert preview.port_of("p0") is None  # the oldest was stopped (LRU)
    assert preview.port_of("p1") == ports["p1"]
    # the still-live applications answer, each on its own port
    assert httpx.get(f"http://127.0.0.1:{ports['p5']}/api/items").status_code == 200
    preview.stop()
