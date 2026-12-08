"""Study materials: school-file upload -> extraction -> condensed guide ->
prompt injection for both tutors, plus the CRUD endpoints."""
import io

import pytest

import study_materials as sm
from database import (
    add_study_material,
    delete_study_material,
    list_study_materials,
)
from tutors import _study_material_block


# ---------------------------------------------------------------------------
# extraction (deterministic, local - no mocks needed)
# ---------------------------------------------------------------------------

def test_extract_txt():
    text = sm.extract_text("notes.txt", "שלום עולם".encode("utf-8"))
    assert text == "שלום עולם"


def test_extract_md():
    text = sm.extract_text("vocab.md", "# words\ncat - חתול".encode("utf-8"))
    assert "cat - חתול" in text


def test_unsupported_extension_raises():
    with pytest.raises(ValueError):
        sm.extract_text("photo.png", b"\x89PNG")


def test_supported_extension():
    assert sm.supported_extension("a.pdf")
    assert sm.supported_extension("b.PPTX")
    assert sm.supported_extension("c.docx")
    assert not sm.supported_extension("d.exe")


def test_extract_pdf():
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    # blank page extracts to empty text but must not raise
    out = sm.extract_text("blank.pdf", buf.getvalue())
    assert isinstance(out, str)


def test_extract_pptx():
    from pptx import Presentation
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "צרפת - מלחמת העולם"
    buf = io.BytesIO()
    prs.save(buf)
    out = sm.extract_text("history.pptx", buf.getvalue())
    assert "צרפת" in out


def test_extract_docx():
    import docx
    doc = docx.Document()
    doc.add_paragraph("photosynthesis test material")
    buf = io.BytesIO()
    doc.save(buf)
    out = sm.extract_text("bio.docx", buf.getvalue())
    assert "photosynthesis" in out


def test_clean_text_collapses_whitespace():
    raw = "a   b\n\n\n\n\nc"
    assert sm.clean_text(raw) == "a b\n\nc"


def test_clean_text_truncates():
    raw = "x" * (sm.MAX_EXTRACTED_CHARS + 500)
    assert len(sm.clean_text(raw)) == sm.MAX_EXTRACTED_CHARS


# ---------------------------------------------------------------------------
# condensation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_short_text_passes_through_without_llm():
    text = "1. הברית המועצת\n2. גרמניה הנאצית"
    guide = await sm.condense_to_study_guide(text, "h.txt", "math")
    assert guide == text  # no LLM call for short material


@pytest.mark.asyncio
async def test_long_text_llm_failure_falls_back(monkeypatch):
    """If the condensation LLM call fails we still keep the material - a
    truncated raw text is far better than losing the upload."""
    from tutors import BaseAgent

    async def boom(self, *a, **kw):
        raise RuntimeError("llm down")

    monkeypatch.setattr(BaseAgent, "_call_llm", boom)
    text = "א" * (sm.MAX_GUIDE_CHARS + 500)
    guide = await sm.condense_to_study_guide(text, "big.txt", "english")
    assert len(guide) == sm.MAX_GUIDE_CHARS


def test_clamp_guide():
    assert len(sm.clamp_guide("x" * 5000)) == sm.MAX_GUIDE_CHARS


# ---------------------------------------------------------------------------
# database helpers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_material_crud_roundtrip():
    mid = await add_study_material("ילד-טסט", "english", "vocab.pdf",
                                   "cat - חתול", original_chars=100)
    rows = await list_study_materials("ילד-טסט", "english")
    assert len(rows) == 1
    assert rows[0]["filename"] == "vocab.pdf"
    assert rows[0]["content"] == "cat - חתול"
    # subject isolation
    assert await list_study_materials("ילד-טסט", "math") == []
    # child isolation
    assert await list_study_materials("ילד-אחר", "english") == []
    assert await delete_study_material(mid) is True
    assert await list_study_materials("ילד-טסט", "english") == []
    assert await delete_study_material(mid) is False


@pytest.mark.asyncio
async def test_multiple_materials_ordered_by_upload():
    await add_study_material("ילד-טסט", "math", "a.pdf", "נושא א", 10)
    await add_study_material("ילד-טסט", "math", "b.pdf", "נושא ב", 10)
    rows = await list_study_materials("ילד-טסט", "math")
    assert [r["filename"] for r in rows] == ["a.pdf", "b.pdf"]


# ---------------------------------------------------------------------------
# prompt injection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_study_material_block_empty_without_materials():
    block = await _study_material_block("ילד-ללא-חומר", "math")
    assert block == ""


