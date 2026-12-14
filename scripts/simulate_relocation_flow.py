"""QA worker for Relocate USA.

Runs the real API and persistence flow against scratch sqlite databases. ATS
and Gmail are represented by local fakes, so the default sections are free and
never submit a real application. ``--section ui`` needs Playwright+Chrome.
``--section llm --live`` is the only section that may call OpenAI.
"""
import argparse
import asyncio
import base64
import json
import os
import socket
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

load_dotenv()

_parser = argparse.ArgumentParser()
_parser.add_argument("--section", choices=["api", "scan", "approval", "gmail", "ui", "llm", "all"], default="all")
_parser.add_argument("--ui", action="store_true", help="include the browser worker in --section all")
_parser.add_argument("--live", action="store_true", help="allow live LLM calls in --section llm")
_parser.add_argument("--seed", type=int, default=7)
_parser.add_argument("--verbose", action="store_true")
ARGS = _parser.parse_args()

TMP_DIR = Path(tempfile.mkdtemp(prefix="relocation_qa_"))
SEED_FILE = TMP_DIR / "relocation_jobs.json"
RESUME_FILE = TMP_DIR / "Yaniv_Lugassy_Resume.docx"
NUTRITION_DB = TMP_DIR / "nutrition_qa.db"

SEED_JOBS = {
    "jobs": [
        {
            "external_id": "gh-single",
            "title": "Senior Software Engineer",
            "company": "Austin Cloud Corp",
            "location": "Austin, TX",
            "url": "https://boards.greenhouse.io/qa/jobs/101",
            "description": "Senior distributed systems role. We provide work visa sponsorship for candidates relocating from Israel and international relocation support. Salary range $180,000 - $300,000 USD per year.",
        },
        {
            "external_id": "gh-batch-1",
            "title": "Staff Platform Engineer",
            "company": "Phoenix Data Inc",
            "location": "Phoenix, AZ",
            "url": "https://boards.greenhouse.io/qa/jobs/102",
            "description": "Staff platform role. Visa sponsorship is available and we provide global mobility support for international relocation.",
        },
        {
            "external_id": "lever-batch-2",
            "title": "Principal Backend Engineer",
            "company": "New York Systems",
            "location": "New York, NY",
            "url": "https://jobs.lever.co/qa/103",
            "description": "Principal backend role. Immigration sponsorship and international relocation assistance are available for candidates outside the United States.",
        },
        {
            "external_id": "manual-linkedin",
            "title": "Senior Cloud Engineer",
            "company": "Seattle Infra",
            "location": "Seattle, WA",
            "url": "https://www.linkedin.com/jobs/view/104",
            "description": "Senior cloud role. Work visa sponsorship and international relocation package are available.",
        },
        {
            "external_id": "generic-relocation",
            "title": "Senior AI Engineer",
            "company": "Boston Robotics",
            "location": "Boston, MA",
            "url": "https://jobs.lever.co/qa/105",
            "description": "Senior AI role. Visa sponsorship is available. Relocation assistance is offered.",
        },
        {
            "external_id": "no-sponsorship",
            "title": "Senior Software Engineer",
            "company": "Local Only Corp",
            "location": "Chicago, IL",
            "url": "https://boards.greenhouse.io/qa/jobs/106",
            "description": "Senior software role. No visa sponsorship is available and relocation support is domestic only.",
        },
        {
            "external_id": "kla-001",
            "track": "kla_internal",
            "title": "Senior Engineering Lead",
            "company": "KLA",
            "location": "Austin, TX",
            "url": "https://internal.kla.example/jobs/kla-001",
            "description": "Internal KLA transfer listing for tracking only.",
        },
    ]
}
SEED_FILE.write_text(json.dumps(SEED_JOBS, ensure_ascii=False), encoding="utf-8")
RESUME_FILE.write_bytes(b"QA resume placeholder")

