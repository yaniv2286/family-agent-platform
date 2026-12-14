"""Generic domain-manager agent - one module serves every domain manager.

A domain manager is a registered agent whose `manager_agent_id` column has
children pointing at it. It owns three standard intents over the mesh:

  delegate      - route an intent to the right child agent (local via mesh,
                  remote via AgentConnector).
  health_report - children roster + registry status + latest health snapshot.
  run_qa        - ask the QA organisation to run this domain's QA workers.

Because the roster is read from registered_agents at call time, adding an
agent to a domain is a registry-row change - never a code change here.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Request
from loguru import logger
from sqlalchemy import select

from agent_mesh import agent_mesh
from database import (
    AgentCapability,
    AgentHealthSnapshot,
    RegisteredAgent,
    SessionLocal,
)

# Registered manager agent_ids served by this module. All share this router.
MANAGER_IDS = {
    "tutoring_manager": "tutoring",
    "wellness_manager": "wellness",
    "trading_manager": "trading",
    "ops_manager": "operations",
    "orchestrator": "platform",
}

router = APIRouter(prefix="/api/managers", tags=["Domain Managers"])


async def _children(manager_id: str) -> list[RegisteredAgent]:
    async with SessionLocal() as db:
        return (await db.execute(
            select(RegisteredAgent).where(
                RegisteredAgent.manager_agent_id == manager_id,
                RegisteredAgent.status == "active",
            )
        )).scalars().all()


async def _latest_status(agent_id: str) -> str:
    async with SessionLocal() as db:
        row = (await db.execute(
            select(AgentHealthSnapshot.status)
            .where(AgentHealthSnapshot.agent_id == agent_id)
            .order_by(AgentHealthSnapshot.recorded_at.desc())
            .limit(1)
        )).one_or_none()
        return row[0] if row else "unknown"


async def _agent_row(agent_id: str) -> Optional[RegisteredAgent]:
    async with SessionLocal() as db:
        return (await db.execute(
            select(RegisteredAgent).where(RegisteredAgent.agent_id == agent_id)
        )).scalar_one_or_none()


async def _pick_child(manager_id: str, capability: Optional[str],
                      to_agent: Optional[str]) -> Optional[RegisteredAgent]:
    children = await _children(manager_id)
    if to_agent:
        return next((c for c in children if c.agent_id == to_agent), None)
    if capability:
        capable = []
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(AgentCapability.agent_id).where(
                    AgentCapability.capability == capability)
            )).scalars().all()
        ids = set(rows)
        capable = [c for c in children if c.agent_id in ids]
        return capable[0] if capable else None
    return children[0] if children else None


async def _delegate_to_child(child: RegisteredAgent, intent: str,
                             payload: dict, event, timeout: float) -> dict:
    """Local child -> mesh ask. Remote child -> control-plane connector."""
    if child.is_builtin:
        return await agent_mesh.ask(
            to_agent=child.agent_id,
            intent=intent,
            user_id=event.user_id,
            child_id=event.child_id,
            source_agent="domain_manager",
            payload=payload,
            correlation_id=event.correlation_id,
            causation_id=event.id,
            depth=(event.depth or 0) + 1,
            timeout=timeout,
        )
    from agent_connector import AgentConnector
    result = await AgentConnector(child.agent_id).send_command(intent, payload)
    return {"ok": True, "result": result, "remote": True}


def _manager_handlers(manager_id: str):
    async def handle_delegate(event, payload: dict) -> dict:
        child = await _pick_child(
            manager_id, payload.get("capability"), payload.get("to_agent"))
        if child is None:
            return {"ok": False, "error": "no child agent matches",
                    "manager": manager_id}
        return await _delegate_to_child(
            child, payload.get("intent", ""), payload.get("payload") or {},
            event, float(payload.get("timeout") or 30.0))

    async def handle_health_report(event, payload: dict) -> dict:
        report = []
        for child in await _children(manager_id):
            report.append({
                "agent_id": child.agent_id,
                "name": child.name,
                "domain": child.domain,
                "deploy_unit": child.deploy_unit,
                "is_builtin": bool(child.is_builtin),
                "health": await _latest_status(child.agent_id),
            })
        return {"manager": manager_id, "children": report}

    async def handle_run_qa(event, payload: dict) -> dict:
        domain = MANAGER_IDS.get(manager_id)
        return await agent_mesh.ask(
            to_agent="qa_manager",
            intent="run_qa",
            user_id=event.user_id,
            child_id=event.child_id,
            source_agent=manager_id,
            payload={"domain": domain, "mode": payload.get("mode", "mock")},
            correlation_id=event.correlation_id,
            causation_id=event.id,
            depth=(event.depth or 0) + 1,
            timeout=float(payload.get("timeout") or 600.0),
        )

    return {"delegate": handle_delegate,
            "health_report": handle_health_report,
            "run_qa": handle_run_qa}


@router.get("/org")
async def org_chart(request: Request):
    """The full organisation chart: managers with their child agents."""
    async with SessionLocal() as db:
        agents = (await db.execute(select(RegisteredAgent))).scalars().all()
    by_manager: dict[str, list] = {}
    for a in agents:
        if a.manager_agent_id:
            by_manager.setdefault(a.manager_agent_id, []).append(a)
    managers = [a for a in agents if a.agent_id in by_manager]
    roots = [a for a in agents if not a.manager_agent_id]

    def _node(a: RegisteredAgent) -> dict:
        return {
            "agent_id": a.agent_id,
            "name": a.name,
            "display_name": a.display_name,
            "domain": a.domain,
            "deploy_unit": a.deploy_unit,
            "criticality": a.criticality,
            "is_builtin": bool(a.is_builtin),
            "children": [_node(c) for c in by_manager.get(a.agent_id, [])],
        }

    return {"roots": [_node(r) for r in roots],
            "managers": [m.agent_id for m in managers]}


@router.get("/{manager_id}/team")
async def manager_team(manager_id: str, request: Request):
    if manager_id not in MANAGER_IDS:
        return {"error": "unknown manager", "known": list(MANAGER_IDS)}
    children = await _children(manager_id)
    return {"manager": manager_id,
            "domain": MANAGER_IDS[manager_id],
            "children": [{"agent_id": c.agent_id, "name": c.name,
                          "health": await _latest_status(c.agent_id)}
                         for c in children]}


for _mid in MANAGER_IDS:
    for _intent, _handler in _manager_handlers(_mid).items():
        agent_mesh.on_ask(_mid, _intent, _handler)
logger.info("Domain manager intents registered", managers=list(MANAGER_IDS))