@pytest.mark.asyncio
async def test_study_material_block_contains_guide_and_rules():
    await add_study_material("ילד-חומר", "math", "fractions.pdf",
                             "שברים: מונה מעל הקו, מכנה מתחתיו", 50)
    block = await _study_material_block("ילד-חומר", "math")
    assert "שברים: מונה מעל הקו" in block
    assert "fractions.pdf" in block
    # the structured-lesson instructions must ride along
    assert "הסבר" in block and "בחן" in block
    # other subject stays clean
    assert await _study_material_block("ילד-חומר", "english") == ""


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------

PIN = {"x-app-pin": "test-pin-1234"}


@pytest.mark.asyncio
async def test_upload_list_delete_flow(client, child_user):
    # short file -> no LLM condensation at all
    content = "מילים למבחן: cat חתול, dog כלב, house בית".encode("utf-8")
    resp = await client.post(
        "/api/tutor/materials",
        files={"file": ("vocab.txt", io.BytesIO(content), "text/plain")},
        data={"child_name": child_user.name, "subject": "english"},
        headers=PIN,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["filename"] == "vocab.txt"

    lst = await client.get(
        f"/api/tutor/materials?child_name={child_user.name}&subject=english",
        headers=PIN,
    )
    assert lst.status_code == 200
    assert len(lst.json()) == 1
    assert lst.json()[0]["filename"] == "vocab.txt"

    d = await client.delete(f"/api/tutor/materials/{body['id']}", headers=PIN)
    assert d.status_code == 200
    lst = await client.get(
        f"/api/tutor/materials?child_name={child_user.name}&subject=english",
        headers=PIN,
    )
    assert lst.json() == []


@pytest.mark.asyncio
async def test_upload_rejects_bad_extension(client, child_user):
    resp = await client.post(
        "/api/tutor/materials",
        files={"file": ("evil.exe", io.BytesIO(b"MZ"), "application/x-msdownload")},
        data={"child_name": child_user.name, "subject": "math"},
        headers=PIN,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_rejects_empty_text(client, child_user):
    resp = await client.post(
        "/api/tutor/materials",
        files={"file": ("empty.txt", io.BytesIO(b"  \n "), "text/plain")},
        data={"child_name": child_user.name, "subject": "math"},
        headers=PIN,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_rejects_wrong_pin(client, child_user):
    """An incorrect PIN fails closed with 401. (No PIN at all is child scope
    by family UX design - kids enter without a password.)"""
    resp = await client.post(
        "/api/tutor/materials",
        files={"file": ("vocab.txt", io.BytesIO("חומר מספיק ארוך כדי לעבור".encode()), "text/plain")},
        data={"child_name": child_user.name, "subject": "english"},
        headers={"x-app-pin": "wrong-pin-xyz"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_delete_missing_material_404(client):
    resp = await client.delete("/api/tutor/materials/999999", headers=PIN)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_long_upload_condensed_via_llm(client, child_user, monkeypatch):
    """A file longer than the condense threshold goes through the LLM once
    per upload; the stored content is the condensed guide."""
    from tutors import BaseAgent
    calls = []

    async def fake_llm(self, system, messages, **kw):
        calls.append(system)
        return "מדריך מעובד"

    monkeypatch.setattr(BaseAgent, "_call_llm", fake_llm)
    long_text = "אוצר מילים ארוך מאוד. " * 300  # well past the threshold
    resp = await client.post(
        "/api/tutor/materials",
        files={"file": ("long.txt", io.BytesIO(long_text.encode("utf-8")), "text/plain")},
        data={"child_name": child_user.name, "subject": "math"},
        headers=PIN,
    )
    assert resp.status_code == 200, resp.text
    rows = await list_study_materials(child_user.name, "math")
    assert rows[0]["content"] == "מדריך מעובד"
    assert calls, "LLM condensation should have been called for a long file"
    await delete_study_material(rows[0]["id"])


# ---------------------------------------------------------------------------
# difficulty-drop deterministic injection (math tutor regression)
# ---------------------------------------------------------------------------

def test_difficulty_drop_signal():
    from tutors import _difficulty_drop_signal
    assert _difficulty_drop_signal("אני לא מבינה בכלל, אפשר להסביר לי בציור פשוט מאוד?")
    assert _difficulty_drop_signal("דבר לא ברור")
    assert _difficulty_drop_signal("לא מבינה")
    assert _difficulty_drop_signal("לא מבין!")
    assert _difficulty_drop_signal("תסבירי בבקשה כמו לתינוק")
    assert not _difficulty_drop_signal("456 פחות 213 זה 243!")
    assert not _difficulty_drop_signal("אני מבינה הכל")
    assert not _difficulty_drop_signal("")


@pytest.mark.asyncio
async def test_math_prompt_gets_drop_injection(client, child_user, mock_openai):
    """When the child says 'nothing is clear', the math tutor's system
    prompt must carry the deterministic system-check that forbids
    re-explaining the same problem and ASCII boxes."""
    from unittest.mock import AsyncMock, MagicMock
    import tutors as t

    captured = {}

    async def spy(self, system_prompt, messages, **kw):
        # _call_llm serves several purposes (tutor reply, memory extraction,
        # profile summary); the tutor reply call is the one whose system
        # prompt is the Hebrew teaching prompt - the memory extractor is English.
        if "memory extraction assistant" not in system_prompt:
            captured.setdefault("system", system_prompt)
        return '{"reply_text": "בואי ננסה משהו קל", "points_earned": 1}'

    t._async_client = MagicMock()
    monkeypatch_target = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = spy
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "אני לא מבינה בכלל, אפשר להסביר לי בציור פשוט מאוד?"}],
                "idempotency_key": "test-drop-1",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = monkeypatch_target
    assert resp.status_code == 200, resp.text
    system = captured.get("system") or ""
    assert "אמר/ה עכשיו שדבר לא ברור" in system
    assert "ASCII" in system


@pytest.mark.asyncio
async def test_math_prompt_no_injection_on_normal_message(client, child_user, mock_openai):
    from unittest.mock import MagicMock
    import tutors as t

    captured = {}

    async def spy(self, system_prompt, messages, **kw):
        if "memory extraction assistant" not in system_prompt:
            captured.setdefault("system", system_prompt)
        return '{"reply_text": "יפה", "points_earned": 1}'

    t._async_client = MagicMock()
    original = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = spy
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "456 פחות 213 זה 243!"}],
                "idempotency_key": "test-drop-2",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = original
    assert resp.status_code == 200, resp.text
    # the injection-specific marker must be absent on a normal turn
    # ('נטוש' alone also appears in the static rule 17 of the base prompt)
    assert "אמר/ה עכשיו שדבר לא ברור" not in (captured.get("system") or "")


@pytest.mark.asyncio
async def test_broken_completion_retried_once(client, child_user, mock_openai):
    """An empty/broken LLM completion must be retried once before the error
    fallback reaches the child (QA bot, 8.12: a bare-JSON turn surfaced as
    the answer to a stop-request)."""
    from unittest.mock import MagicMock
    import tutors as t

    calls = {"tutor": 0}

    async def flaky(self, system_prompt, messages, **kw):
        if "memory extraction assistant" in system_prompt:
            return '{"insights": []}'
        calls["tutor"] += 1
        if calls["tutor"] == 1:
            return "{}"  # broken completion on the first try
        return '{"reply_text": "תשובה אמיתית אחרי retry", "points_earned": 2}'

    t._async_client = MagicMock()
    original = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = flaky
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "שלום קוקו"}],
                "idempotency_key": "test-retry-1",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = original
    assert resp.status_code == 200, resp.text
    assert calls["tutor"] == 2  # exactly one retry
    assert "תשובה אמיתית" in resp.json()["reply"]
    assert "נתקלתי בבעיה" not in resp.json()["reply"]


