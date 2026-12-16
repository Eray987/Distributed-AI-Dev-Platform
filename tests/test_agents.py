from fastapi.testclient import TestClient

from dap.master.config import get_settings
from dap.master.main import app
from dap.shared.schemas import Agent

client = TestClient(app)

REGISTER = {
    "agent_id": "reg-agent",
    "name": "Reg PC",
    "owner": "Tester",
    "role_hint": "backend",
    "model": "qwen3:4b",
    "provider": "ollama",
    "capabilities": {"coding": 60, "reasoning": 50, "context": 40},
}


def _auth() -> dict:
    return {"X-Agent-Token": get_settings().agent_token}


def test_list_agents_needs_no_token_and_returns_contract_agents():
    response = client.get("/api/v1/agents")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    for entry in body:
        Agent.model_validate(entry)


def test_list_agents_allows_frontend_origin():
    response = client.get("/api/v1/agents", headers={"Origin": "http://localhost:5173"})
    assert response.headers["access-control-allow-origin"] in ("*", "http://localhost:5173")


def test_register_and_heartbeat_need_the_token():
    for headers in ({}, {"X-Agent-Token": "wrong"}):
        r = client.post("/api/v1/agents/register", json=REGISTER, headers=headers)
        assert r.status_code == 401
        assert "detail" in r.json()
        r = client.post("/api/v1/agents/reg-agent/heartbeat",
                        json={"status": "idle"}, headers=headers)
        assert r.status_code == 401


def test_register_returns_agent_and_it_appears_in_the_list():
    response = client.post("/api/v1/agents/register", json=REGISTER, headers=_auth())
    assert response.status_code == 200
    agent = Agent.model_validate(response.json())
    assert agent.agent_id == "reg-agent" and agent.status == "idle"
    listed = client.get("/api/v1/agents").json()
    assert "reg-agent" in [a["agent_id"] for a in listed]


def test_registering_twice_updates_the_record():
    client.post("/api/v1/agents/register", json=REGISTER, headers=_auth())
    changed = dict(REGISTER, model="llama3.1", capabilities={"coding": 90, "reasoning": 80, "context": 70})
    response = client.post("/api/v1/agents/register", json=changed, headers=_auth())
    assert response.status_code == 200
    assert response.json()["model"] == "llama3.1"
    ids = [a["agent_id"] for a in client.get("/api/v1/agents").json()]
    assert ids.count("reg-agent") == 1


def test_register_rejects_unknown_fields():
    body = dict(REGISTER, surprise=1)
    assert client.post("/api/v1/agents/register", json=body, headers=_auth()).status_code == 422


def test_heartbeat_updates_status_and_returns_ok():
    client.post("/api/v1/agents/register", json=REGISTER, headers=_auth())
    response = client.post("/api/v1/agents/reg-agent/heartbeat",
                           json={"status": "busy", "current_task_id": None}, headers=_auth())
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    agents = {a["agent_id"]: a for a in client.get("/api/v1/agents").json()}
    assert agents["reg-agent"]["status"] == "busy"


def test_heartbeat_of_unknown_agent_gives_404():
    response = client.post("/api/v1/agents/nobody/heartbeat",
                           json={"status": "idle"}, headers=_auth())
    assert response.status_code == 404
    assert "detail" in response.json()


def test_agent_card_endpoint_reports_whether_the_master_reaches_the_worker(monkeypatch):
    from dap.master import a2a_client
    from dap.shared.schemas import AgentCard, AgentInterface

    headers = {"X-Agent-Token": get_settings().agent_token}
    base = {"name": "W", "owner": "o", "model": "m",
            "capabilities": {"coding": 1, "reasoning": 1, "context": 1}}
    client.post("/api/v1/agents/register", headers=headers,
                json={**base, "agent_id": "card-ok", "a2a_url": "http://w1:9000"})
    client.post("/api/v1/agents/register", headers=headers,
                json={**base, "agent_id": "card-none"})

    def fake_card(url):
        if url == "http://w1:9000":
            return AgentCard(name="card-ok", description="d", version="0.1.0",
                             supported_interfaces=[AgentInterface(url=url)])
        raise a2a_client.A2AError(f"worker at {url} not reachable")

    monkeypatch.setattr(a2a_client, "get_agent_card", fake_card)
    assert client.get("/api/v1/agents/card-ok/card").json()["name"] == "card-ok"
    assert client.get("/api/v1/agents/card-none/card").status_code == 404
    assert client.get("/api/v1/agents/no-such-agent/card").status_code == 404
    client.post("/api/v1/agents/register", headers=headers,
                json={**base, "agent_id": "card-down", "a2a_url": "http://w2:9000"})
    down = client.get("/api/v1/agents/card-down/card")
    assert down.status_code == 502 and "not reachable" in down.json()["detail"]


def test_a_registration_without_address_keeps_the_workers_address():
    # 23 November: scripts/seed_agents.py registered the team without addresses and the
    # master could no longer send tasks to the running workers.
    body = {"agent_id": "keep-addr", "name": "K", "owner": "t", "role_hint": None, "model": "m",
            "provider": "ollama", "capabilities": {"coding": 1, "reasoning": 1, "context": 1}}
    headers = {"X-Agent-Token": get_settings().agent_token}
    client.post("/api/v1/agents/register", headers=headers, json={**body, "a2a_url": "http://w:9000"})
    client.post("/api/v1/agents/register", headers=headers, json=body)  # no a2a_url
    agents = {a["agent_id"]: a for a in client.get("/api/v1/agents").json()}
    assert agents["keep-addr"]["a2a_url"] == "http://w:9000"


def test_register_issues_a_private_token_per_agent():
    """Sprint 5: one leaked token must not open every worker - every registration
    mints a token that only answers for its own agent_id."""
    first = client.post("/api/v1/agents/register", json=REGISTER, headers=_auth())
    token_a = first.json()["issued_token"]
    other = dict(REGISTER, agent_id="reg-agent-2", name="Other PC")
    token_b = client.post("/api/v1/agents/register", json=other, headers=_auth()).json()["issued_token"]
    assert token_a and token_b and token_a != token_b
    # the agent list never hands the tokens out
    listed = client.get("/api/v1/agents").json()
    assert all(a["issued_token"] == "" for a in listed)
    # the agent's own token works for its heartbeat, another agent's does not
    own = client.post("/api/v1/agents/reg-agent/heartbeat",
                      json={"status": "idle"}, headers={"X-Agent-Token": token_a})
    assert own.status_code == 200
    foreign = client.post("/api/v1/agents/reg-agent-2/heartbeat",
                          json={"status": "idle"}, headers={"X-Agent-Token": token_a})
    assert foreign.status_code == 401
    # registering again rotates the token: the old one stops working
    token_c = client.post("/api/v1/agents/register", json=REGISTER, headers=_auth()).json()["issued_token"]
    assert token_c != token_a
    assert client.post("/api/v1/agents/reg-agent/heartbeat",
                       json={"status": "idle"}, headers={"X-Agent-Token": token_a}).status_code == 401
    assert client.post("/api/v1/agents/reg-agent/heartbeat",
                       json={"status": "idle"}, headers={"X-Agent-Token": token_c}).status_code == 200
