"""Mocked tests for the Relocate USA agent.

No Gmail, ATS, LLM, or external HTTP calls are made. External boundaries are
monkeypatched at the service layer.
"""
import base64
import json
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from agents.us_relocation import service
from agents.us_relocation.application import detect_submission_support
from agents.us_relocation.classification import classify_job
from agents.us_relocation.gmail_client import GmailClient, classify_email, draftable_sender
from database import (
    SessionLocal,
    USRelocationApplication,
    USRelocationApprovalBatch,
    USRelocationEmailEvent,
    USRelocationJob,
    USRelocationRun,
    USRelocationSourceState,
)

APP_PIN = "test-pin-1234"


async def _clear_relocation_tables():
    async with SessionLocal() as db:
        for model in (
            USRelocationApplication,
            USRelocationApprovalBatch,
            USRelocationEmailEvent,
            USRelocationSourceState,
            USRelocationRun,
            USRelocationJob,
        ):
            await db.execute(delete(model))
        await db.commit()


async def _job(**overrides) -> int:
    defaults = {
        "fingerprint": f"fp-{datetime.utcnow().timestamp()}",
        "source": "test",
        "track": "external",
        "title": "Senior Software Engineer",
        "company": "Acme",
        "location": "Austin, TX",
        "url": "https://boards.greenhouse.io/acme/jobs/1",
        "description": "visa sponsorship and international relocation assistance",
        "status": "eligible",
        "visa_status": "explicit",
        "relocation_status": "explicit",
        "seniority_status": "allowed",
        "location_bucket": "tx_az",
        "salary_answer": 250000,
        "apply_supported": 0,
    }
    defaults.update(overrides)
    async with SessionLocal() as db:
        row = USRelocationJob(**defaults)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return row.id


def test_classification_requires_explicit_visa_and_relocation():
    eligible = classify_job({
        "title": "Staff Software Engineer",
        "company": "Acme",
        "location": "Austin, TX",
        "description": "We offer visa sponsorship and international relocation assistance. Base pay range is $180,000-$300,000.",
    })
    assert eligible["status"] == "eligible"
    assert eligible["location_bucket"] == "tx_az"
    assert eligible["salary_answer"] == 260000

    no_visa = classify_job({
        "title": "Senior Software Engineer",
        "company": "Acme",
        "location": "Phoenix, AZ",
        "description": "International relocation package included.",
    })
    assert no_visa["status"] == "rejected"
    assert "visa sponsorship not explicitly stated" in json.loads(no_visa["rejection_reasons_json"])

    unclear_relocation = classify_job({
        "title": "Senior Software Engineer",
        "company": "Acme",
        "location": "New York, NY",
        "description": "Visa sponsorship is available. Relocation assistance is available.",
    })
    assert unclear_relocation["status"] == "clarification"
    assert "relocation support is mentioned but not confirmed as international" in json.loads(unclear_relocation["clarification_reasons_json"])

    no_relocation = classify_job({
        "title": "Senior Software Engineer",
        "company": "Acme",
        "location": "Austin, TX",
        "description": "We sponsor employment visas for qualified candidates.",
    })
    assert no_relocation["status"] == "rejected"
    assert "relocation assistance not explicitly stated" in json.loads(no_relocation["rejection_reasons_json"])

    vehicle_role = classify_job({
        "title": "Staff Vehicle Attributes Engineer",
        "company": "MobilityCo",
        "location": "Banbury, UK",
        "description": "Visa sponsorship is available. International relocation to Foster City, CA is required after 12 months.",
    })
    assert vehicle_role["status"] == "rejected"
    assert "role appears junior or outside software engineering" in json.loads(vehicle_role["rejection_reasons_json"])

    training_role = classify_job({
        "title": "Head of Technical Training",
        "company": "AI Co",
        "location": "San Francisco, CA",
        "description": "Visa sponsorship is available. Relocation support is available.",
    })
    assert training_role["status"] == "rejected"
    assert "role appears junior or outside software engineering" in json.loads(training_role["rejection_reasons_json"])


def test_ats_support_is_fail_closed():
    assert detect_submission_support("https://boards.greenhouse.io/acme/jobs/1")[0] is True
    assert detect_submission_support("https://jobs.lever.co/acme/abc")[0] is True
    supported, reason = detect_submission_support("https://acme.myworkdayjobs.com/en-US/job/1")
    assert supported is False and "manual" in reason
    supported, reason = detect_submission_support("https://kla.example/jobs/1", track="kla_internal")
    assert supported is False and "manual" in reason
    supported, reason = detect_submission_support("https://unknown.example/jobs/1")
    assert supported is False and "unsupported" in reason