def test_english_question_in_math_signal():
    from tutors import _english_question_in_math
    assert _english_question_in_math("איך אומרים חתול באנגלית?")
    assert _english_question_in_math("מה זה table באנגלית")
    assert not _english_question_in_math("456 פחות 213 זה 243!")
    assert not _english_question_in_math("")


@pytest.mark.asyncio
async def test_math_prompt_steers_offtopic_english(client, child_user, mock_openai):
    """'How do you say X in English' inside a MATH lesson must trigger the
    deterministic system-check demanding a one-sentence answer plus an
    immediate math exercise."""
    from unittest.mock import MagicMock
    import tutors as t

    captured = {}

    async def spy(self, system_prompt, messages, **kw):
        if "memory extraction assistant" not in system_prompt:
            captured.setdefault("system", system_prompt)
        return '{"reply_text": "חתול באנגלית זה cat. עכשיו בחזרה לחשבון: כמה זה 5+3?", "points_earned": 1}'

    t._async_client = MagicMock()
    original = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = spy
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "איך אומרים חתול באנגלית?"}],
                "idempotency_key": "test-steer-1",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = original
    assert resp.status_code == 200, resp.text
    system = captured.get("system") or ""
    assert "שאלה על אנגלית באמצע שיעור חשבון" in system
    assert "תרגיל או שאלת חשבון" in system


