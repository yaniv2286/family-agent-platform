"""Fail-closed ATS submission support for Relocate USA."""
import asyncio
import os
import re
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .config import AUTOSUBMIT_ENABLED, PROFILE_ANSWERS, resume_path

SUPPORTED_HOSTS = ("boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co")
MANUAL_ONLY_HOSTS = (
    "linkedin.com", "indeed.com", "myworkdayjobs.com", "workdayjobs.com",
    "oraclecloud.com", "successfactors", "taleo", "icims", "jobvite",
    "smartrecruiters", "ashbyhq", "workable", "ziprecruiter",
)
CONFIRM_RE = re.compile(
    r"(application\s+(?:has\s+been\s+)?(?:submitted|received)|thank\s+you\s+for\s+(?:applying|your\s+application)|"
    r"we\s+(?:have\s+)?received\s+your\s+application|submission\s+(?:successful|confirmed)|"
    r"application\s+sent|applied\s+successfully)",
    re.I,
)
CAPTCHA_RE = re.compile(r"(captcha|recaptcha|hcaptcha|verify\s+you\s+are\s+human|security\s+check)", re.I)
LOGIN_RE = re.compile(r"(sign\s+in|log\s+in|create\s+account|password|continue\s+with\s+(?:google|linkedin))", re.I)


class SubmissionNeedsManual(Exception):
    def __init__(self, reason: str, missing_fields: Optional[list[str]] = None):
        super().__init__(reason)
        self.reason = reason
        self.missing_fields = missing_fields or []


def detect_submission_support(url: str, track: str = "external") -> tuple[bool, str]:
    if track == "kla_internal":
        return False, "KLA internal transfer is intentionally manual"
    host = urlparse(url or "").netloc.lower()
    if not host:
        return False, "missing application URL"
    if any(blocked in host for blocked in MANUAL_ONLY_HOSTS):
        return False, f"ATS host requires manual handling: {host}"
    if any(supported in host for supported in SUPPORTED_HOSTS):
        return True, "supported ATS form"
    return False, f"unsupported ATS host: {host}"


def _field_label(page, handle) -> str:
    try:
        return page.evaluate(
            """el => {
                const parts = [];
                if (el.id) {
                    const label = document.querySelector(`label[for="${el.id}"]`);
                    if (label) parts.push(label.innerText || '');
                }
                if (el.labels && el.labels.length) parts.push([...el.labels].map(l => l.innerText || '').join(' '));
                const described = el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('id') || '';
                parts.push(described);
                const parent = el.closest('label, .field, .form-field, .application-question, li, div');
                if (parent) parts.push((parent.innerText || '').split('\\n').slice(0, 3).join(' '));
                return parts.filter(Boolean).join(' | ').slice(0, 500);
            }""",
            handle,
        )
    except Exception:
        return ""


def _select_options(page, handle) -> list[str]:
    try:
        return page.evaluate(
            """el => [...el.options || []].map(o => ({value:o.value,label:(o.textContent||o.label||'').trim()}))""",
            handle,
        )
    except Exception:
        return []


def _answer_for(label: str, field_type: str, options: list[dict]) -> Optional[object]:
    text = (label or "").lower()
    p = PROFILE_ANSWERS
    if field_type == "file" or "resume" in text or "cv" in text:
        return ("file", str(resume_path()))
    if "first" in text and "name" in text:
        return p["first_name"]
    if "last" in text and "name" in text:
        return p["last_name"]
    if ("full" in text and "name" in text) or (text.strip() in {"name", "candidate name"}):
        return p["full_name"]
    if "email" in text:
        return p["email"]
    if "phone" in text or "mobile" in text:
        return p["phone"]
    if "linkedin" in text:
        return p["linkedin"]
    if "website" in text or "portfolio" in text:
        return p["website"]
    if "cover" in text or "additional information" in text or "why" in text:
        return p["cover_letter"]
    if "salary" in text or "compensation" in text or "pay expectations" in text:
        return p["base_salary"] if "total" not in text else p["total_compensation"]
    if "start" in text or "available" in text or "notice" in text:
        return p["start_date"]
    if "visa" in text or "sponsor" in text or "work authorization" in text or "authorized" in text:
        return _preferred_option(options, ("yes", "require", "sponsor")) or p["visa_sponsorship"]
    if "relocat" in text or "move" in text or "willing to relocate" in text:
        return _preferred_option(options, ("yes", "international", "relocation")) or p["relocation"]
    if "country" in text:
        return _preferred_option(options, ("israel",)) or "Israel"
    if "city" in text or "location" in text or "address" in text:
        return p["location"]
    if "years" in text and ("experience" in text or "python" in text or "c++" in text):
        return "15"
    return None


