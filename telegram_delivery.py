"""Shared outbound Telegram transport for agents and operational alerts."""
import os
from typing import Optional

from httpx import AsyncClient
from loguru import logger


AGENT_TITLES = {
    "koko_math": "📐 למידה | מורה לחשבון",
    "koko_english": "🔤 למידה | מורה לאנגלית",
    "fitness": "🏃 בריאות | מאמן כושר",
    "nutrition": "🥗 בריאות | תזונה לאחר אימון",
    "meal_coach": "🍽️ בריאות | מאמן תזונה",
    "orchestrator": "📊 פלטפורמה | דוח משפחתי",
    "messenger": "💬 פלטפורמה | הודעות",
    "parent_feedback": "📝 פלטפורמה | הנחיות הורים",
    "system_alert": "🚨 פלטפורמה | התראת מערכת",
    "data": "🗂️ פלטפורמה | נתוני המשפחה",
    "info_hub": "ℹ️ פלטפורמה | מרכז מידע",
    "scout_ideas": "📈 השקעות | Scout Ideas",
    "land_acquisitions": "🏡 תפעול | רכישת קרקעות",
    "us_relocation_agent": "🇺🇸 תפעול | Relocate USA",
    "neuraltrader": "📉 מסחר | NeuralTrader",
    "volatilityhunter": "📡 מסחר | VolatilityHunter",
    "domain_manager": "🧭 ניהול | מנהל תחום",
    "tutoring_manager": "🧑‍🏫 ניהול | למידה",
    "wellness_manager": "💪 ניהול | בריאות",
    "trading_manager": "💹 ניהול | מסחר",
    "ops_manager": "🧭 ניהול | תפעול",
    "qa_manager": "🧪 QA | מנהל",
    "qa_tutoring": "🧪 QA | למידה",
    "qa_wellness": "🧪 QA | בריאות",
    "qa_ops": "🧪 QA | תפעול",
    "qa_trading": "🧪 QA | מסחר",
}


def _message_parts(text: str, room: int):
    start = 0
    while len(text) - start > room:
        end = start + room
        cut = text.rfind("\n", start + room // 2, end)
        if cut < 0:
            cut = text.rfind(" ", start + room // 2, end)
        stop = cut + 1 if cut >= 0 else end
        yield text[start:stop], False
        start = stop
    yield text[start:], True


async def send_telegram_message(
    text: str, reply_markup: Optional[dict] = None, *, source_agent: str = "messenger"
) -> bool:
    """Send a labeled message; return False if any part could not be delivered."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or token.lower().startswith("your") or not chat_id:
        logger.warning("Telegram is not configured; skipping send")
        return False

    try:
        source = " ".join(source_agent.split())[:64] or "messenger"
        title = AGENT_TITLES.get(source, f"🤖 סוכן | {source}")
        prefix = f"{title}\n\n"
        # Telegram measures entity offsets and lengths in UTF-16 code units, including emoji.
        entities = [{"type": "bold", "offset": 0, "length": len(title.encode("utf-16-le")) // 2}]
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        async with AsyncClient(timeout=15.0) as client:
            for part, last in _message_parts(text, 4096 - len(prefix)):
                body = {"chat_id": chat_id, "text": prefix + part, "entities": entities}
                if reply_markup and last:
                    body["reply_markup"] = reply_markup
                response = await client.post(url, json=body)
                response.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Telegram send failed: {}", type(exc).__name__)
        return False
