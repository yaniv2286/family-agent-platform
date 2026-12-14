"""Gmail polling and draft creation for Relocate USA.

The client can create Gmail drafts only. There is deliberately no send method.
"""
import base64
import email.utils
import json
import os
import re
import time
from datetime import datetime
from email.message import EmailMessage
from typing import Optional

import httpx
from loguru import logger

from .config import MONITOR_EMAIL

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
MAX_BODY_CHARS = 4000

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]{1,200}>")
_JOB_RE = re.compile(
    r"(application|resume|cv|candidate|position|role|job|interview|recruiter|hiring|"
    r"assessment|coding\s+challenge|technical\s+screen|onsite|offer|rejection|unfortunately|"
    r"moving\s+forward|next\s+steps|availability|schedule)",
    re.I,
)
_STRONG_JOB_CONTEXT_RE = re.compile(
    r"(your\s+application|application\s+(?:status|update|received|submitted)|thank\s+you\s+for\s+applying|"
    r"we\s+received\s+your\s+application|candidate|recruit(?:er|ing|ment)?|hiring\s+(?:team|manager)|"
    r"job\s+(?:opening|opportunity|application)|(?:open|available|new)\s+(?:role|position)|"
    r"(?:role|position)\s+(?:at|with)|interview|technical\s+(?:screen|interview)|"
    r"coding\s+(?:challenge|assessment)|take[\s-]?home|onsite|offer\s+letter|"
    r"visa\s+sponsorship|relocation|job\s+opportunity|opportunity)",
    re.I,
)
_NON_JOB_CONTEXT_RE = re.compile(
    r"(trade\s+(?:was\s+)?executed|order\s+(?:was\s+)?(?:executed|filled)|settlement\s+date|"
    r"principal\s+amount|brokerage|portfolio|securities|stock\s+trade|bank(?:ing)?|"
    r"credit\s+card|account\s+statement|payment\s+(?:received|due)|invoice|"
    r"subscription|newsletter|shipping|delivery\s+update|password|security\s+alert|sign[- ]?in)",
    re.I,
)
_AUTOMATED_NON_JOB_CONTEXT_RE = re.compile(
    r"(schwab\s+alerts|mail\.schwab\.com|fidelity\s+alerts|vanguard|e\*?trade|"
    r"robinhood|interactive\s*brokers|bank\s+alert|account\s+alert|marketing|newsletter)",
    re.I,
)
_NO_REPLY_ADDRESS_RE = re.compile(
    r"(^|[+._-])(?:no-?reply|do-?not-?reply|donotreply|mailer-daemon|notifications?|alerts?|bounce)([+._-]|$)",
    re.I,
)
_ATS_SENDER_RE = re.compile(
    r"(greenhouse|lever\.co|myworkdayjobs|workday|jobvite|smartrecruiters|icims|taleo|"
    r"ashby|workable|comeet|hirebridge|successfactors|breezy|recruitee|teamtailor|"
    r"hirevue|codility|hackerrank)",
    re.I,
)
DRAFTABLE_CATEGORIES = {"interview", "assessment", "recruiter", "offer"}
REJECTION_RE = re.compile(r"(unfortunately|not\s+moving\s+forward|other\s+candidates|regret\s+to\s+inform|will\s+not\s+be\s+proceeding)", re.I)
INTERVIEW_RE = re.compile(r"(interview|schedule|scheduling|availability|calendar|zoom|google\s+meet|teams\s+meeting|phone\s+screen)", re.I)
ASSESSMENT_RE = re.compile(r"(assessment|coding\s+challenge|take[\s-]?home|hackerrank|codility|technical\s+exercise)", re.I)
STATUS_RE = re.compile(r"(application\s+(?:was\s+)?(?:received|submitted)|thank\s+you\s+for\s+applying|we\s+received\s+your)", re.I)
OFFER_RE = re.compile(r"\b(offer|offer\s+letter|compensation\s+discussion)\b", re.I)