def test_email_classification_and_no_send_method():
    assert classify_email({"subject": "Interview availability for Senior Engineer", "body": "Can you share times?"}) == "interview"
    assert classify_email({"subject": "Application update", "body": "Unfortunately we are not moving forward."}) == "rejection"
    assert classify_email({"subject": "Coding assessment", "body": "Please complete this HackerRank assessment."}) == "assessment"
    assert classify_email({"subject": "Family photos", "body": "Dinner on Friday"}) == "other"
    assert classify_email({
        "sender": "Schwab Alerts <donotreply@mail.schwab.com>",
        "subject": "Schwab Alerts",
        "body": "Your trade was executed in your Schwab account. Settlement date: 12/15/2026. UNSUBSCRIBE https://click.mails.schwab.com/?qs=randomrolepositionavailability",
    }) == "other"
    assert classify_email({
        "sender": "Bank Alerts <alerts@bank.example>",
        "subject": "Account alert",
        "body": "Your statement is available. Open position balance and schedule are shown.",
    }) == "other"
    assert classify_email({
        "sender": "Greenhouse <no-reply@greenhouse.io>",
        "subject": "Thank you for applying",
        "body": "We received your application for the Senior Software Engineer role.",
    }) == "application_update"
    assert not draftable_sender("Schwab Alerts <donotreply@mail.schwab.com>")
    assert draftable_sender("Recruiter <recruiter@example.com>")
    assert not hasattr(GmailClient(), "send_message")
    assert not hasattr(GmailClient(), "send")


async def test_single_approval_submits_once(monkeypatch):
    await _clear_relocation_tables()
    job_id = await _job(apply_supported=1, fingerprint="approve-once")

    async def fake_submit(job):
        return {"confirmation_text": "Application submitted successfully", "final_url": job["url"]}

    monkeypatch.setattr(service, "submit_application", fake_submit)
    result = await service.approve_job(job_id)
    assert result["status"] == "submitted"

    async with SessionLocal() as db:
        job = await db.get(USRelocationJob, job_id)
        app = (await db.execute(select(USRelocationApplication))).scalar_one()
        assert job.status == "submitted"
        assert job.submitted_at is not None
        assert app.status == "submitted"
        assert app.attempt_count == 1

    assert (await service.approve_job(job_id))["already"] is True
    async with SessionLocal() as db:
        app = (await db.execute(select(USRelocationApplication))).scalar_one()
        assert app.attempt_count == 1


async def test_approval_on_unsupported_ats_fails_closed_to_manual(monkeypatch):
    await _clear_relocation_tables()
    job_id = await _job(
        apply_supported=0,
        apply_block_reason="ATS host requires manual handling: acme.myworkdayjobs.com",
        fingerprint="manual-required",
    )

    async def must_not_run(job):
        raise AssertionError("unsupported ATS should not be submitted")

    monkeypatch.setattr(service, "submit_application", must_not_run)
    result = await service.approve_job(job_id)
    assert result["status"] == "manual_required"
    async with SessionLocal() as db:
        assert (await db.get(USRelocationJob, job_id)).status == "manual_required"
        assert (await db.execute(select(USRelocationApplication))).scalar_one().status == "manual_required"


async def test_submit_all_batch_uses_frozen_job_list(monkeypatch):
    await _clear_relocation_tables()
    first = await _job(apply_supported=1, fingerprint="batch-1", title="Staff Engineer")
    second = await _job(apply_supported=1, fingerprint="batch-2", title="Principal Engineer")

    batch = await service.create_submit_all_batch(channel="api")
    assert batch["status"] == "pending"
    assert {j["id"] for j in batch["jobs"]} == {first, second}

    third = await _job(apply_supported=1, fingerprint="batch-3", title="Late Job")
    submitted = []

    async def fake_submit(job):
        submitted.append(job["id"])
        return {"confirmation_text": "Application received"}

    monkeypatch.setattr(service, "submit_application", fake_submit)
    result = await service.execute_batch(batch["batch_id"])
    assert result["status"] == "executed"
    assert submitted == [first, second]
    assert third not in submitted
    async with SessionLocal() as db:
        batch_row = await db.get(USRelocationApprovalBatch, batch["batch_id"])
        assert batch_row.status == "executed"
        assert json.loads(batch_row.job_ids_json) == [first, second]


