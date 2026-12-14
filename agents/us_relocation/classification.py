"""Deterministic eligibility rules for Relocate USA job postings."""
import hashlib
import html
import json
import re
from typing import Optional

from .config import DEFAULT_BASE_SALARY, PREFERRED_STATES

VISA_YES_RE = re.compile(
    r"(visa\s+sponsorship|work\s+visa\s+sponsorship|sponsor(?:s|ship)?\s+(?:a\s+)?(?:work\s+)?visa|"
    r"immigration\s+sponsorship|sponsorship\s+(?:is\s+)?available|h[\s-]?1b\s+sponsor|"
    r"o[\s-]?1\s+sponsor|tn\s+visa\s+sponsor|visa\s+support|immigration\s+support)",
    re.I,
)
VISA_NO_RE = re.compile(
    r"(no\s+(?:visa\s+)?sponsorship|not\s+(?:able|available)\s+to\s+sponsor|"
    r"unable\s+to\s+sponsor|will\s+not\s+sponsor|cannot\s+sponsor|"
    r"without\s+(?:visa\s+)?sponsorship|sponsorship\s+is\s+not\s+available|"
    r"do(?:es)?\s+not\s+offer\s+sponsorship|not\s+eligible\s+for\s+sponsorship)",
    re.I,
)
VISA_AUTH_RE = re.compile(
    r"(authorized\s+to\s+work\s+in\s+the\s+(?:u\.?s\.?|united\s+states)|"
    r"must\s+(?:be|currently\s+be)\s+(?:authorized|eligible)\s+to\s+work|"
    r"proof\s+of\s+(?:u\.?s\.?|united\s+states)\s+work\s+authorization|"
    r"existing\s+(?:u\.?s\.?|united\s+states)\s+work\s+authorization)",
    re.I,
)
RELO_INTL_RE = re.compile(
    r"(international\s+relocation|global\s+relocation|relocation\s+(?:support|assistance|package)\s+"
    r"(?:for|from)\s+(?:international|israel|candidates\s+outside)|visa\s+and\s+relocation|"
    r"relocation\s+and\s+(?:visa|immigration)|immigration\s+and\s+relocation|"
    r"global\s+mobility\s+(?:support|package|assistance))",
    re.I,
)
RELO_GENERIC_RE = re.compile(
    r"(relocation\s+(?:assistance|package|support|bonus|benefit)|relocation\s+is\s+(?:provided|offered)|"
    r"paid\s+relocation|relocation\s+reimbursement|moving\s+expenses)",
    re.I,
)
RELO_NO_RE = re.compile(
    r"(no\s+relocation|relocation\s+(?:assistance|package|support)?\s*(?:is\s+)?not\s+(?:provided|offered|available)|"
    r"domestic\s+relocation\s+only|relocation\s+within\s+(?:the\s+)?(?:u\.?s\.?|united\s+states)\s+only|"
    r"must\s+(?:already\s+)?(?:live|reside|be\s+located)\s+(?:in|within)|local\s+candidates\s+only)",
    re.I,
)
US_RE = re.compile(
    r"\b(united\s+states|u\.?s\.?a?\.?|remote\s+us|usa|california|texas|arizona|new\s+york|washington|"
    r"florida|georgia|colorado|illinois|massachusetts|north\s+carolina|south\s+carolina|virginia|"
    r"new\s+jersey|pennsylvania|ohio|michigan|minnesota|oregon|nevada|utah|maryland|district\s+of\s+columbia|"
    r"austin|dallas|houston|phoenix|scottsdale|tucson|seattle|san\s+francisco|san\s+jose|boston|atlanta|"
    r"denver|chicago|raleigh|durham|new\s+york\s+city)\b|"
    r"\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b",
    re.I,
)
PREFERRED_RE = re.compile(r"\b(TX|Texas|AZ|Arizona|Austin|Dallas|Houston|Phoenix|Scottsdale|Tucson)\b", re.I)
ROLE_INCLUDE_RE = re.compile(
    r"(software|engineer|developer|backend|full[\s-]?stack|platform|infrastructure|cloud|"
    r"machine\s+learning|ai|data|distributed|systems|architecture|technical\s+lead)",
    re.I,
)
ROLE_EXCLUDE_RE = re.compile(
    r"(intern|internship|junior|entry[\s-]?level|new\s+grad|sales|account\s+executive|recruiter|"
    r"customer\s+success|marketing|legal|finance|product\s+manager|project\s+manager|program\s+manager|"
    r"data\s+annotator|technician|consultant|vehicle|chassis|mechanical|electrical|hardware|"
    r"aerospace|manufacturing|industrial|technical\s+training|training\s+manager)",
    re.I,
)
SENIORITY_FIT_RE = re.compile(r"\b(senior|sr\.?|staff|principal|lead|technical\s+lead|architect)\b", re.I)
SENIORITY_CLARIFY_RE = re.compile(r"\b(director|vp|vice\s+president|head\s+of|distinguished|fellow)\b", re.I)
SALARY_RANGE_RES = [
    re.compile(r"\$\s*([0-9][0-9,]{4,})\s*(?:-|–|to)\s*\$?\s*([0-9][0-9,]{4,})", re.I),
    re.compile(r"([0-9][0-9,]{4,})\s*(?:-|–|to)\s*([0-9][0-9,]{4,})\s*(?:USD|dollars|per\s+year|annually)", re.I),
]
SALARY_SINGLE_RE = re.compile(r"\$\s*([0-9][0-9,]{4,})", re.I)