class GmailClient:
    """Minimal Gmail API client using OAuth2 refresh or an existing access token."""

    def __init__(self, user: str = MONITOR_EMAIL):
        self.user = user
        self._access_token: Optional[str] = None
        self._expires_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(
            os.getenv("GMAIL_ACCESS_TOKEN")
            or (
                os.getenv("GMAIL_CLIENT_ID")
                and os.getenv("GMAIL_CLIENT_SECRET")
                and os.getenv("GMAIL_REFRESH_TOKEN")
            )
        )

    async def _token(self) -> str:
        static = os.getenv("GMAIL_ACCESS_TOKEN")
        if static:
            return static
        if self._access_token and time.time() < self._expires_at - 60:
            return self._access_token
        data = {
            "client_id": os.getenv("GMAIL_CLIENT_ID", ""),
            "client_secret": os.getenv("GMAIL_CLIENT_SECRET", ""),
            "refresh_token": os.getenv("GMAIL_REFRESH_TOKEN", ""),
            "grant_type": "refresh_token",
        }
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(OAUTH_TOKEN_URL, data=data)
            resp.raise_for_status()
            payload = resp.json()
        self._access_token = payload["access_token"]
        self._expires_at = time.time() + int(payload.get("expires_in", 3600))
        return self._access_token

    async def _request(self, method: str, path: str, **kwargs):
        token = await self._token()
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(method, f"{GMAIL_API}{path}", headers=headers, **kwargs)
            resp.raise_for_status()
            return resp.json() if resp.content else {}

    async def list_messages_after(self, epoch_seconds: int, limit: int = 50) -> list[dict]:
        query = f"after:{epoch_seconds}"
        data = await self._request(
            "GET", "/messages", params={"q": query, "maxResults": min(limit, 100)}
        )
        return data.get("messages") or []

    async def get_message(self, message_id: str) -> dict:
        return await self._request(
            "GET", f"/messages/{message_id}", params={"format": "full"}
        )

    async def create_draft(self, to_addr: str, subject: str, body: str,
                           thread_id: Optional[str] = None) -> dict:
        msg = EmailMessage()
        msg["From"] = self.user
        msg["To"] = to_addr
        msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject or 'Your message'}"
        msg.set_content(body[:12000])
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        payload = {"message": {"raw": raw}}
        if thread_id:
            payload["message"]["threadId"] = thread_id
        return await self._request("POST", "/drafts", json=payload)


def _header(message: dict, name: str) -> str:
    headers = ((message.get("payload") or {}).get("headers") or [])
    for item in headers:
        if item.get("name", "").lower() == name.lower():
            return item.get("value") or ""
    return ""


def _decode_body(part: dict) -> str:
    data = ((part.get("body") or {}).get("data") or "")
    if not data:
        return ""
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
        return raw.decode("utf-8", errors="replace")
    except Exception:
        return ""


def extract_body_text(message: dict) -> str:
    payload = message.get("payload") or {}
    chunks: list[str] = []

    def walk(part: dict) -> None:
        mime = (part.get("mimeType") or "").lower()
        if mime == "text/plain":
            chunks.append(_decode_body(part))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    text = "\n".join(chunks) or _decode_body(payload) or message.get("snippet") or ""
    return re.sub(r"\s+", " ", text).strip()[:MAX_BODY_CHARS]


def normalize_message(message: dict) -> dict:
    internal_ms = int(message.get("internalDate") or 0)
    return {
        "gmail_message_id": message.get("id") or "",
        "thread_id": message.get("threadId") or "",
        "sender": _header(message, "From"),
        "subject": _header(message, "Subject"),
        "snippet": message.get("snippet") or "",
        "body": extract_body_text(message),
        "received_at": datetime.utcfromtimestamp(internal_ms / 1000) if internal_ms else None,
        "internal_ms": internal_ms,
    }


