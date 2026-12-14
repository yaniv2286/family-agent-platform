"""Organisation-layer tests: org fields, managers, QA agents, info hub."""
import pytest

from sqlalchemy import select

from database import RegisteredAgent, SessionLocal

APP_PIN = "test-pin-1234"
PIN = {"x-app-pin": APP_PIN}


async def test_registry_org_fields_seeded():
    """Every agent gets a domain + deploy unit; managers get children."""
    async with SessionLocal() as db:
        agents = (await db.execute(select(RegisteredAgent))).scalars().all()
    by_id = {a.agent_id: a for a in agents}
    for aid, a in by_id.items():
        assert a.domain, f"{aid} missing domain"
        assert a.deploy_unit, f"{aid} missing deploy_unit"
        assert a.display_name, f"{aid} missing display_name"
    assert by_id["koko_math"].manager_agent_id == "tutoring_manager"
    assert by_id["koko_english"].manager_agent_id == "tutoring_manager"
    assert by_id["meal_coach"].manager_agent_id == "wellness_manager"
    assert by_id["neuraltrader"].manager_agent_id == "trading_manager"
    assert by_id["neuraltrader"].deploy_unit == "neuraltrader"
    assert by_id["orchestrator"].manager_agent_id is None
    assert by_id["data"].manager_agent_id == "info_hub"
    assert by_id["qa_tutoring"].manager_agent_id == "qa_manager"


async def test_org_chart_endpoint(client):
    resp = await client.get("/api/managers/org", headers=PIN)
    assert resp.status_code == 200
    data = resp.json()
    assert data["roots"]
    assert set(data["managers"]) >= {
        "orchestrator", "tutoring_manager", "wellness_manager",
        "trading_manager", "ops_manager", "qa_manager", "info_hub"}
    root_ids = {r["agent_id"] for r in data["roots"]}
    assert "orchestrator" in root_ids
    orch = next(r for r in data["roots"] if r["agent_id"] == "orchestrator")
    child_ids = {c["agent_id"] for c in orch["children"]}
    assert {"tutoring_manager", "wellness_manager", "qa_manager"} <= child_ids


async def test_manager_team_endpoint(client):
    resp = await client.get("/api/managers/tutoring_manager/team", headers=PIN)
    assert resp.status_code == 200
    kids = {c["agent_id"] for c in resp.json()["children"]}
    assert kids == {"koko_math", "koko_english"}


async def test_manager_delegate_to_child_without_handler():
    """Delegation routes to the right child; an unknown intent surfaces the
    mesh error rather than guessing."""
    import agents.domain_manager_agent as dm

    class E:
        user_id = child_id = depth = 0
        id = correlation_id = None

    handlers = dm._manager_handlers("tutoring_manager")
    result = await handlers["delegate"](
        E(), {"to_agent": "koko_math", "intent": "nonexistent_intent", "payload": {}})
    assert result["ok"] is False
    assert "no ask handler" in result["error"]


async def test_manager_delegate_rejects_foreign_child():
    import agents.domain_manager_agent as dm

    class E:
        user_id = child_id = depth = 0
        id = correlation_id = None

    handlers = dm._manager_handlers("tutoring_manager")
    result = await handlers["delegate"](
        E(), {"to_agent": "meal_coach", "intent": "x"})
    assert result["ok"] is False


async def test_qa_workers_tree(client):
    resp = await client.get("/api/qa/workers", headers=PIN)
    assert resp.status_code == 200
    data = resp.json()
    assert set(data["qa_agents"]) == {
        "qa_manager", "qa_tutoring", "qa_wellness", "qa_ops", "qa_trading"}
    assert data["registry"]["all"]["children"]


async def test_qa_run_now_trading_skips_cleanly(client):
    """qa_trading has no local workers yet - must skip, not fail."""
    resp = await client.post("/api/qa/run-now", headers=PIN,
                             json={"domain": "trading", "mode": "mock"})
    assert resp.status_code == 200
    assert resp.json().get("skipped") is True


async def test_qa_run_now_bad_domain_422(client):
    resp = await client.post("/api/qa/run-now", headers=PIN,
                             json={"domain": "nope", "mode": "mock"})
    assert resp.status_code == 422


async def test_info_hub_catalog(client):
    resp = await client.get("/api/info/catalog", headers=PIN)
    assert resp.status_code == 200
    agents = {a["agent_id"]: a for a in resp.json()["agents"]}
    assert agents["info_hub"]["display_name"] == "Atlas"
    assert "route" in agents["info_hub"]["capabilities"]


async def test_info_hub_route_to_data(client):
    """A data_query topic is routed to the data agent's get_context intent."""
    resp = await client.post("/api/info/route", headers=PIN,
                             json={"topic": "data_query", "payload": {}})
    assert resp.status_code == 200
    data = resp.json()
    assert data["routed_to"] == "data"
    assert data["intent"] == "get_context"


async def test_info_hub_unroutable_lands_on_data(client):
    resp = await client.post("/api/info/route", headers=PIN,
                             json={"text": "זרbles unclassifiable xyz"})
    assert resp.status_code == 200
    assert resp.json()["routed_to"] == "data"