def _preferred_option(options: list[dict], needles: tuple[str, ...]) -> Optional[str]:
    labels = []
    for opt in options:
        label = (opt.get("label") or opt.get("value") or "").strip()
        value = (opt.get("value") or label).strip()
        labels.append((label, value))
    for needle in needles:
        for label, value in labels:
            if needle.lower() in label.lower() or needle.lower() in value.lower():
                return value
    return None


def _fill_field(page, handle, answer) -> bool:
    kind, value = answer if isinstance(answer, tuple) else ("text", answer)
    if value is None or value == "":
        return False
    tag = handle.evaluate("el => el.tagName.toLowerCase()")
    field_type = handle.get_attribute("type") or tag
    if kind == "file" or field_type == "file":
        path = Path(str(value))
        if not path.exists():
            raise SubmissionNeedsManual(f"resume file not found: {path}")
        handle.set_input_files(str(path))
        return True
    if tag == "select":
        options = _select_options(page, handle)
        wanted = str(value)
        choice = _preferred_option(options, (wanted,)) or wanted
        try:
            handle.select_option(value=choice)
        except Exception:
            try:
                handle.select_option(label=choice)
            except Exception:
                return False
        return True
    if field_type in ("checkbox", "radio"):
        if str(value).lower() in ("yes", "true", "1") or "yes" in str(value).lower():
            handle.check()
        return True
    handle.fill(str(value))
    return True


def _submit_with_playwright(job: dict) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SubmissionNeedsManual("Playwright is not installed on the server") from exc

    resume = resume_path()
    if not resume.exists():
        raise SubmissionNeedsManual(f"resume file not found: {resume}")

    url = job.get("url") or ""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 1400})
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1200)
            html = page.content()
            if CAPTCHA_RE.search(html):
                raise SubmissionNeedsManual("CAPTCHA or human verification is present")
            if LOGIN_RE.search(html[:6000]) and not page.locator("input[type=file]").count():
                raise SubmissionNeedsManual("ATS requires login/account creation")

            fields = page.locator("input, textarea, select")
            missing = []
            for i in range(fields.count()):
                field = fields.nth(i)
                label = ""
                required = False
                try:
                    if not field.is_visible() or field.is_disabled():
                        continue
                    field_type = (field.get_attribute("type") or "").lower()
                    tag = field.evaluate("el => el.tagName.toLowerCase()")
                    label = _field_label(page, field.element_handle())
                    options = _select_options(page, field.element_handle()) if tag == "select" else []
                    required = (
                        field.get_attribute("required") is not None
                        or field.get_attribute("aria-required") == "true"
                        or "*" in label
                    )
                    answer = _answer_for(label, field_type or tag, options)
                    if answer is not None:
                        filled = _fill_field(page, field, answer)
                        if not filled and required:
                            missing.append(label or field_type or tag)
                    elif required:
                        missing.append(label or field_type or tag)
                except SubmissionNeedsManual:
                    raise
                except Exception as exc:
                    if required:
                        missing.append(label or str(exc))
            if missing:
                raise SubmissionNeedsManual("required application fields need review", missing[:20])

            submit = page.locator(
                "button[type=submit], input[type=submit], button:has-text('Submit'), "
                "button:has-text('Apply'), button:has-text('Send application')"
            ).first
            if not submit.count():
                raise SubmissionNeedsManual("submit button not found")
            submit.click(timeout=15000)
            page.wait_for_timeout(4000)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            final_text = " ".join([page.url, page.locator("body").inner_text(timeout=5000)[:10000]])
            if not CONFIRM_RE.search(final_text):
                raise SubmissionNeedsManual("could not verify an ATS submission confirmation")
            return {
                "confirmation_text": final_text[:1200],
                "final_url": page.url,
                "mode": "playwright_ats_form",
            }
        finally:
            browser.close()


async def submit_application(job: dict) -> dict:
    """Submit an explicitly approved job or fail closed to manual handling."""
    if not AUTOSUBMIT_ENABLED:
        raise SubmissionNeedsManual("automatic ATS submission is disabled")
    supported, reason = detect_submission_support(job.get("url") or "", job.get("track") or "external")
    if not supported:
        raise SubmissionNeedsManual(reason)
    return await asyncio.to_thread(_submit_with_playwright, job)


def inspect_application_form(job: dict) -> dict:
    """Detect whether automatic submission is possible before approval."""
    supported, reason = detect_submission_support(job.get("url") or "", job.get("track") or "external")
    return {"supported": supported, "reason": reason}