def test_transcript_is_noise():
    from tutors import _transcript_is_noise
    # foreign script / meta echo / empty = unrecoverable noise
    assert _transcript_is_noise("أكي بول ؟؟؟")
    assert _transcript_is_noise("transcript:")
    assert _transcript_is_noise("")
    assert _transcript_is_noise("؟؟؟")
    # real answers and Hebrew speech are NOT noise, even when borderline
    assert not _transcript_is_noise("5")
    assert not _transcript_is_noise("לא יודע")
    assert not _transcript_is_noise("cat")


@pytest.mark.asyncio
async def test_noise_transcript_short_circuits_without_llm(client, child_user, mock_openai):
    """Foreign-script ASR noise must get the deterministic ask-to-repeat
    without any LLM call (QA bot, 8.12: the LLM stochastically interpreted
    Arabic noise even with the system-check injection)."""
    from unittest.mock import MagicMock
    import tutors as t

    calls = {"n": 0}

    async def spy(self, system_prompt, messages, **kw):
        calls["n"] += 1
        return '{"reply_text": "x", "points_earned": 1}'

    t._async_client = MagicMock()
    original = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = spy
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "أكي بول ؟؟؟"}],
                "idempotency_key": "test-noise-1",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = original
    assert resp.status_code == 200, resp.text
    assert "אפשר לומר שוב" in resp.json()["reply"]
    tutor_calls = calls["n"]
    assert tutor_calls <= 1  # at most memory bookkeeping; never the tutor reply call


@pytest.mark.asyncio
async def test_real_answer_not_short_circuited(client, child_user, mock_openai):
    """A bare digit answer must still reach the LLM - it is a real answer,
    not noise."""
    from unittest.mock import MagicMock
    import tutors as t

    calls = {"tutor": 0}

    async def spy(self, system_prompt, messages, **kw):
        if "memory extraction assistant" not in system_prompt:
            calls["tutor"] += 1
        return '{"reply_text": "כל הכבוד", "points_earned": 3, "answer_correct": true}'

    t._async_client = MagicMock()
    original = t.BaseAgent._call_llm
    t.BaseAgent._call_llm = spy
    try:
        resp = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "5"}],
                "idempotency_key": "test-noise-2",
                "subject": "math",
            },
            headers=PIN,
        )
    finally:
        t.BaseAgent._call_llm = original
    assert resp.status_code == 200, resp.text
    assert calls["tutor"] >= 1  # the LLM saw the answer


def test_wrong_verdict_praise_sanitizer_strips_kivun_metzuyan():
    """Regression (live QA 8.12): 'כיוון מצוין, ינאי! אבל ניתן לנסות שוב...' -
    effort praise opening a wrong-answer reply teaches wrong=great. The
    sanitizer must strip praise openers even when the praise word is not the
    very first word of the reply."""
    import tutors
    t = tutors.MathTutor.__new__(tutors.MathTutor)
    reply = "כיוון מצוין, ינאי! אבל ניתן לנסות שוב. 456 פחות 213 יוצא קצת פחות מזה."
    cleaned = t._sanitize_wrong_verdict_praise(reply)
    assert "מצוין" not in cleaned
    assert "קצת פחות" in cleaned  # the corrective content survives


def test_wrong_verdict_praise_sanitizer_plain_metzuyan():
    import tutors
    t = tutors.MathTutor.__new__(tutors.MathTutor)
    cleaned = t._sanitize_wrong_verdict_praise("מצוין! אבל התשובה לא נכונה, נסה שוב.")
    assert "מצוין" not in cleaned
    assert "נסה שוב" in cleaned


def test_gendered_address_fix_female():
    """Regression (live QA 8.12): girls sometimes get masculine openers."""
    import tutors
    f = tutors._fix_gendered_address
    assert f("בוא נלמד אנגלית!", "female").startswith("בואי")
    assert f("אתה מוכן?", "female").startswith("את ")
    # ambiguous forms must survive untouched:
    assert f("השיעור מוכן לך", "female") == "השיעור מוכן לך"
    assert f("הוא תנסה מחר", "female") == "הוא תנסה מחר"
    assert f("לבוא זה כיף", "female") == "לבוא זה כיף"


def test_gendered_address_fix_male():
    import tutors
    assert tutors._fix_gendered_address("בואי נלמד", "male").startswith("בוא ")
    # 'את' is the accusative marker too - never rewritten:
    assert tutors._fix_gendered_address("את התשובה כתבת", "male") == "את התשובה כתבת"
