"""Service layer for the Relocate USA agent."""
import asyncio
import json
import secrets
from datetime import datetime, timedelta
from typing import Optional

from loguru import logger
from sqlalchemy import func, select

from agent_mesh import agent_mesh
from database import (
    SessionLocal,
    USRelocationApplication,
    USRelocationApprovalBatch,
    USRelocationEmailEvent,
    USRelocationJob,
    USRelocationRun,
    USRelocationSourceState,
)

from .application import SubmissionNeedsManual, detect_submission_support, submit_application
from .classification import classify_job, job_fingerprint, refine_unclear_with_llm
from .collectors import collect_jobs
from .config import (
    AGENT_ID,
    AUTOSUBMIT_ENABLED,
    DEFAULT_BASE_SALARY,
    LLM_MAX_JOBS_PER_SCAN,
    LLM_REFINEMENT_ENABLED,
    MIN_NOTIFY_JOBS,
    PROFILE_ANSWERS,
    configured_sources,
    gmail_configured,
    resume_path,
)
from .gmail_client import (
    DRAFTABLE_CATEGORIES,
    GmailClient,
    classify_email,
    draft_email_reply,
    draftable_sender,
    normalize_message,
    poll_account,
    sender_address,
)

_SCAN_LOCK = asyncio.Lock()
_GMAIL_LOCK = asyncio.Lock()
_BATCH_TTL_HOURS = 12
GMAIL_STATE_SOURCE = "gmail:last_internal_ms"


def _loads(value: str, default):
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return default


def _job_dict(row: USRelocationJob) -> dict:
    return {
        "id": row.id,
        "fingerprint": row.fingerprint,
        "source": row.source,
        "external_id": row.external_id,
        "track": row.track,
        "title": row.title,
        "company": row.company,
        "location": row.location,
        "url": row.url,
        "status": row.status,
        "visa_status": row.visa_status,
        "relocation_status": row.relocation_status,
        "seniority_status": row.seniority_status,
        "location_bucket": row.location_bucket,
        "salary_min": row.salary_min,
        "salary_max": row.salary_max,
        "salary_answer": row.salary_answer,
        "apply_supported": bool(row.apply_supported),
        "apply_block_reason": row.apply_block_reason,
        "evidence": _loads(row.evidence_json, {}),
        "rejection_reasons": _loads(row.rejection_reasons_json, []),
        "clarification_reasons": _loads(row.clarification_reasons_json, []),
        "posted_at": row.posted_at.isoformat() if row.posted_at else None,
        "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
        "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
        "notified_at": row.notified_at.isoformat() if row.notified_at else None,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "confirmation_text": row.confirmation_text,
    }