async def test_expired_batch_cannot_execute():
    await _clear_relocation_tables()
    job_id = await _job(apply_supported=1, fingerprint="expired-batch")
    async with SessionLocal() as db:
        batch = USRelocationApprovalBatch(
            token="expired-token",
            job_ids_json=json.dumps([job_id]),
            status="pending",
            expires_at=datetime.utcnow() - timedelta(minutes=1),
        )
        db.add(batch)
        await db.commit()
        await db.refresh(batch)
        batch_id = batch.id
    result = await service.execute_batch(batch_id)
    assert result["status"] == "expired"
    async with SessionLocal() as db:
        assert (await db.get(USRelocationJob, job_id)).status == "eligible"


async def test_relocation_api_requires_parent_or_admin(client):
    resp = await client.get("/api/relocation/status")
    assert resp.status_code == 403
    resp = await client.get("/api/relocation/status", headers={"x-app-pin": APP_PIN})
    assert resp.status_code == 200
    assert resp.json()["agent"] == "Relocate USA"


async def test_router_submit_and_email_endpoints(client, monkeypatch):
    await _clear_relocation_tables()
    job_id = await _job(apply_supported=1, fingerprint="api-approve")

    async def fake_submit(job):
        return {"confirmation_text": "Application received"}

    monkeypatch.setattr(service, "submit_application", fake_submit)
    resp = await client.post(f"/api/relocation/jobs/{job_id}/approve", headers={"x-app-pin": APP_PIN})
    assert resp.status_code == 200
    assert resp.json()["status"] == "submitted"

    async with SessionLocal() as db:
        email = USRelocationEmailEvent(
            gmail_message_id="m1",
            sender="Recruiter <recruiter@example.com>",
            subject="Interview availability",
            snippet="Can you share times?",
            category="interview",
            status="new",
        )
        db.add(email)
        await db.commit()
        await db.refresh(email)
        email_id = email.id

    monkeypatch.setattr(service, "gmail_configured", lambda: True)

    class FakeGmail:
        def __init__(self, *args, **kwargs):
            pass

        async def create_draft(self, to_addr, subject, body, thread_id=None):
            return {"id": "draft-1"}

    monkeypatch.setattr(service, "GmailClient", FakeGmail)
    resp = await client.post(f"/api/relocation/emails/{email_id}/draft", headers={"x-app-pin": APP_PIN})
    assert resp.status_code == 200
    assert resp.json()["draft_id"] == "draft-1"


async def test_telegram_callback_rejects_job():
    await _clear_relocation_tables()
    job_id = await _job(fingerprint="telegram-reject")
    result = await service.handle_telegram_command(f"j:{job_id}:reject")
    assert result["status"] == "rejected"
    async with SessionLocal() as db:
        assert (await db.get(USRelocationJob, job_id)).status == "rejected"


async def test_job_scan_classifies_and_notifies_once(monkeypatch):
    await _clear_relocation_tables()
    sent = []

    async def fake_collect_jobs():
        return [{
            "source": "greenhouse",
            "external_id": "1",
            "title": "Staff Software Engineer",
            "company": "Acme",
            "location": "Austin, TX",
            "url": "https://boards.greenhouse.io/acme/jobs/1",
            "description": "Visa sponsorship and international relocation assistance included. Salary $180,000-$300,000.",
        }]

    async def no_llm(job, classification):
        return classification

    async def fake_send(text, reply_markup=None):
        sent.append((text, reply_markup))
        return True

    monkeypatch.setattr(service, "collect_jobs", fake_collect_jobs)
    monkeypatch.setattr(service, "refine_unclear_with_llm", no_llm)
    monkeypatch.setattr(service, "_send_telegram", fake_send)

    result = await service.run_job_scan()
    assert result["status"] == "ok"
    assert result["eligible"] == 1 and result["notified"] == 1
    assert sent and sent[0][1]["inline_keyboard"][0][0]["callback_data"].endswith(":approve")

    sent.clear()
    result = await service.run_job_scan()
    assert result["new"] == 0 and result["notified"] == 0
    assert not any((markup or {}).get("inline_keyboard") for _, markup in sent)