REAL_OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
os.environ.setdefault("ADMIN_PIN", f"qa{uuid.uuid4().hex[:8]}")
os.environ["CHILD_PIN"] = f"child{uuid.uuid4().hex[:6]}"
os.environ["RELOC_SEED_FILE"] = str(SEED_FILE)
os.environ["RELOC_GREENHOUSE_COMPANIES"] = ""
os.environ["RELOC_LEVER_COMPANIES"] = ""
os.environ["RELOC_JOB_RSS_FEEDS"] = ""
os.environ["RELOC_KLA_FEED_URL"] = ""
os.environ["RELOC_ARBEITNOW"] = "0"
os.environ["RELOC_MONITOR_EMAIL"] = "monitor@example.com"
os.environ["RELOC_APPLICATION_EMAIL"] = "apply@example.com"
os.environ["RELOC_RESUME_PATH"] = str(RESUME_FILE)
os.environ["RELOC_BASE_SALARY"] = "250000"
os.environ["RELOC_AUTOSUBMIT_ENABLED"] = "1"
os.environ["GMAIL_CLIENT_ID"] = "qa-client"
os.environ["GMAIL_CLIENT_SECRET"] = "qa-secret"
os.environ["GMAIL_REFRESH_TOKEN"] = "qa-refresh"
os.environ["GMAIL_ACCESS_TOKEN"] = ""
os.environ["NUTRITION_DATABASE_URL"] = f"sqlite+aiosqlite:///{NUTRITION_DB.as_posix()}"
os.environ.setdefault("NUTRITION_POOL", "null")
if not ARGS.live:
    os.environ["OPENAI_API_KEY"] = ""

from qa_scratch import redirect_dbs_to_scratch  # noqa: E402
redirect_dbs_to_scratch()

import main as main_module  # noqa: E402
from agents.us_relocation import service  # noqa: E402
from agents.us_relocation.gmail_client import GmailClient  # noqa: E402
from database import (  # noqa: E402
    SessionLocal,
    USRelocationApprovalBatch,
    USRelocationJob,
)

PIN = os.environ["ADMIN_PIN"]
ADMIN = {"x-app-pin": PIN}
CHILD = {"x-app-pin": os.environ["CHILD_PIN"]}
CHECKS = []
TELEGRAM_SENT = []
SUBMIT_CALLS = []
DRAFT_CALLS = []
SCAN_DONE = False
GMAIL_INITIALIZED = False


async def _fake_telegram(text: str, reply_markup=None) -> bool:
    TELEGRAM_SENT.append({"text": text, "reply_markup": reply_markup})
    return True


async def _fake_submit(job: dict) -> dict:
    SUBMIT_CALLS.append(job["id"])
    return {
        "status": "submitted",
        "confirmation_text": f"QA application received for {job['title']}",
        "form_snapshot": {"mock": True},
    }


async def _fake_draft(message: dict, job=None) -> tuple[str, str]:
    return (
        f"Re: {message.get('subject') or 'Your message'}",
        "Thank you for reaching out. I am interested in continuing the process "
        "and would be happy to coordinate the next step.\n\nBest regards,\nYaniv Lugassy",
    )


def _gmail_message(message_id: str, internal_ms: int, sender: str, subject: str,
                   body: str, labels=None) -> dict:
    encoded = base64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii")
    return {
        "id": message_id,
        "threadId": f"thread-{message_id}",
        "internalDate": str(internal_ms),
        "labelIds": list(labels or ["INBOX"]),
        "snippet": body[:120],
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": sender},
                {"name": "Subject", "value": subject},
            ],
            "body": {"data": encoded},
        },
    }


class FakeGmailClient:
    refs: list[dict] = []
    messages: dict[str, dict] = {}

    def __init__(self, user: str):
        self.user = user

    async def list_messages_after(self, epoch_seconds: int, limit: int = 50):
        return self.refs

    async def get_message(self, message_id: str):
        return self.messages[message_id]

    async def create_draft(self, to_addr: str, subject: str, body: str,
                           thread_id=None):
        DRAFT_CALLS.append({"to": to_addr, "subject": subject, "body": body, "thread_id": thread_id})
        return {"id": f"qa-draft-{len(DRAFT_CALLS)}"}


service._send_telegram = _fake_telegram
service.submit_application = _fake_submit
service.draft_email_reply = _fake_draft
service.GmailClient = FakeGmailClient


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    return bool(ok)