def _application_dict(row: USRelocationApplication) -> dict:
    return {
        "id": row.id,
        "job_id": row.job_id,
        "batch_id": row.batch_id,
        "approval_mode": row.approval_mode,
        "status": row.status,
        "form_snapshot": _loads(row.form_snapshot_json, {}),
        "confirmation_text": row.confirmation_text,
        "error": row.error,
        "attempt_count": row.attempt_count,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _email_dict(row: USRelocationEmailEvent) -> dict:
    return {
        "id": row.id,
        "gmail_message_id": row.gmail_message_id,
        "thread_id": row.thread_id,
        "sender": row.sender,
        "subject": row.subject,
        "snippet": row.snippet,
        "received_at": row.received_at.isoformat() if row.received_at else None,
        "category": row.category,
        "related_job_id": row.related_job_id,
        "summary": row.summary,
        "draft_subject": row.draft_subject,
        "draft_body": row.draft_body,
        "gmail_draft_id": row.gmail_draft_id,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def _send_telegram(text: str, reply_markup: Optional[dict] = None) -> bool:
    try:
        response = await agent_mesh.ask(
            to_agent="messenger",
            intent="send_message",
            user_id=0,
            child_id=0,
            source_agent=AGENT_ID,
            payload={"channel": "telegram", "text": text, "reply_markup": reply_markup},
            timeout=25.0,
        )
        return bool(response.get("ok") and response.get("result", {}).get("sent"))
    except Exception:
        logger.exception("Relocation Telegram send failed")
        return False


def _job_keyboard(job_id: int, status: str, supported: bool) -> Optional[dict]:
    rows = []
    if status == "eligible" and supported:
        rows.append([
            {"text": "✅ תגיש מועמדות", "callback_data": f"r:j:{job_id}:approve"},
            {"text": "❌ דחה", "callback_data": f"r:j:{job_id}:reject"},
        ])
    elif status == "clarification":
        rows.append([
            {"text": "✅ אומת — מתאים", "callback_data": f"r:j:{job_id}:eligible"},
            {"text": "❌ לא רלוונטי", "callback_data": f"r:j:{job_id}:reject"},
        ])
    return {"inline_keyboard": rows} if rows else None


def _job_message(row: USRelocationJob) -> str:
    lines = [f"{row.title}\n{row.company} — {row.location or 'Location not specified'}"]
    if row.location_bucket == "tx_az":
        lines.append("📍 עדיפות: טקסס / אריזונה")
    elif row.location_bucket == "other_us":
        lines.append("📍 מיקום: ארה״ב")
    if row.salary_min and row.salary_max:
        lines.append(f"💵 טווח שכר: ${row.salary_min:,.0f}–${row.salary_max:,.0f}; תשובת בסיס מוצעת: ${row.salary_answer:,.0f}")
    else:
        lines.append(f"💵 אין טווח שכר — תשובת בסיס מוצעת: ${row.salary_answer:,.0f}")
    reasons = _loads(row.clarification_reasons_json, [])
    if reasons:
        lines.append("לבירור: " + "; ".join(reasons[:3]))
    if row.url:
        lines.append(row.url)
    if not row.apply_supported and row.status == "eligible":
        lines.append(f"⚠️ הגשה אוטומטית לא נתמכת: {row.apply_block_reason or 'ATS לא נתמך'}")
    return "\n".join(lines)


async def _notify_job(row: USRelocationJob) -> bool:
    text = _job_message(row)
    if row.status == "clarification":
        text = "🔎 משרה לבירור — חסר אישור מפורש לחסות/רילוקיישן בינלאומי\n\n" + text
    elif row.track == "kla_internal":
        text = "🏢 מסלול פנימי ב־KLA — מעקב בלבד, הגשה ידנית\n\n" + text
    sent = await _send_telegram(text, _job_keyboard(row.id, row.status, bool(row.apply_supported)))
    async with SessionLocal() as db:
        job = await db.get(USRelocationJob, row.id)
        if job and sent:
            job.notified_at = datetime.utcnow()
            await db.commit()
    return sent


async def _create_run(run_type: str) -> int:
    async with SessionLocal() as db:
        run = USRelocationRun(run_type=run_type, status="running")
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run.id


async def _finish_run(run_id: int, status: str, stats: dict, error: Optional[str] = None) -> None:
    async with SessionLocal() as db:
        run = await db.get(USRelocationRun, run_id)
        if run:
            run.status = status
            run.stats_json = json.dumps(stats, ensure_ascii=False)
            run.error = error
            run.finished_at = datetime.utcnow()
            await db.commit()


async def run_job_scan() -> dict:
    """Collect configured job sources, classify them, and notify only new matches."""
    if _SCAN_LOCK.locked():
        return {"status": "busy", "error": "job scan already running"}
    async with _SCAN_LOCK:
        run_id = await _create_run("job_scan")
        stats = {"collected": 0, "new": 0, "eligible": 0, "clarification": 0, "rejected": 0, "notified": 0, "errors": 0}
        try:
            jobs = await collect_jobs()
            stats["collected"] = len(jobs)
            notify_rows: list[USRelocationJob] = []
            llm_refinements = 0
            for raw in jobs:
                if not raw.get("title") or not raw.get("company"):
                    continue
                fingerprint = job_fingerprint(raw)
                classification = classify_job(raw)
                if raw.get("track") == "kla_internal":
                    classification["status"] = "kla_internal"
                elif LLM_REFINEMENT_ENABLED and llm_refinements < LLM_MAX_JOBS_PER_SCAN:
                    classification = await refine_unclear_with_llm(raw, classification)
                    llm_refinements += 1
                supported, reason = detect_submission_support(raw.get("url") or "", raw.get("track") or "external")
                async with SessionLocal() as db:
                    existing = (await db.execute(
                        select(USRelocationJob).where(USRelocationJob.fingerprint == fingerprint)
                    )).scalar_one_or_none()
                    now = datetime.utcnow()
                    is_new = existing is None
                    if existing is None:
                        existing = USRelocationJob(
                            fingerprint=fingerprint,
                            source=raw.get("source") or "unknown",
                            external_id=raw.get("external_id"),
                            track=raw.get("track") or "external",
                            title=raw["title"],
                            company=raw["company"],
                            location=raw.get("location"),
                            url=raw.get("url"),
                            description=(raw.get("description") or "")[:30000],
                            posted_at=raw.get("posted_at"),
                            first_seen_at=now,
                        )
                        db.add(existing)
                        stats["new"] += 1
                    else:
                        existing.title = raw["title"]
                        existing.company = raw["company"]
                        existing.location = raw.get("location")
                        existing.url = raw.get("url")
                        existing.description = (raw.get("description") or "")[:30000]
                        existing.posted_at = raw.get("posted_at")
                    existing.last_seen_at = now
                    if existing.status is None or existing.status in {"new", "eligible", "clarification", "manual_required", "kla_internal"}:
                        for key, value in classification.items():
                            setattr(existing, key, value)
                        existing.apply_supported = int(supported)
                        existing.apply_block_reason = None if supported else reason
                    await db.commit()
                    await db.refresh(existing)
                    stats_key = "eligible" if existing.status == "eligible" else existing.status
                    if stats_key in stats:
                        stats[stats_key] += 1
                    if existing.notified_at is None and existing.status in {"eligible", "clarification", "kla_internal"}:
                        notify_rows.append(existing)
            for row in notify_rows[:MIN_NOTIFY_JOBS]:
                if await _notify_job(row):
                    stats["notified"] += 1
            sources = configured_sources()
            has_sources = any(bool(v) for v in sources.values())
            if stats["collected"] == 0 and has_sources:
                await _send_telegram("הסריקה היומית הסתיימה בלי משרות זמינות מהמקורות המוגדרים. לא נמצאו התאמות חדשות.")
            elif stats["new"] == 0 and stats["collected"] > 0:
                await _send_telegram(f"הסריקה היומית הסתיימה: נסרקו {stats['collected']} משרות ולא נמצאו התאמות חדשות.")
            await _finish_run(run_id, "completed", stats)
            return {"status": "ok", **stats}
        except Exception as exc:
            logger.exception("Relocation job scan failed")
            stats["errors"] += 1
            await _finish_run(run_id, "failed", stats, str(exc))
            return {"status": "failed", "error": str(exc), **stats}


async def list_jobs(status: Optional[str] = None, limit: int = 300) -> list[dict]:
    async with SessionLocal() as db:
        query = select(USRelocationJob).order_by(USRelocationJob.updated_at.desc()).limit(limit)
        if status:
            query = query.where(USRelocationJob.status == status)
        rows = (await db.execute(query)).scalars().all()
        return [_job_dict(row) for row in rows]


async def get_job(job_id: int) -> Optional[dict]:
    async with SessionLocal() as db:
        row = await db.get(USRelocationJob, job_id)
        return _job_dict(row) if row else None


async def _get_job_row(job_id: int) -> Optional[USRelocationJob]:
    async with SessionLocal() as db:
        return await db.get(USRelocationJob, job_id)


async def mark_job_eligible(job_id: int, notify: bool = True) -> dict:
    async with SessionLocal() as db:
        row = await db.get(USRelocationJob, job_id)
        if not row:
            raise KeyError("job not found")
        if row.status not in {"clarification", "manual_required"}:
            raise ValueError(f"cannot mark {row.status} as eligible")
        row.status = "eligible"
        row.clarification_reasons_json = "[]"
        row.updated_at = datetime.utcnow()
        if notify:
            row.notified_at = None
        await db.commit()
    if notify:
        row = await _get_job_row(job_id)
        if row:
            await _notify_job(row)
    return {"status": "eligible", "job_id": job_id}


async def reject_job(job_id: int, reason: str = "rejected by user") -> dict:
    async with SessionLocal() as db:
        row = await db.get(USRelocationJob, job_id)
        if not row:
            raise KeyError("job not found")
        row.status = "rejected"
        reasons = _loads(row.rejection_reasons_json, [])
        reasons.append(reason)
        row.rejection_reasons_json = json.dumps(reasons, ensure_ascii=False)
        row.updated_at = datetime.utcnow()
        await db.commit()
    return {"status": "rejected", "job_id": job_id}


async def approve_job(job_id: int, batch_id: Optional[int] = None,
                      approval_mode: str = "single") -> dict:
    """Approve and attempt one ATS submission; every uncertainty goes manual."""
    async with SessionLocal() as db:
        row = await db.get(USRelocationJob, job_id)
        if not row:
            raise KeyError("job not found")
        if row.status == "submitted":
            return {"status": "submitted", "job_id": job_id, "already": True}
        if row.status != "eligible":
            raise ValueError(f"job status {row.status} is not eligible for submission")
        if not row.apply_supported:
            block_reason = row.apply_block_reason
            row.status = "manual_required"
            row.updated_at = datetime.utcnow()
            app = USRelocationApplication(
                job_id=row.id,
                batch_id=batch_id,
                approval_mode=approval_mode,
                status="manual_required",
                form_snapshot_json=json.dumps({"profile": PROFILE_ANSWERS}, ensure_ascii=False),
                approved_at=datetime.utcnow(),
                error=block_reason,
            )
            db.add(app)
            await db.commit()
            return {"status": "manual_required", "job_id": job_id, "reason": block_reason}
        app = (await db.execute(
            select(USRelocationApplication).where(USRelocationApplication.job_id == row.id)
        )).scalar_one_or_none()
        if app is None:
            app = USRelocationApplication(job_id=row.id)
            db.add(app)
        app.batch_id = batch_id
        app.approval_mode = approval_mode
        app.status = "approved"
        app.approved_at = datetime.utcnow()
        app.form_snapshot_json = json.dumps({"profile": PROFILE_ANSWERS}, ensure_ascii=False)
        row.status = "approved"
        row.approved_at = app.approved_at
        row.updated_at = datetime.utcnow()
        await db.commit()
        await db.refresh(row)
        job_payload = _job_dict(row)

    try:
        result = await submit_application(job_payload)
        new_status, error, confirmation = "submitted", None, result.get("confirmation_text") or "submission confirmed"
    except SubmissionNeedsManual as exc:
        new_status, error, confirmation = "manual_required", exc.reason, None
    except Exception as exc:
        logger.exception("ATS submission failed", job_id=job_id)
        new_status, error, confirmation = "submission_failed", str(exc), None

    async with SessionLocal() as db:
        row = await db.get(USRelocationJob, job_id)
        app = (await db.execute(
            select(USRelocationApplication).where(USRelocationApplication.job_id == job_id)
        )).scalar_one_or_none()
        if row:
            row.status = new_status
            row.updated_at = datetime.utcnow()
            if new_status == "submitted":
                row.submitted_at = datetime.utcnow()
                row.confirmation_text = confirmation
        if app:
            app.status = new_status
            app.error = error
            app.confirmation_text = confirmation
            app.attempt_count = (app.attempt_count or 0) + 1
            if new_status == "submitted":
                app.submitted_at = datetime.utcnow()
        await db.commit()
    return {"status": new_status, "job_id": job_id, "error": error, "confirmation": confirmation}


async def create_submit_all_batch(channel: str = "api") -> dict:
    """Freeze the currently eligible jobs and send one confirmation request."""
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(USRelocationJob)
            .where(USRelocationJob.status == "eligible", USRelocationJob.apply_supported == 1)
            .order_by(USRelocationJob.id)
        )).scalars().all()
        if not rows:
            return {"status": "empty", "jobs": []}
        jobs = [_job_dict(row) for row in rows]
        batch = USRelocationApprovalBatch(
            token=secrets.token_urlsafe(10),
            job_ids_json=json.dumps([row.id for row in rows]),
            source_channel=channel,
            expires_at=datetime.utcnow() + timedelta(hours=_BATCH_TTL_HOURS),
        )
        db.add(batch)
        await db.commit()
        await db.refresh(batch)
        batch_id = batch.id
    if channel == "telegram":
        lines = ["יש לאשר הגשה מרוכזת לרשימה הקפואה הבאה:"]
        for job in jobs:
            lines.append(f"• {job['title']} — {job['company']}")
        lines.append("רק המשרות ברשימה יוגשו; משרות שיתווספו אחר כך לא ייכללו.")
        markup = {"inline_keyboard": [[{
            "text": "✅ אשר הגשה לכל הרשימה",
            "callback_data": f"r:b:{batch_id}:submit",
        }]]}
        await _send_telegram("\n".join(lines), markup)
    return {"status": "pending", "batch_id": batch_id, "jobs": jobs}