async def test_gmail_poll_processes_only_new_messages_and_creates_draft(monkeypatch):
    await _clear_relocation_tables()
    old_ms = int((datetime.utcnow() - timedelta(minutes=10)).timestamp() * 1000)
    await service._save_source_state(service.GMAIL_STATE_SOURCE, str(old_ms))
    now_ms = old_ms + 60_000
    body = base64.urlsafe_b64encode(
        b"Can you share interview availability for the Senior Software Engineer role?"
    ).decode()
    raw = {
        "id": "new-mail-1",
        "threadId": "thread-1",
        "internalDate": str(now_ms),
        "snippet": "Interview availability",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Recruiter <recruiter@example.com>"},
                {"name": "Subject", "value": "Interview availability"},
            ],
            "body": {"data": body},
        },
    }
    drafts = []

    class FakeGmail:
        def __init__(self, *args, **kwargs):
            pass

        async def list_messages_after(self, epoch_seconds):
            return [{"id": raw["id"]}]

        async def get_message(self, message_id):
            return raw

        async def create_draft(self, to_addr, subject, body, thread_id=None):
            drafts.append((to_addr, subject, body, thread_id))
            return {"id": "draft-new-1"}

    async def fake_draft_reply(message, job=None):
        return "Re: Interview availability", "Thank you. I am available for next steps."

    async def fake_send(text, reply_markup=None):
        return True

    monkeypatch.setattr(service, "gmail_configured", lambda: True)
    monkeypatch.setattr(service, "GmailClient", FakeGmail)
    monkeypatch.setattr(service, "draft_email_reply", fake_draft_reply)
    monkeypatch.setattr(service, "_send_telegram", fake_send)

    result = await service.run_gmail_poll()
    assert result["status"] == "ok"
    assert result["stored"] == 1 and result["drafts"] == 1
    assert drafts and drafts[0][0] == "recruiter@example.com"

    result = await service.run_gmail_poll()
    assert result["stored"] == 0
    async with SessionLocal() as db:
        assert (await db.execute(select(USRelocationEmailEvent))).scalars().all()[0].gmail_message_id == "new-mail-1"


async def test_gmail_poll_ignores_financial_trade_alert(monkeypatch):
    await _clear_relocation_tables()
    old_ms = int((datetime.utcnow() - timedelta(minutes=10)).timestamp() * 1000)
    await service._save_source_state(service.GMAIL_STATE_SOURCE, str(old_ms))
    now_ms = old_ms + 60_000
    body = base64.urlsafe_b64encode(
        b"Your trade was executed in your Schwab account ending in 839. "
        b"Settlement date: 12/15/2026 Action: Bought Quantity: 1 Symbol: CRWD. "
        b"UNSUBSCRIBE https://click.mails.schwab.com/?qs=positionroleavailability"
    ).decode()
    raw = {
        "id": "schwab-alert-1",
        "threadId": "thread-schwab",
        "internalDate": str(now_ms),
        "snippet": "Your trade was executed",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Schwab Alerts <donotreply@mail.schwab.com>"},
                {"name": "Subject", "value": "Schwab Alerts"},
            ],
            "body": {"data": body},
        },
    }
    sent = []

    class FakeGmail:
        def __init__(self, *args, **kwargs):
            pass

        async def list_messages_after(self, epoch_seconds):
            return [{"id": raw["id"]}]

        async def get_message(self, message_id):
            return raw

        async def create_draft(self, *args, **kwargs):
            raise AssertionError("financial alerts must never create job-search drafts")

    async def fake_send(text, reply_markup=None):
        sent.append(text)
        return True

    monkeypatch.setattr(service, "gmail_configured", lambda: True)
    monkeypatch.setattr(service, "GmailClient", FakeGmail)
    monkeypatch.setattr(service, "_send_telegram", fake_send)

    result = await service.run_gmail_poll()
    assert result["status"] == "ok"
    assert result["listed"] == 1
    assert result["stored"] == 0
    assert result["drafts"] == 0
    assert result["notified"] == 0
    assert sent == []
    async with SessionLocal() as db:
        assert (await db.execute(select(USRelocationEmailEvent))).scalars().all() == []
        state = await db.get(USRelocationSourceState, service.GMAIL_STATE_SOURCE)
        assert int(state.last_seen_id) == now_ms
