import uuid

import pytest
from fastapi.testclient import TestClient

from dap.master.api import projects
from dap.master.core import decomposer
from dap.master.main import app
from dap.shared.enums import SPRINT1_TASK_TYPES
from dap.shared.schemas import Project, Task

client = TestClient(app)

BODY = {"name": "Library", "requirement_text": "A library app where members borrow and return books."}


def _create() -> dict:
    response = client.post("/api/v1/projects", json=BODY)
    assert response.status_code == 201
    return response.json()


def test_create_project_returns_contract_project():
    project = Project.model_validate(_create())
    assert project.status == "created"
    uuid.UUID(project.id, version=4)


@pytest.mark.parametrize("body", [
    {"name": "x", "requirement_text": "short"},
    {"name": "x"},
    {"name": "x", "requirement_text": "x" * 40, "style": "neon"},  # unknown style
])
def test_create_project_rejects_bad_body(body):
    assert client.post("/api/v1/projects", json=body).status_code == 422


def test_create_project_keeps_the_chosen_visual_style():
    body = client.post("/api/v1/projects", json={
        "name": "styled", "requirement_text": "x" * 40, "style": "forest"}).json()
    assert body["style"] == "forest"


def test_list_and_get_project():
    created = _create()
    listed = client.get("/api/v1/projects").json()
    assert created["id"] in [p["id"] for p in listed]
    assert client.get(f"/api/v1/projects/{created['id']}").json()["id"] == created["id"]


def test_unknown_project_gives_404():
    missing = str(uuid.uuid4())
    for method, path in [("get", ""), ("get", "/tasks"), ("post", "/decompose")]:
        response = getattr(client, method)(f"/api/v1/projects/{missing}{path}")
        assert response.status_code == 404
        assert "detail" in response.json()


def test_new_project_has_no_tasks():
    project = _create()
    assert client.get(f"/api/v1/projects/{project['id']}/tasks").json() == []


def test_decompose_stores_cards_with_dependencies():
    project = _create()
    response = client.post(f"/api/v1/projects/{project['id']}/decompose")
    assert response.status_code == 200
    tasks = [Task.model_validate(t) for t in response.json()]
    assert len(tasks) == 7
    assert {t.type for t in tasks} == set(SPRINT1_TASK_TYPES)
    ids = {t.id for t in tasks}
    assert all(set(t.depends_on) <= ids for t in tasks)
    assert any(t.depends_on for t in tasks)
    assert all(t.project_id == project["id"] and t.status == "pending" for t in tasks)
    assert all(t.target_files for t in tasks)

    stored = client.get(f"/api/v1/projects/{project['id']}/tasks").json()
    assert {t["id"] for t in stored} == ids
    detail = client.get(f"/api/v1/projects/{project['id']}").json()
    assert detail["status"] == "in_progress"
    assert detail["reflection"] is not None  # the brief of the reflection round


def test_decompose_twice_returns_existing_tasks():
    project = _create()
    first = client.post(f"/api/v1/projects/{project['id']}/decompose").json()
    second = client.post(f"/api/v1/projects/{project['id']}/decompose").json()
    assert {t["id"] for t in second} == {t["id"] for t in first}
    assert len(client.get(f"/api/v1/projects/{project['id']}/tasks").json()) == 7


def test_unreachable_model_fails_project_with_502(monkeypatch):
    def down(requirement_text, style="modern", features=None):
        raise RuntimeError("LLM did not answer")

    monkeypatch.setattr(projects.decomposer, "decompose_with_brief", down)
    project = _create()
    response = client.post(f"/api/v1/projects/{project['id']}/decompose")
    assert response.status_code == 502
    assert "LLM did not answer" in response.json()["detail"]
    assert client.get(f"/api/v1/projects/{project['id']}").json()["status"] == "failed"
    assert client.get(f"/api/v1/projects/{project['id']}/tasks").json() == []


def test_decompose_end_to_end_uses_mock_llm():
    assert decomposer.chat.__module__ == "dap.shared.llm_client"
    project = _create()
    tasks = client.post(f"/api/v1/projects/{project['id']}/decompose").json()
    assert [t["title"] for t in tasks]


# ---------------------------------------------------------------- /assign


def _register(agent_id, coding, reasoning, context, role=None):
    from dap.master.db import repositories
    from dap.shared.schemas import AgentRegister, Capabilities

    return repositories.upsert_agent(AgentRegister(
        agent_id=agent_id, name=agent_id, owner="t", role_hint=role, model="m",
        capabilities=Capabilities(coding=coding, reasoning=reasoning, context=context),
    ))


def _only(monkeypatch, agents):
    monkeypatch.setattr(projects.repositories, "list_agents", lambda: agents)


def test_assign_without_tasks_gives_409():
    project = _create()
    response = client.post(f"/api/v1/projects/{project['id']}/assign")
    assert response.status_code == 409
    assert "detail" in response.json()


def test_assign_unknown_project_gives_404():
    assert client.post(f"/api/v1/projects/{uuid.uuid4()}/assign").status_code == 404