async def execute_batch(batch_id: int) -> dict:
    async with SessionLocal() as db:
        batch = await db.get(USRelocationApprovalBatch, batch_id)
        if not batch:
            raise KeyError("batch not found")
        if batch.status != "pending":
            return {"status": batch.status, "batch_id": batch_id, "results": []}
        if batch.expires_at and batch.expires_at < datetime.utcnow():
            batch.status = "expired"
            await db.commit()
            return {"status": "expired", "batch_id": batch_id, "results": []}
        batch.status = "confirmed"
        batch.confirmed_at = datetime.utcnow()
        job_ids = _loads(batch.job_ids_json, [])
        await db.commit()
    results = []
    for job_id in job_ids:
        try:
            results.append(await approve_job(int(job_id), batch_id=batch_id, approval_mode="batch"))
        except Exception as exc:
            results.append({"job_id": job_id, "status": "failed", "error": str(exc)})
    async with SessionLocal() as db:
        batch = await db.get(USRelocationApprovalBatch, batch_id)
        if batch:
            batch.status = "executed"
            await db.commit()
    return {"status": "executed", "batch_id": batch_id, "results": results}


async def list_applications(limit: int = 300) -> list[dict]:
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(USRelocationApplication).order_by(USRelocationApplication.updated_at.desc()).limit(limit)
        )).scalars().all()
        return [_application_dict(row) for row in rows]


