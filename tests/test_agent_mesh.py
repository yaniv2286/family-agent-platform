import json
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

import alert_router
import telegram_delivery
from agent_mesh import AgentMesh, AgentMeshTimeout, agent_mesh
from agents import scout_ideas_agent as scout
from database import AgentAction, AgentEvent, SessionLocal, User

APP_PIN = "test-pin-1234"


@pytest.fixture
def fresh_mesh():
    """Return a private AgentMesh instance isolated from the global one."""
    return AgentMesh()


@pytest.mark.asyncio
async def test_mesh_ask_returns_handler_result(fresh_mesh):
    async def echo_handler(event, payload):
        return {"received": payload}

    fresh_mesh.on_ask("test_agent", "echo", echo_handler)
    response = await fresh_mesh.ask(
        to_agent="test_agent",
        intent="echo",
        user_id=1,
        child_id=1,
        source_agent="orchestrator",
        payload={"hello": "world"},
    )
    assert response["ok"] is True
    assert response["result"]["received"]["hello"] == "world"


@pytest.mark.asyncio
async def test_mesh_ask_unknown_intent_returns_error(fresh_mesh):
    response = await fresh_mesh.ask(
        to_agent="test_agent",
        intent="missing",
        user_id=1,
        child_id=1,
        source_agent="orchestrator",
    )
    assert response["ok"] is False
    assert "no ask handler" in response["error"]


@pytest.mark.asyncio
async def test_mesh_ask_writes_audit_records(fresh_mesh):
    async def handler(event, payload):
        return {"ok": True}

    fresh_mesh.on_ask("test_agent", "audit", handler)
    response = await fresh_mesh.ask(
        to_agent="test_agent",
        intent="audit",
        user_id=1,
        child_id=1,
        source_agent="orchestrator",
    )
    assert response["ok"] is True
    async with SessionLocal() as db:
        event = (await db.execute(
            select(AgentEvent).where(AgentEvent.event_type == "ask.test_agent.audit")
        )).scalar_one_or_none()
        action = (await db.execute(
            select(AgentAction).where(AgentAction.action_type == "ask.audit")
        )).scalar_one_or_none()
    assert event is not None
    assert event.status == "processed"
    assert action is not None
    assert action.status == "completed"


@pytest.mark.asyncio
async def test_mesh_ask_timeout_is_recorded(fresh_mesh):
    async def slow_handler(event, payload):
        import asyncio
        await asyncio.sleep(10)
        return {}

    fresh_mesh.on_ask("test_agent", "slow", slow_handler)
    with pytest.raises(AgentMeshTimeout):
        await fresh_mesh.ask(
            to_agent="test_agent",
            intent="slow",
            user_id=1,
            child_id=1,
            source_agent="orchestrator",
            timeout=0.1,
        )
    async with SessionLocal() as db:
        action = (await db.execute(
            select(AgentAction).where(AgentAction.action_type == "ask.slow")
        )).scalar_one_or_none()
    assert action is not None
    assert action.status == "failed"


@pytest.mark.asyncio
async def test_mesh_publish_invokes_event_handler(fresh_mesh):
    calls = []

    async def handler(event, payload):
        calls.append(payload)

    fresh_mesh.on_event("test_agent", "thing.happened", handler)
    event = await fresh_mesh.publish(
        event_type="thing.happened",
        user_id=1,
        child_id=1,
        source_agent="orchestrator",
        payload={"x": 1},
    )
    assert event.status == "processed"
    assert len(calls) == 1
    assert calls[0]["x"] == 1


@pytest.mark.asyncio
async def test_nutrition_ask_post_workout_recommendation(client):
    async with SessionLocal() as db:
        child = User(name="NutritionMeshChild", role="child")
        db.add(child)
        await db.commit()
        await db.refresh(child)

    from agent_mesh import agent_mesh
    response = await agent_mesh.ask(
        to_agent="nutrition",
        intent="post_workout_recommendation",
        user_id=child.id,
        child_id=child.id,
        source_agent="fitness",
        payload={"duration_minutes": 30},
    )
    assert response["ok"] is True
    assert "balanced meal" in response["result"]["recommendation"]


@pytest.fixture
def telegram_posts(monkeypatch):
    posts = []

    def capture(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.path.endswith("/sendMessage")
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("DEPLOYMENT_LABEL", "cloud")
    monkeypatch.setattr(telegram_delivery, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(capture)))
    return posts


@pytest.mark.parametrize(("source", "title"), [
    ("orchestrator", "📊 פלטפורמה | דוח משפחתי"),
    ("us_relocation_agent", "🇺🇸 תפעול | Relocate USA"),
    ("scout_ideas", "📈 השקעות | Scout Ideas"),
    ("info_hub", "ℹ️ פלטפורמה | מרכז מידע"),
    ("qa_ops", "🧪 QA | תפעול"),
    ("wellness_manager", "💪 ניהול | בריאות"),
    ("new_agent", "🤖 סוכן | new_agent"),
])
async def test_messenger_mesh_send_message_uses_telegram(client, telegram_posts, source, title):
    text = "C++ <Cloud> & AI: https://example.com/?a=1&b=2"
    keyboard = {"inline_keyboard": [[{"text": "Details", "callback_data": "details:1"}]]}
    response = await agent_mesh.ask(
        to_agent="messenger", intent="send_message", user_id=1, child_id=1, source_agent=source,
        payload={"channel": "telegram", "text": text, "source_agent": "forged", "reply_markup": keyboard},
    )
    assert response["ok"] is True and response["result"]["sent"] is True
    post, = telegram_posts
    assert post["chat_id"] == "123456"
    assert post["text"] == f"{title}\n\n{text}"
    assert "[CLOUD]" not in post["text"]
    assert post["reply_markup"] == keyboard and "parse_mode" not in post
    entity, = post["entities"]
    assert entity["type"] == "bold" and entity["offset"] == 0
    assert post["text"].encode("utf-16-le")[:entity["length"] * 2].decode("utf-16-le") == title