def test_assign_fills_agent_and_reason(monkeypatch):
    agents = [_register("assign-a", 90, 80, 70), _register("assign-b", 60, 60, 60)]
    _only(monkeypatch, agents)
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    response = client.post(f"/api/v1/projects/{project['id']}/assign")
    assert response.status_code == 200
    tasks = [Task.model_validate(t) for t in response.json()]
    assert len(tasks) == 7
    for task in tasks:
        assert task.status == "assigned"
        assert task.assigned_agent_id in {"assign-a", "assign-b"}
        assert task.assignment_reason.startswith("S=")


def test_assign_spreads_load_over_agents(monkeypatch):
    agents = [_register("load-a", 80, 80, 80), _register("load-b", 79, 79, 79)]
    _only(monkeypatch, agents)
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    tasks = client.post(f"/api/v1/projects/{project['id']}/assign").json()
    assert {t["assigned_agent_id"] for t in tasks} == {"load-a", "load-b"}


def test_assign_without_candidates_keeps_tasks_pending(monkeypatch):
    _only(monkeypatch, [])
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    tasks = client.post(f"/api/v1/projects/{project['id']}/assign").json()
    assert all(t["status"] == "pending" and t["assigned_agent_id"] is None for t in tasks)


def test_assign_twice_does_not_reassign(monkeypatch):
    _only(monkeypatch, [_register("twice-a", 80, 80, 80)])
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    first = client.post(f"/api/v1/projects/{project['id']}/assign").json()
    second = client.post(f"/api/v1/projects/{project['id']}/assign").json()
    key = lambda t: t["id"]
    assert sorted(first, key=key) == sorted(second, key=key)


def test_assign_skips_agents_without_a_recent_heartbeat(monkeypatch):
    from dap.master.db import repositories

    _register("stale-a", 90, 90, 90)
    monkeypatch.setenv("HEARTBEAT_TIMEOUT_SEC", "0")  # every heartbeat is now too old
    pid = _create()["id"]
    client.post(f"/api/v1/projects/{pid}/decompose")
    tasks = client.post(f"/api/v1/projects/{pid}/assign").json()
    assert all(t["assigned_agent_id"] is None and t["status"] == "pending" for t in tasks)
    assert repositories.get_agent("stale-a").status == "offline"


# ------------------------------------------- metrics, map and the escalation ladder


def test_metrics_and_map_of_a_project():
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    metrics = client.get(f"/api/v1/projects/{project['id']}/metrics").json()
    assert metrics["totals"]["tasks"] == 7
    assert len(metrics["tasks"]) == 7
    assert all(row["attempt"] == 0 and row["tokens_used"] == 0 for row in metrics["tasks"])
    assert client.get(f"/api/v1/projects/{project['id']}/map").json() == {"map": ""}


def test_escalate_creates_a_revision_task_from_the_failed_steps(monkeypatch):
    from dap.master.db import repositories
    from dap.shared.enums import TaskStatus

    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    tasks = client.get(f"/api/v1/projects/{project['id']}/tasks").json()
    repositories.set_task_status(tasks[0]["id"], TaskStatus.FAILED)
    started = []
    monkeypatch.setattr(projects.orchestrator, "start_run",
                        lambda pid: started.append(pid) or True)
    response = client.post(f"/api/v1/projects/{project['id']}/escalate")
    assert response.status_code == 202
    assert started == [project["id"]]
    after = client.get(f"/api/v1/projects/{project['id']}/tasks").json()
    revision = [task for task in after if task["type"] == "revision"]
    assert len(revision) == 1
    assert tasks[0]["title"] in revision[0]["description"]


def test_escalate_without_a_failed_step_is_refused():
    project = _create()
    client.post(f"/api/v1/projects/{project['id']}/decompose")
    response = client.post(f"/api/v1/projects/{project['id']}/escalate")
    assert response.status_code == 409


# ------------------------------------------------------- feature packs


def test_creating_a_project_with_features_stores_them():
    response = client.post("/api/v1/projects", json={**BODY, "features": ["auth", "csv_export"]})
    assert response.status_code == 201
    assert response.json()["features"] == ["auth", "csv_export"]
    stored = client.get(f"/api/v1/projects/{response.json()['id']}").json()
    assert stored["features"] == ["auth", "csv_export"]


def test_unknown_or_unbacked_feature_is_refused():
    assert client.post("/api/v1/projects", json={**BODY, "features": ["nope"]}).status_code == 400
    assert client.post("/api/v1/projects", json={**BODY, "features": ["roles"]}).status_code == 400


def test_the_features_endpoint_lists_the_packs():
    response = client.get("/api/v1/projects/features")
    assert response.status_code == 200
    assert any(pack["id"] == "auth" for pack in response.json())


def test_the_feature_files_are_installed_once(tmp_path, monkeypatch):
    from dap.master.core import features, integrator

    monkeypatch.setattr(integrator, "WORKSPACE_ROOT", tmp_path / "workspace")
    project = client.post("/api/v1/projects", json={**BODY, "features": ["auth"]}).json()
    assert "backend/auth.py" in features.install(project["id"])
    folder = integrator.project_dir(project["id"])
    path = folder / "backend" / "auth.py"
    path.write_text("changed", encoding="utf-8")
    assert features.install(project["id"]) == []  # never overwrites
    assert path.read_text(encoding="utf-8") == "changed"
