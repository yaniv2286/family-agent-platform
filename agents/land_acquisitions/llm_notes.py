"""Optional LLM pass over listing notes: red flags + Hebrew DD summary.

The model NEVER computes prices or decides filters — that is all
deterministic. Called only for listings that already passed every
deterministic check.
"""
import json
import os

_client = None
UNAVAILABLE_HE = "בדיקת LLM לא זמינה — נדרש DD ידני"


def _get_client():
    global _client
    if _client is not None:
        return _client
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    from openai import OpenAI
    _client = OpenAI(api_key=key)
    return _client


def analyze_listing_notes(listing: dict) -> dict:
    out = {"available": False, "red_flags": [], "dd_summary_he": UNAVAILABLE_HE}
    try:
        client = _get_client()
        if client is None:
            return out
        prompt = (
            "You are reviewing a US vacant-land listing's free-text notes "
            "for due-diligence red flags. Do NOT compute prices, offers, "
            "or any numbers — all financials are computed elsewhere.\n"
            "Report only these red-flag categories when clearly supported "
            "by the text: mobile_home_restriction, failed_perc_test, "
            "code_violation_or_lien, tax_deed_without_quiet_title, "
            "access_or_easement_problem.\n"
            "Also write a 2-3 sentence Hebrew due-diligence summary for a "
            "parent reviewing the deal.\n"
            f"Listing: {json.dumps(listing, ensure_ascii=False)}\n"
            'Return JSON: {"red_flags": [...], "dd_summary_he": "..."}.')
        resp = client.chat.completions.create(
            model=os.getenv("LAND_LLM_MODEL", "gpt-6-luna"),
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        out["available"] = True
        flags = data.get("red_flags") or []
        out["red_flags"] = [str(f) for f in flags]
        summary = str(data.get("dd_summary_he") or "").strip()
        if summary:
            out["dd_summary_he"] = summary
        return out
    except Exception:  # noqa: BLE001 - LLM is best-effort only
        return out