async def test_telegram_direct_send_cannot_override_sender(client, telegram_posts):
    resp = await client.post("/api/messenger/send", headers={"x-app-pin": APP_PIN},
                             json={"text": "hello", "source_agent": "us_relocation_agent"})
    assert resp.status_code == 200 and resp.json()["sent"] is True
    assert telegram_posts[0]["text"] == "💬 פלטפורמה | הודעות\n\nhello"


async def test_scout_webhook_labels_keyboard_reply(client, monkeypatch, telegram_posts):
    monkeypatch.setenv("TELEGRAM_SECRET_TOKEN", "test-hook")
    monkeypatch.setenv("SCOUT_TELEGRAM_CHANNELS", "@demo")
    monkeypatch.setattr(scout, "_resolve_channel_titles", AsyncMock(return_value={"@demo": "A & B"}))
    resp = await client.post("/api/messenger/webhook/telegram",
        headers={"X-Telegram-Bot-Api-Secret-Token": "test-hook"},
        json={"message": {"chat": {"id": 123456}, "text": "/scout_list"}})
    assert resp.status_code == 200
    post, = telegram_posts
    assert post["text"].startswith("📈 השקעות | Scout Ideas\n\n")
    assert post["reply_markup"]["inline_keyboard"][1][0] == {"text": "A & B", "callback_data": "s:1"}


async def test_long_telegram_parts_keep_sender_body_and_one_keyboard(telegram_posts):
    text = ("line with spaces\n" * 170) + ("x" * 6000)
    keyboard = {"inline_keyboard": [[{"text": "open", "url": "https://example.com"}]]}
    assert await telegram_delivery.send_telegram_message(text, keyboard, source_agent="us_relocation_agent")
    prefix = "🇺🇸 תפעול | Relocate USA\n\n"
    assert len(telegram_posts) > 1
    assert all(p["text"].startswith(prefix) and len(p["text"]) <= 4096 for p in telegram_posts)
    assert "".join(p["text"][len(prefix):] for p in telegram_posts) == text
    assert all("reply_markup" not in p for p in telegram_posts[:-1])
    assert telegram_posts[-1]["reply_markup"] == keyboard


async def test_telegram_alert_source(telegram_posts):
    assert await alert_router.send_telegram("oops", component="database")
    assert await alert_router.send_telegram("retry", component="us_relocation_agent")
    assert telegram_posts[0]["text"].startswith("🚨 פלטפורמה | התראת מערכת\n\n")
    assert telegram_posts[1]["text"].startswith("🇺🇸 תפעול | Relocate USA\n\n")


@pytest.mark.asyncio
async def test_orchestrator_run_intent_endpoint(client, telegram_posts, mock_openai):
    response = await client.post(
        "/api/orchestrator/intents/daily_summary",
        headers={"x-app-pin": APP_PIN},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["intent"] == "daily_summary"
    assert "result" in data


@pytest.mark.asyncio
async def test_data_agent_learning_endpoint(client):
    async with SessionLocal() as db:
        child = User(name="DataAgentChild", role="child")
        db.add(child)
        await db.commit()
        await db.refresh(child)

    response = await client.post(
        "/api/data/learning",
        headers={"x-app-pin": APP_PIN},
        json={"child_id": child.id},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["child_id"] == child.id
    assert "subjects" in data
    assert "math" in data["subjects"]
    assert "english" in data["subjects"]


@pytest.mark.asyncio
async def test_data_agent_get_context_ask(client):
    async with SessionLocal() as db:
        child = User(name="DataAgentContextChild", role="child")
        db.add(child)
        await db.commit()
        await db.refresh(child)

    from agent_mesh import agent_mesh
    response = await agent_mesh.ask(
        to_agent="data",
        intent="get_context",
        user_id=child.id,
        child_id=child.id,
        source_agent="orchestrator",
        payload={"domain": "learning"},
    )
    assert response["ok"] is True
    assert isinstance(response["result"], list)


@pytest.mark.asyncio
async def test_nutrition_direct_endpoint_creates_fact(client):
    async with SessionLocal() as db:
        child = User(name="NutritionEndpointChild", role="child")
        db.add(child)
        await db.commit()
        await db.refresh(child)

    response = await client.post(
        "/api/nutrition/recommend/post-workout",
        headers={"x-app-pin": APP_PIN},
        json={"user_id": child.id, "duration_minutes": 20},
    )
    assert response.status_code == 200
    data = response.json()
    assert "recommendation" in data