async def list_emails(limit: int = 200) -> list[dict]:
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(USRelocationEmailEvent).order_by(USRelocationEmailEvent.received_at.desc()).limit(limit)
        )).scalars().all()
        return [_email_dict(row) for row in rows]


async def _source_state(source: str) -> Optional[USRelocationSourceState]:
    async with SessionLocal() as db:
        return await db.get(USRelocationSourceState, source)


async def _save_source_state(source: str, last_seen_id: str, detail: Optional[dict] = None) -> None:
    async with SessionLocal() as db:
        row = await db.get(USRelocationSourceState, source)
        if row is None:
            row = USRelocationSourceState(source=source)
            db.add(row)
        row.last_seen_id = str(last_seen_id)
        row.last_run_at = datetime.utcnow()
        row.detail_json = json.dumps(detail or {}, ensure_ascii=False)
        await db.commit()


async def _match_job(message: dict) -> Optional[int]:
    text = " ".join([
        message.get("sender") or "",
        message.get("subject") or "",
        message.get("snippet") or "",
        message.get("body") or "",
    ]).lower()
    async with SessionLocal() as db:
        rows = (await db.execute(
            select(USRelocationJob).order_by(USRelocationJob.updated_at.desc()).limit(300)
        )).scalars().all()
    best = None
    best_score = 0
    for row in rows:
        score = 0
        if row.company and row.company.lower() in text:
            score += 3
        if row.title and row.title.lower() in text:
            score += 2
        if row.url and row.url in text:
            score += 5
        if score > best_score:
            best, best_score = row, score
    return best.id if best and best_score >= 3 else None