def clean_text(value: str) -> str:
    text = html.unescape(value or "")
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def job_fingerprint(job: dict) -> str:
    raw = "|".join([
        (job.get("company") or "").strip().lower(),
        (job.get("title") or "").strip().lower(),
        (job.get("url") or job.get("external_id") or "").strip().lower(),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _evidence(pattern: re.Pattern, text: str, limit: int = 3) -> list[str]:
    out = []
    for match in pattern.finditer(text):
        start = max(0, match.start() - 90)
        end = min(len(text), match.end() + 110)
        out.append(text[start:end].strip())
        if len(out) >= limit:
            break
    return out


def _salary(text: str) -> tuple[Optional[float], Optional[float], int]:
    for pattern in SALARY_RANGE_RES:
        match = pattern.search(text)
        if match:
            low = float(match.group(1).replace(",", ""))
            high = float(match.group(2).replace(",", ""))
            if 20_000 <= low <= high <= 1_500_000:
                return low, high, int(round(low + (high - low) * 2 / 3))
    single = SALARY_SINGLE_RE.search(text)
    if single:
        value = float(single.group(1).replace(",", ""))
        if 20_000 <= value <= 1_500_000:
            return None, value, int(round(value * 2 / 3))
    return None, None, DEFAULT_BASE_SALARY


def classify_job(job: dict) -> dict:
    """Apply the locked eligibility rules without inventing evidence."""
    title = clean_text(job.get("title") or "")
    company = clean_text(job.get("company") or "")
    location = clean_text(job.get("location") or "")
    description = clean_text(job.get("description") or "")
    full_text = " ".join(part for part in (title, company, location, description) if part)
    title_role = f"{title} {company}"

    evidence = {
        "visa": _evidence(VISA_YES_RE, full_text) or _evidence(VISA_AUTH_RE, full_text),
        "relocation": _evidence(RELO_INTL_RE, full_text) or _evidence(RELO_GENERIC_RE, full_text),
        "location": _evidence(US_RE, f"{location} {full_text}", limit=2),
    }
    reject_reasons: list[str] = []
    clarify_reasons: list[str] = []

    if VISA_NO_RE.search(full_text):
        visa_status = "no"
        reject_reasons.append("visa sponsorship explicitly unavailable")
    elif VISA_YES_RE.search(full_text):
        visa_status = "yes"
    elif VISA_AUTH_RE.search(full_text):
        visa_status = "unclear"
        clarify_reasons.append("posting mentions existing US work authorization but does not clearly say it sponsors candidates abroad")
    else:
        visa_status = "unclear"
        reject_reasons.append("visa sponsorship not explicitly stated")

    if RELO_NO_RE.search(full_text):
        relocation_status = "no"
        reject_reasons.append("international relocation support explicitly unavailable or domestic-only")
    elif RELO_INTL_RE.search(full_text):
        relocation_status = "yes"
    elif RELO_GENERIC_RE.search(full_text):
        relocation_status = "unclear"
        clarify_reasons.append("relocation support is mentioned but not confirmed as international")
    else:
        relocation_status = "unclear"
        reject_reasons.append("relocation assistance not explicitly stated")

    if ROLE_EXCLUDE_RE.search(title_role):
        seniority_status = "reject"
        reject_reasons.append("role appears junior or outside software engineering")
    elif SENIORITY_CLARIFY_RE.search(title):
        seniority_status = "clarification"
        clarify_reasons.append("seniority may exceed the agreed target level")
    elif SENIORITY_FIT_RE.search(title) or ROLE_INCLUDE_RE.search(title_role):
        seniority_status = "fit"
    else:
        seniority_status = "unclear"
        clarify_reasons.append("role seniority/relevance needs review")

    if PREFERRED_RE.search(f"{location} {full_text}"):
        location_bucket = "tx_az"
    elif US_RE.search(f"{location} {full_text}"):
        location_bucket = "other_us"
    else:
        location_bucket = "unknown"
        clarify_reasons.append("US location not confirmed")

    salary_min, salary_max, salary_answer = _salary(full_text)
    if reject_reasons:
        status = "rejected"
    elif clarify_reasons:
        status = "clarification"
    else:
        status = "eligible"

    return {
        "status": status,
        "visa_status": visa_status,
        "relocation_status": relocation_status,
        "seniority_status": seniority_status,
        "location_bucket": location_bucket,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "salary_answer": salary_answer,
        "evidence_json": json.dumps(evidence, ensure_ascii=False),
        "rejection_reasons_json": json.dumps(reject_reasons, ensure_ascii=False),
        "clarification_reasons_json": json.dumps(clarify_reasons, ensure_ascii=False),
    }


def _allowed_llm_status(value: object) -> str:
    return value if value in {"yes", "no", "unclear"} else "unclear"


def _evidence_is_real(text: str, evidence: str, pattern: re.Pattern) -> bool:
    snippet = clean_text(evidence).lower()
    return bool(snippet and snippet in text.lower() and pattern.search(snippet))


async def refine_unclear_with_llm(job: dict, classification: dict) -> dict:
    """Ask the LLM to classify only unclear fields, then require textual evidence."""
    needs = (
        classification["visa_status"] == "unclear"
        or classification["relocation_status"] == "unclear"
        or classification["seniority_status"] == "unclear"
        or classification["location_bucket"] == "unknown"
    )
    if not needs:
        return classification
    try:
        from tutors import BaseAgent
    except Exception:
        return classification

    text = clean_text(" ".join([
        job.get("title") or "",
        job.get("company") or "",
        job.get("location") or "",
        job.get("description") or "",
    ]))[:14000]
    system_prompt = """Classify a US job posting for an Israel-based senior software engineer.
Return strict JSON only:
{"visa_status":"yes|no|unclear","visa_evidence":"verbatim snippet or empty","relocation_status":"yes|no|unclear","relocation_evidence":"verbatim snippet or empty","seniority_status":"fit|reject|clarification|unclear","us_location":"yes|no|unclear","reason":"one sentence"}
Rules: visa_status=yes only for explicit employer work-visa sponsorship that can cover a candidate abroad; relocation_status=yes only for explicit international/global relocation support; generic relocation assistance is unclear; do not infer or fabricate."""
    try:
        raw = await BaseAgent()._call_llm(
            system_prompt,
            [{"role": "user", "content": text}],
            max_tokens=600,
            json_response=True,
        )
        data = json.loads(raw)
    except Exception:
        return classification

    if classification["visa_status"] == "unclear":
        candidate = _allowed_llm_status(data.get("visa_status"))
        evidence = data.get("visa_evidence") or ""
        if candidate == "yes" and _evidence_is_real(text, evidence, VISA_YES_RE):
            classification["visa_status"] = "yes"
            ev = json.loads(classification["evidence_json"])
            ev["visa"] = [evidence]
            classification["evidence_json"] = json.dumps(ev, ensure_ascii=False)
        elif candidate == "no" and _evidence_is_real(text, evidence, VISA_NO_RE):
            classification["visa_status"] = "no"
    if classification["relocation_status"] == "unclear":
        candidate = _allowed_llm_status(data.get("relocation_status"))
        evidence = data.get("relocation_evidence") or ""
        if candidate == "yes" and _evidence_is_real(text, evidence, RELO_INTL_RE):
            classification["relocation_status"] = "yes"
            ev = json.loads(classification["evidence_json"])
            ev["relocation"] = [evidence]
            classification["evidence_json"] = json.dumps(ev, ensure_ascii=False)
        elif candidate == "no" and _evidence_is_real(text, evidence, RELO_NO_RE):
            classification["relocation_status"] = "no"
    if classification["seniority_status"] == "unclear":
        candidate = data.get("seniority_status")
        if candidate in {"fit", "reject", "clarification"}:
            classification["seniority_status"] = candidate
    if classification["location_bucket"] == "unknown" and data.get("us_location") == "yes":
        classification["location_bucket"] = "other_us"

    reasons = set(json.loads(classification["clarification_reasons_json"]))
    rejections = set(json.loads(classification["rejection_reasons_json"]))
    if classification["visa_status"] == "yes":
        rejections.discard("visa sponsorship not explicitly stated")
    elif classification["visa_status"] == "no":
        rejections.add("visa sponsorship explicitly unavailable")
    if classification["relocation_status"] == "yes":
        rejections.discard("relocation assistance not explicitly stated")
        reasons.discard("relocation support is mentioned but not confirmed as international")
    elif classification["relocation_status"] == "no":
        rejections.add("international relocation support explicitly unavailable")
    if classification["location_bucket"] != "unknown":
        reasons.discard("US location not confirmed")
    if classification["seniority_status"] != "unclear":
        reasons.discard("role seniority/relevance needs review")
    classification["rejection_reasons_json"] = json.dumps(sorted(rejections), ensure_ascii=False)
    classification["clarification_reasons_json"] = json.dumps(sorted(reasons), ensure_ascii=False)
    if rejections:
        classification["status"] = "rejected"
    elif reasons or classification["visa_status"] != "yes" or classification["relocation_status"] != "yes":
        classification["status"] = "clarification"
    else:
        classification["status"] = "eligible"
    return classification
