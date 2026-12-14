"""Info hub ("Safran") - the platform's central information router.

Any agent (or human, via the API) can hand the hub a piece of information
and it routes it to the agent that owns the topic:

  1. Explicit target: payload.to_agent -> forwarded verbatim.
  2. Topic match:     payload.topic -> TOPIC_MAP + agent_capabilities table.
  3. Free text:       payload.text  -> keyword classification, then route.

Unroutable info lands with the `data` agent as the platform's librarian.

Mesh intents:
  route    - {"topic": "...", "payload": {...}, "intent": "..."} -> forwarded
  ingest   - {"text": "...", "payload": {...}} -> classify then route
  catalog  - every registered agent with domain, manager and capabilities
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import select

from agent_mesh import agent_mesh
from database import AgentCapability, RegisteredAgent, SessionLocal

# Known information topics -> owning agent. First match wins.
TOPIC_MAP = {
    "chat": ("koko_math", "chat"),
    "math": ("koko_math", "chat"),
    "english": ("koko_english", "chat"),
    "study_material": ("koko_math", "chat"),
    "workout": ("fitness", "plan"),
    "fitness": ("fitness", "plan"),
    "meal": ("meal_coach", "plan"),
    "nutrition": ("nutrition", "post_workout_recommendation"),
    "telegram": ("messenger", "send_message"),
    "message": ("messenger", "send_message"),
    "email": ("messenger", "send_message"),
    "data_query": ("data", "get_context"),
    "workouts_data": ("data", "query_workouts"),
    "learning_data": ("data", "query_learning"),
    "digest": ("scout_ideas", "collect_digest"),
    "ideas": ("scout_ideas", "collect_digest"),
    "relocation": ("us_relocation_agent", "relocation.status"),
    "qa": ("qa_manager", "run_qa"),
    "daily_summary": ("orchestrator", "run_intent"),
    "report": ("orchestrator", "run_intent"),
}

# Fallback keyword hints when only free text arrives.
KEYWORD_HINTS = {
    "koko_math": ("חשבון", "תרגיל", "חיבור", "חיסור", "כפל", "חילוק"),
    "koko_english": ("אנגלית", "english", "word", "letters"),
    "meal_coach": ("ארוחה", "אוכל", "אכל", "תפריט", "מנה"),
    "fitness": ("אימון", "כושר", "ריצה", "משקל", "workout"),
    "messenger": ("הודעה", "טלגרם", "שלח", "מייל"),
    "us_relocation_agent": ("עבודה", "קורות חיים", "visa", "relocation", "job"),
    "land_acquisitions": ("קרקע", "נחלה", "parcel", "land"),
    "scout_ideas": ("מניה", "השקעה", "טיקר", "דיג'סט"),
}

DEFAULT_AGENT = "data"

router = APIRouter(prefix="/api/info", tags=["Info Hub"])


async def _capability_owner(capability: str) -> Optional[str]:
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(AgentCapability.agent_id).where(
                AgentCapability.capability == capability)
        )).scalars().all()
        return rows[0] if rows else None


def _classify_text(text: str) -> Optional[str]:
    lowered = (text or "").lower()
    for agent_id, words in KEYWORD_HINTS.items():
        if any(w in lowered for w in words):
            return agent_id
    return None


async def _resolve_target(topic: Optional[str], capability: Optional[str],
                          to_agent: Optional[str], text: Optional[str]):
    """Pick (agent_id, default_intent) for a piece of information."""
    if to_agent:
        return to_agent, None
    if topic and topic in TOPIC_MAP:
        return TOPIC_MAP[topic]
    if capability:
        owner = await _capability_owner(capability)
        if owner:
            return owner, None
    if text:
        found = _classify_text(text)
        if found:
            return found, None
    return DEFAULT_AGENT, "get_context"


async def _route(event, payload: dict) -> dict:
    to_agent, intent = await _resolve_target(
        payload.get("topic"), payload.get("capability"),
        payload.get("to_agent"), payload.get("text"))
    intent = payload.get("intent") or intent
    if not intent:
        return {"ok": False, "routed_to": to_agent,
                "error": "no intent for target; supply payload.intent"}
    result = await agent_mesh.ask(
        to_agent=to_agent,
        intent=intent,
        user_id=event.user_id,
        child_id=event.child_id,
        source_agent="info_hub",
        payload=payload.get("payload") or payload,
        correlation_id=event.correlation_id,
        causation_id=event.id,
        depth=(event.depth or 0) + 1,
        timeout=float(payload.get("timeout") or 30.0),
    )
    return {"routed_to": to_agent, "intent": intent, "result": result}


async def handle_route(event, payload: dict) -> dict:
    return await _route(event, payload)


async def handle_ingest(event, payload: dict) -> dict:
    # Free-form information: classify, then route the same way.
    return await _route(event, payload)


async def handle_catalog(event, payload: dict) -> dict:
    async with SessionLocal() as db:
        agents = (await db.execute(select(RegisteredAgent))).scalars().all()
        caps = (await db.execute(select(AgentCapability))).scalars().all()
    cap_map: dict[str, list] = {}
    for c in caps:
        cap_map.setdefault(c.agent_id, []).append(c.capability)
    return {
        "agents": [{
            "agent_id": a.agent_id, "name": a.name,
            "display_name": a.display_name, "domain": a.domain,
            "manager": a.manager_agent_id, "deploy_unit": a.deploy_unit,
            "capabilities": cap_map.get(a.agent_id, []),
        } for a in agents]
    }


class RouteRequest(BaseModel):
    topic: Optional[str] = None
    capability: Optional[str] = None
    to_agent: Optional[str] = None
    intent: Optional[str] = None
    text: Optional[str] = None
    payload: Optional[dict] = None


@router.get("/catalog")
async def info_catalog():
    return await handle_catalog(type("E", (), {"user_id": 0, "child_id": 0})(),
                                {})


@router.post("/route")
async def info_route(body: RouteRequest):
    if not any([body.topic, body.capability, body.to_agent, body.text]):
        raise HTTPException(422, "supply topic, capability, to_agent, or text")
    event = type("E", (), {"user_id": 0, "child_id": 0,
                           "correlation_id": None, "id": None, "depth": 0})()
    return await _route(event, body.model_dump(exclude_none=True))


agent_mesh.on_ask("info_hub", "route", handle_route)
agent_mesh.on_ask("info_hub", "ingest", handle_ingest)
agent_mesh.on_ask("info_hub", "catalog", handle_catalog)
logger.info("Info hub registered", topics=len(TOPIC_MAP))