def _clean_context_text(value: str) -> str:
    text = _HTML_TAG_RE.sub(" ", _URL_RE.sub(" ", value or ""))
    return re.sub(r"\s+", " ", text).strip()


def classify_email(message: dict) -> str:
    """Classify only job-search mail; unknown or automated mail stays out."""
    sender = _clean_context_text(message.get("sender") or "")
    subject = _clean_context_text(message.get("subject") or "")
    content = _clean_context_text(
        " ".join([message.get("snippet") or "", message.get("body") or ""])
    )
    subject_hit = bool(_JOB_RE.search(subject) or _STRONG_JOB_CONTEXT_RE.search(subject))
    sender_hit = bool(_JOB_RE.search(sender) or _ATS_SENDER_RE.search(sender))
    body_hit = bool(_STRONG_JOB_CONTEXT_RE.search(content))
    score = (3 if subject_hit else 0) + (2 if sender_hit else 0) + (3 if body_hit else 0)
    automated_context = _AUTOMATED_NON_JOB_CONTEXT_RE.search(f"{sender} {subject}")
    if (automated_context and not subject_hit) or score < 3 or (_NON_JOB_CONTEXT_RE.search(content) and not subject_hit):
        return "other"

    text = " ".join([sender, subject, content])
    if REJECTION_RE.search(text):
        return "rejection"
    if OFFER_RE.search(text):
        return "offer"
    if ASSESSMENT_RE.search(text):
        return "assessment"
    if INTERVIEW_RE.search(text):
        return "interview"
    if STATUS_RE.search(text):
        return "application_update"
    return "recruiter"


def sender_address(sender: str) -> str:
    return email.utils.parseaddr(sender or "")[1]


def draftable_sender(sender: str) -> bool:
    address = sender_address(sender).lower()
    local = address.split("@", 1)[0]
    if not address or _NO_REPLY_ADDRESS_RE.search(local):
        return False
    return True


async def draft_email_reply(message: dict, job: Optional[dict] = None) -> tuple[str, str]:
    """Draft an English response; never send it."""
    category = classify_email(message)
    subject = message.get("subject") or "Your message"
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    context = {
        "from": message.get("sender") or "",
        "subject": message.get("subject") or "",
        "excerpt": (message.get("body") or message.get("snippet") or "")[:1800],
        "job_title": (job or {}).get("title") or "",
        "company": (job or {}).get("company") or "",
        "category": category,
    }
    system_prompt = """Draft a concise professional reply in English for a job-search email.
Use only facts in the provided excerpt and job fields. Do not commit to dates or make claims.
Mention openness to next steps when appropriate. Return JSON only: {"subject":"...","body":"..."}."""
    try:
        from tutors import BaseAgent
        raw = await BaseAgent()._call_llm(
            system_prompt,
            [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
            max_tokens=700,
            json_response=True,
        )
        data = json.loads(raw)
        body = (data.get("body") or "").strip()
        if body:
            return (data.get("subject") or subject)[:300], body
    except Exception:
        logger.exception("Email draft generation failed; using deterministic fallback")
    if category == "interview":
        body = (
            "Thank you for reaching out. I am interested in continuing the process "
            "and would be happy to coordinate an interview. Please send me the proposed "
            "times and format, and I will confirm promptly.\n\nBest regards,\nYaniv Lugassy"
        )
    elif category == "assessment":
        body = (
            "Thank you for the update. I would be happy to proceed with the next "
            "assessment step. Please send the instructions and expected timeline.\n\n"
            "Best regards,\nYaniv Lugassy"
        )
    else:
        body = (
            "Thank you for your message. I am interested in the opportunity and would "
            "be happy to discuss the role and relocation process.\n\nBest regards,\nYaniv Lugassy"
        )
    return subject, body


def poll_account() -> str:
    return os.getenv("RELOC_MONITOR_EMAIL") or os.getenv("RELOCATION_GMAIL_USER") or MONITOR_EMAIL