async def _notify_email(row: USRelocationEmailEvent) -> bool:
    labels = {
        "interview": "📅 הזמנה/תיאום ראיון",
        "assessment": "🧪 מטלה/מבחן בתהליך",
        "rejection": "❌ עדכון דחייה",
        "offer": "🎉 הצעה/שלב תגמול",
        "application_update": "📨 עדכון מועמדות",
        "recruiter": "👤 פניית מגייס",
        "other": "✉️ מייל רלוונטי",
    }
    lines = [labels.get(row.category, labels["other"]), f"מאת: {row.sender or 'unknown'}", f"נושא: {row.subject or 'ללא נושא'}"]
    if row.summary:
        lines.append(row.summary[:700])
    if row.status == "draft_created":
        lines.append("טיוטת תשובה באנגלית נוצרה ב־Gmail (לא נשלחה).")
    elif row.draft_body:
        lines.append("טיוטת תשובה מוכנה; עדיין לא נוצרה ב־Gmail.")
    return await _send_telegram("\n".join(lines))


async def run_gmail_poll() -> dict:
    """Poll only messages received after this agent's activation cursor."""
    if _GMAIL_LOCK.locked():
        return {"status": "busy"}
    async with _GMAIL_LOCK:
        run_id = await _create_run("gmail_poll")
        stats = {"configured": gmail_configured(), "listed": 0, "stored": 0, "drafts": 0, "notified": 0}
        try:
            if not gmail_configured():
                await _finish_run(run_id, "skipped", stats, "Gmail OAuth is not configured")
                return {"status": "skipped", **stats}
            client = GmailClient(poll_account())
            state = await _source_state(GMAIL_STATE_SOURCE)
            if state is None or not state.last_seen_id:
                now_ms = int(datetime.utcnow().timestamp() * 1000)
                await _save_source_state(GMAIL_STATE_SOURCE, str(now_ms), {"initialized": True})
                await _finish_run(run_id, "completed", {**stats, "initialized": True})
                return {"status": "ok", "initialized": True, **stats}
            last_ms = int(state.last_seen_id)
            refs = await client.list_messages_after(last_ms // 1000)
            stats["listed"] = len(refs)
            max_ms = last_ms
            for ref in sorted(refs, key=lambda r: int(r.get("internalDate") or 0)):
                raw_message = await client.get_message(ref["id"])
                labels = set(raw_message.get("labelIds") or [])
                if labels & {"SENT", "DRAFT"}:
                    continue
                message = normalize_message(raw_message)
                if not message["gmail_message_id"] or message["internal_ms"] <= last_ms:
                    continue
                max_ms = max(max_ms, message["internal_ms"])
                category = classify_email(message)
                if category == "other":
                    continue
                related_job_id = await _match_job(message)
                job = await get_job(related_job_id) if related_job_id else None
                draft_subject = draft_body = draft_id = None
                if category in DRAFTABLE_CATEGORIES and draftable_sender(message.get("sender") or ""):
                    draft_subject, draft_body = await draft_email_reply(message, job)
                    to_addr = sender_address(message.get("sender") or "")
                    if to_addr:
                        try:
                            draft = await client.create_draft(to_addr, draft_subject, draft_body, message.get("thread_id"))
                            draft_id = draft.get("id")
                        except Exception:
                            logger.exception("Gmail draft creation failed", message_id=message["gmail_message_id"])
                async with SessionLocal() as db:
                    exists = (await db.execute(
                        select(USRelocationEmailEvent).where(
                            USRelocationEmailEvent.gmail_message_id == message["gmail_message_id"]
                        )
                    )).scalar_one_or_none()
                    if exists is None:
                        row = USRelocationEmailEvent(
                            gmail_message_id=message["gmail_message_id"],
                            thread_id=message["thread_id"],
                            sender=message["sender"],
                            subject=message["subject"],
                            snippet=message["snippet"][:2000],
                            received_at=message["received_at"],
                            category=category,
                            related_job_id=related_job_id,
                            summary=(message["body"] or message["snippet"] or "")[:1200],
                            draft_subject=draft_subject,
                            draft_body=draft_body,
                            gmail_draft_id=draft_id,
                            status="draft_created" if draft_id else "new",
                        )
                        db.add(row)
                        await db.commit()
                        await db.refresh(row)
                        stats["stored"] += 1
                        if draft_id:
                            stats["drafts"] += 1
                        if await _notify_email(row):
                            stats["notified"] += 1
            if max_ms != last_ms:
                await _save_source_state(GMAIL_STATE_SOURCE, str(max_ms))
            await _finish_run(run_id, "completed", stats)
            return {"status": "ok", **stats}
        except Exception as exc:
            logger.exception("Relocation Gmail poll failed")
            await _finish_run(run_id, "failed", stats, str(exc))
            return {"status": "failed", "error": str(exc), **stats}


async def create_draft_for_email(email_event_id: int) -> dict:
    if not gmail_configured():
        raise RuntimeError("Gmail OAuth is not configured")
    async with SessionLocal() as db:
        row = await db.get(USRelocationEmailEvent, email_event_id)
        if not row:
            raise KeyError("email event not found")
        if row.gmail_draft_id:
            return {"status": "draft_created", "draft_id": row.gmail_draft_id, "already": True}
        if row.category not in DRAFTABLE_CATEGORIES or not draftable_sender(row.sender or ""):
            raise ValueError("draft replies are available only for replyable recruiter, interview, assessment, or offer emails")
        job = await db.get(USRelocationJob, row.related_job_id) if row.related_job_id else None
        sender = row.sender
        subject, body = row.draft_subject, row.draft_body
        thread_id = row.thread_id
        row_subject, row_snippet, row_summary = row.subject, row.snippet, row.summary
    if not (subject and body):
        subject, body = await draft_email_reply(
            {"sender": sender, "subject": row_subject, "snippet": row_snippet, "body": row_summary},
            _job_dict(job) if job else None,
        )
    to_addr = sender_address(sender or "")
    if not to_addr:
        raise ValueError("sender address not found")
    draft = await GmailClient(poll_account()).create_draft(to_addr, subject, body, thread_id)
    async with SessionLocal() as db:
        row = await db.get(USRelocationEmailEvent, email_event_id)
        row.draft_subject = subject
        row.draft_body = body
        row.gmail_draft_id = draft.get("id")
        row.status = "draft_created"
        await db.commit()
    return {"status": "draft_created", "draft_id": draft.get("id"), "subject": subject, "body": body}


async def status() -> dict:
    async with SessionLocal() as db:
        counts = {}
        for key in ("new", "eligible", "clarification", "approved", "manual_required", "submitted", "submission_failed", "rejected", "kla_internal"):
            counts[key] = (await db.execute(
                select(func.count(USRelocationJob.id)).where(USRelocationJob.status == key)
            )).scalar_one()
        applications = (await db.execute(select(func.count(USRelocationApplication.id)))).scalar_one()
        emails = (await db.execute(select(func.count(USRelocationEmailEvent.id)))).scalar_one()
        last_runs = (await db.execute(
            select(USRelocationRun).order_by(USRelocationRun.started_at.desc()).limit(10)
        )).scalars().all()
    return {
        "agent": "Relocate USA",
        "counts": counts,
        "applications": applications,
        "email_events": emails,
        "config": {
            "sources": configured_sources(),
            "gmail_configured": gmail_configured(),
            "gmail_account": poll_account(),
            "application_email": PROFILE_ANSWERS["email"],
            "autosubmit_enabled": AUTOSUBMIT_ENABLED,
            "resume_exists": resume_path().exists(),
            "resume_path": str(resume_path()),
            "base_salary_default": DEFAULT_BASE_SALARY,
        },
        "last_runs": [
            {
                "id": row.id,
                "run_type": row.run_type,
                "status": row.status,
                "stats": _loads(row.stats_json, {}),
                "error": row.error,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            }
            for row in last_runs
        ],
    }


async def _telegram_result_message(kind: str, result: dict) -> None:
    if kind == "approve":
        if result.get("status") == "submitted":
            await _send_telegram(f"✅ המועמדות הוגשה ואומתה.\n{str(result.get('confirmation') or '')[:500]}")
        elif result.get("status") == "manual_required":
            await _send_telegram(f"⚠️ לא בוצעה הגשה אוטומטית — נדרש טיפול ידני.\n{result.get('reason') or result.get('error') or ''}")
        else:
            await _send_telegram(f"❌ ההגשה לא אומתה ולא סומנה כהוגשה.\n{result.get('error') or 'unknown error'}")
    elif kind == "reject":
        await _send_telegram("❌ המשרה נדחתה.")
    elif kind == "eligible":
        await _send_telegram("✅ המשרה סומנה כמתאימה. אם ה־ATS נתמך יופיע כפתור הגשה.")
    elif kind == "batch":
        counts = {}
        for item in result.get("results", []):
            counts[item.get("status", "unknown")] = counts.get(item.get("status", "unknown"), 0) + 1
        await _send_telegram("סיכום הגשה מרוכזת: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    elif kind == "scan":
        await _send_telegram(
            f"סריקת Relocate USA הושלמה: נאספו {result.get('collected', 0)} משרות, "
            f"חדשות {result.get('new', 0)}, מתאימות {result.get('eligible', 0)}, "
            f"לבירור {result.get('clarification', 0)}."
        )
    elif kind == "status":
        counts = result.get("counts", {})
        await _send_telegram(
            f"סטטוס Relocate USA: מתאימות {counts.get('eligible', 0)}, לבירור {counts.get('clarification', 0)}, "
            f"הוגשו {counts.get('submitted', 0)}, ידניות {counts.get('manual_required', 0)}."
        )
    elif kind == "pending":
        jobs = result.get("clarification_jobs", [])
        if not jobs:
            await _send_telegram("אין כרגע משרות לבירור.")
        else:
            lines = ["משרות לבירור:"]
            lines.extend(f"• {job['title']} — {job['company']}" for job in jobs)
            await _send_telegram("\n".join(lines))


async def handle_telegram_command(text: str) -> dict:
    """Handle r:* callback data and /reloc bot commands from messenger."""
    data = (text or "").strip()
    if data.startswith("j:"):
        _, job_id, action = data.split(":", 2)
        if action == "approve":
            result = await approve_job(int(job_id))
            await _telegram_result_message("approve", result)
            return result
        if action == "reject":
            result = await reject_job(int(job_id), "rejected from Telegram")
            await _telegram_result_message("reject", result)
            return result
        if action == "eligible":
            result = await mark_job_eligible(int(job_id))
            await _telegram_result_message("eligible", result)
            return result
    if data.startswith("b:"):
        _, batch_id, action = data.split(":", 2)
        if action == "submit":
            result = await execute_batch(int(batch_id))
            await _telegram_result_message("batch", result)
            return result
    if data in {"/reloc", "/reloc_help"}:
        result = {"status": "help", "commands": ["/reloc_scan", "/reloc_pending", "/reloc_status", "/reloc_submit_all"]}
        await _send_telegram("פקודות Relocate USA: /reloc_scan · /reloc_pending · /reloc_status · /reloc_submit_all")
        return result
    if data == "/reloc_scan":
        result = await run_job_scan()
        await _telegram_result_message("scan", result)
        return result
    if data == "/reloc_pending":
        jobs = await list_jobs(status="clarification", limit=20)
        result = {"status": "ok", "clarification_jobs": jobs}
        await _telegram_result_message("pending", result)
        return result
    if data == "/reloc_status":
        result = await status()
        await _telegram_result_message("status", result)
        return result
    if data == "/reloc_submit_all":
        return await create_submit_all_batch(channel="telegram")
    return {"status": "unknown_command"}