class RelocationQA:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.jobs: dict[str, dict] = {}
        self.emails: list[dict] = []

    async def req(self, method: str, path: str, name: str, expected: int = 200,
                  headers=None, **kwargs) -> httpx.Response:
        response = await self.client.request(method, path, headers=headers or ADMIN, **kwargs)
        check(name, response.status_code == expected,
              f"{method} {path} -> {response.status_code} expected {expected}")
        return response

    async def ensure_scan(self) -> None:
        global SCAN_DONE
        if not SCAN_DONE:
            await self.scan()

    async def api(self) -> None:
        r = await self.client.get("/api/relocation/status")
        check("R1 anonymous child scope is rejected", r.status_code == 403, f"got {r.status_code}")
        r = await self.client.get("/api/relocation/status", headers={"x-app-pin": "wrong"})
        check("R2 wrong PIN is rejected", r.status_code == 401, f"got {r.status_code}")
        r = await self.client.get("/api/relocation/status", headers=CHILD)
        check("R3 child role is rejected", r.status_code == 403, f"got {r.status_code}")
        r = await self.req("GET", "/api/relocation/status", "R4 admin status", expected=200)
        data = r.json()
        check("R5 status reports Relocate USA", data.get("agent") == "Relocate USA")
        check("R6 seed source is configured", bool((data.get("config") or {}).get("sources", {}).get("seed_file")))
        r = await self.client.get("/api/relocation/jobs", headers=CHILD)
        check("R7 child cannot list jobs", r.status_code == 403, f"got {r.status_code}")

    async def scan(self) -> None:
        global SCAN_DONE
        r = await self.req("POST", "/api/relocation/run-scan", "S1 run seeded scan", expected=200)
        data = r.json()
        check("S2 scan collected all seeds", data.get("collected") == len(SEED_JOBS["jobs"]),
              f"collected={data.get('collected')}")
        check("S3 scan inserted all seeds", data.get("new") == len(SEED_JOBS["jobs"]),
              f"new={data.get('new')}")
        jobs_response = await self.req("GET", "/api/relocation/jobs", "S4 list all jobs")
        self.jobs = {job["external_id"]: job for job in jobs_response.json().get("jobs", [])}
        expected = {
            "gh-single": ("eligible", True),
            "gh-batch-1": ("eligible", True),
            "lever-batch-2": ("eligible", True),
            "manual-linkedin": ("eligible", False),
            "generic-relocation": ("clarification", True),
            "no-sponsorship": ("rejected", True),
            "kla-001": ("kla_internal", False),
        }
        for external_id, (status, supported) in expected.items():
            job = self.jobs.get(external_id)
            check(f"S5 {external_id} exists", job is not None)
            if not job:
                continue
            check(f"S6 {external_id} status={status}", job.get("status") == status,
                  f"got {job.get('status')}")
            check(f"S7 {external_id} apply_supported={supported}",
                  bool(job.get("apply_supported")) == supported,
                  f"got {job.get('apply_supported')} ({job.get('apply_block_reason')})")
        single = self.jobs.get("gh-single") or {}
        check("S8 top-third salary answer", single.get("salary_answer") == 260000,
              f"got {single.get('salary_answer')}")
        check("S9 eligible jobs notify Telegram", len(TELEGRAM_SENT) >= 5,
              f"sent={len(TELEGRAM_SENT)}")
        first_markup = (TELEGRAM_SENT[0].get("reply_markup") or {}).get("inline_keyboard") if TELEGRAM_SENT else []
        check("S10 eligible notification has approve/reject buttons", bool(first_markup),
              f"markup={first_markup}")
        r = await self.req("POST", "/api/relocation/run-scan", "S11 second scan", expected=200)
        data = r.json()
        check("S12 fingerprint dedupe", data.get("new") == 0, f"new={data.get('new')}")
        SCAN_DONE = True

    async def approval(self) -> None:
        await self.ensure_scan()
        clarify = self.jobs["generic-relocation"]
        r = await self.req("POST", f"/api/relocation/jobs/{clarify['id']}/eligible",
                           "A1 clarification can be manually verified")
        check("A2 verified status", r.json().get("status") == "eligible")
        r = await self.req("POST", f"/api/relocation/jobs/{clarify['id']}/reject",
                           "A3 verified job can be rejected")
        check("A4 rejected status", r.json().get("status") == "rejected")

        manual = self.jobs["manual-linkedin"]
        r = await self.req("POST", f"/api/relocation/jobs/{manual['id']}/approve",
                           "A5 unsupported ATS approval")
        check("A6 unsupported ATS fails closed", r.json().get("status") == "manual_required",
              r.text[:160])
        check("A7 unsupported ATS was never submitted", manual["id"] not in SUBMIT_CALLS)

        single = self.jobs["gh-single"]
        r = await self.req("POST", f"/api/relocation/jobs/{single['id']}/approve",
                           "A8 supported single approval")
        check("A9 supported submission confirmed", r.json().get("status") == "submitted",
              r.text[:180])
        check("A10 ATS fake called once", SUBMIT_CALLS.count(single["id"]) == 1,
              f"calls={SUBMIT_CALLS}")
        r = await self.req("POST", f"/api/relocation/jobs/{single['id']}/approve",
                           "A11 second approval is idempotent")
        check("A12 already submitted", bool(r.json().get("already")))
        check("A13 no duplicate ATS call", SUBMIT_CALLS.count(single["id"]) == 1)

        r = await self.req("POST", "/api/relocation/submit-all?channel=api",
                           "A14 create frozen submit-all batch")
        batch = r.json()
        frozen_ids = [job["id"] for job in batch.get("jobs", [])]
        expected_ids = sorted([self.jobs["gh-batch-1"]["id"], self.jobs["lever-batch-2"]["id"]])
        check("A15 batch froze only currently eligible supported jobs",
              sorted(frozen_ids) == expected_ids, f"frozen={frozen_ids}")
        r = await self.req("POST", f"/api/relocation/batches/{batch['batch_id']}/execute",
                           "A16 execute confirmed batch")
        statuses = [item.get("status") for item in r.json().get("results", [])]
        check("A17 batch submitted every frozen job", statuses == ["submitted"] * len(expected_ids),
              f"statuses={statuses}")
        r = await self.req("POST", f"/api/relocation/batches/{batch['batch_id']}/execute",
                           "A18 batch cannot execute twice")
        check("A19 executed batch stays executed", r.json().get("status") == "executed")

        apps = await self.req("GET", "/api/relocation/applications", "A20 list applications")
        submitted = [a for a in apps.json().get("applications", []) if a.get("status") == "submitted"]
        check("A21 application ledger has confirmations",
              len(submitted) == 3 and all(a.get("confirmation_text") for a in submitted),
              f"submitted={len(submitted)}")

        # Expired batches fail closed and never submit.
        async with SessionLocal() as db:
            row = await db.get(USRelocationJob, self.jobs["gh-batch-1"]["id"])
            row.status = "eligible"
            row.apply_supported = 1
            await db.commit()
        created = await self.req("POST", "/api/relocation/submit-all?channel=api",
                                 "A22 create expiring batch")
        async with SessionLocal() as db:
            row = await db.get(USRelocationApprovalBatch, created.json()["batch_id"])
            row.expires_at = datetime.utcnow() - timedelta(seconds=1)
            await db.commit()
        before = len(SUBMIT_CALLS)
        r = await self.req("POST", f"/api/relocation/batches/{created.json()['batch_id']}/execute",
                           "A23 expired batch rejected")
        check("A24 expired batch did not submit", r.json().get("status") == "expired" and len(SUBMIT_CALLS) == before)
        async with SessionLocal() as db:
            row = await db.get(USRelocationJob, self.jobs["gh-batch-1"]["id"])
            row.status = "submitted"
            await db.commit()

    async def gmail(self) -> None:
        global GMAIL_INITIALIZED
        await self.ensure_scan()
        r = await self.req("POST", "/api/relocation/run-gmail", "G1 initialize Gmail cursor")
        check("G2 first run initializes cursor", bool(r.json().get("initialized")),
              r.text[:160])
        GMAIL_INITIALIZED = True
        now_ms = int(time.time() * 1000) + 60_000
        interview = _gmail_message(
            "qa-interview-1", now_ms,
            "Recruiter <recruiter@austin-cloud.example>",
            "Interview availability — Austin Cloud Corp Senior Software Engineer",
            "Thank you for your application. We would like to schedule a technical interview next week.",
        )
        other = _gmail_message(
            "qa-other-1", now_ms + 1000,
            "Family <family@example.com>", "Dinner plans",
            "Can we meet for dinner tomorrow?",
        )
        sent_copy = _gmail_message(
            "qa-sent-1", now_ms + 2000,
            "Me <monitor@example.com>", "Re: Interview availability",
            "Thank you.", labels=["SENT"],
        )
        FakeGmailClient.messages = {m["id"]: m for m in (interview, other, sent_copy)}
        FakeGmailClient.refs = [{"id": m["id"], "internalDate": m["internalDate"]} for m in (interview, other, sent_copy)]
        r = await self.req("POST", "/api/relocation/run-gmail", "G3 poll new Gmail messages")
        data = r.json()
        check("G4 only job-related inbound mail stored", data.get("stored") == 1,
              f"stored={data.get('stored')} listed={data.get('listed')}")
        check("G5 English Gmail draft created", data.get("drafts") == 1 and len(DRAFT_CALLS) == 1,
              f"drafts={data.get('drafts')} calls={len(DRAFT_CALLS)}")
        emails_response = await self.req("GET", "/api/relocation/emails", "G6 list email events")
        self.emails = emails_response.json().get("emails", [])
        event = next((e for e in self.emails if e.get("gmail_message_id") == "qa-interview-1"), None)
        check("G7 interview event stored", event is not None and event.get("category") == "interview",
              f"event={event}")
        check("G8 event linked to matching job",
              bool(event and event.get("related_job_id") == self.jobs["gh-single"]["id"]),
              f"job={event and event.get('related_job_id')}")
        check("G9 draft id recorded", bool(event and event.get("gmail_draft_id")))
        if event:
            r = await self.req("POST", f"/api/relocation/emails/{event['id']}/draft",
                               "G10 draft endpoint")
            check("G11 existing draft is idempotent", bool(r.json().get("already")))
        r = await self.req("POST", "/api/relocation/run-gmail", "G12 repeat Gmail poll")
        check("G13 Gmail cursor dedupes messages", r.json().get("stored") == 0,
              f"stored={r.json().get('stored')}")
        check("G14 Gmail client has no send API", not hasattr(GmailClient, "send"))

    async def ui(self) -> None:
        await self.ensure_scan()
        if not self.emails:
            await self.gmail()
        try:
            from playwright.async_api import async_playwright
        except Exception as exc:
            check("U1 Playwright installed", False, str(exc))
            return
        try:
            import uvicorn
        except Exception as exc:
            check("U2 uvicorn installed", False, str(exc))
            return
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = uvicorn.Server(uvicorn.Config(
            app=main_module.app,
            host="127.0.0.1",
            port=port,
            log_level="error",
        ))
        task = asyncio.create_task(server.serve())
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        check("U3 local app started", bool(server.started))
        page_errors = []
        try:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(channel="chrome", headless=True)
                context = await browser.new_context(viewport={"width": 390, "height": 900}, is_mobile=True)
                await context.add_init_script(f"localStorage.setItem('app_pin', {json.dumps(PIN)});")
                page = await context.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                await page.goto(f"http://127.0.0.1:{port}/relocation", wait_until="networkidle")
                await page.wait_for_selector("#counts .card", timeout=15000)
                header = await page.locator(".header h1").inner_text()
                check("U4 relocation page header", "Relocate USA" in header, header)
                check("U5 seeded job rendered", await page.locator("text=Senior Software Engineer").count() > 0)
                check("U6 email event rendered", await page.locator("text=Interview availability").count() > 0)
                width = await page.evaluate("document.documentElement.scrollWidth")
                check("U7 no mobile horizontal overflow", width <= 390, f"scrollWidth={width}")
                check("U8 no browser page errors", not page_errors, "; ".join(page_errors[:3]))
                await browser.close()
        except Exception as exc:
            check("U9 relocation UI walk", False, str(exc))
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)

    async def llm(self) -> None:
        if not ARGS.live:
            check("L1 live LLM disabled", True, "rerun with --live to execute")
            return
        if not REAL_OPENAI_KEY:
            check("L1 OPENAI_API_KEY configured", False, "live LLM section cannot run")
            return
        os.environ["OPENAI_API_KEY"] = REAL_OPENAI_KEY
        from agents.us_relocation.gmail_client import draft_email_reply
        subject, body = await draft_email_reply({
            "sender": "Recruiter <recruiter@example.com>",
            "subject": "Interview availability",
            "snippet": "We would like to schedule a technical interview.",
            "body": "We would like to schedule a technical interview next week.",
        }, {"title": "Senior Software Engineer", "company": "Austin Cloud Corp"})
        check("L2 live draft returns subject/body", bool(subject and body))
        check("L3 live draft is English-only", not any("\u0590" <= ch <= "\u05ff" for ch in body))

    async def run(self) -> int:
        if ARGS.section in {"api", "all"}:
            await self.api()
        if ARGS.section in {"scan", "all"}:
            await self.scan()
        if ARGS.section in {"approval", "all"}:
            await self.approval()
        if ARGS.section in {"gmail", "all"}:
            await self.gmail()
        if ARGS.section == "ui" or (ARGS.section == "all" and ARGS.ui):
            await self.ui()
        if ARGS.section == "llm":
            await self.llm()
        failed = [item for item in CHECKS if not item["ok"]]
        print(f"RELOCATION_QA total={len(CHECKS)} failed={len(failed)}")
        if failed:
            print("RELOCATION_QA_FAILURES " + json.dumps(failed, ensure_ascii=False))
        print(f"EXIT_CODE={1 if failed else 0}")
        return 1 if failed else 0


async def main() -> int:
    # ASGITransport does not run FastAPI lifespan, so create the scratch schema
    # explicitly just like the meal QA worker.
    from database import init_db, init_tutor_history_db
    from nutrition_db import init_nutrition_db
    await init_db()
    await init_tutor_history_db()
    await init_nutrition_db()
    transport = httpx.ASGITransport(app=main_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://qa.local", timeout=30.0) as client:
        return await RelocationQA(client).run()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    finally:
        if not ARGS.live:
            if REAL_OPENAI_KEY:
                os.environ["OPENAI_API_KEY"] = REAL_OPENAI_KEY
