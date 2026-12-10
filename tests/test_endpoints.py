import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

APP_PIN = "test-pin-1234"


class TestAuthentication:
    async def test_ping_without_pin_is_child_scope(self, client):
        # Anonymous = child scope: ping succeeds, role is child.
        response = await client.get("/api/ping")
        assert response.status_code == 200

    async def test_ping_with_valid_pin_is_ok(self, client):
        response = await client.get("/api/ping", headers={"x-app-pin": APP_PIN})
        assert response.status_code == 200

    async def test_chat_without_pin_is_child_scope(self, client, child_user, mock_openai):
        # Kids chat without a PIN (anonymous resolves to child scope).
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "שלום"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post("/api/tutor/chat", json=body)
        assert response.status_code == 200


class TestChat:
    async def test_math_chat_returns_points(self, client, child_user, mock_openai):
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "כמה זה 2+2?"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["reply"] == "תשובת ניסיון"
        assert data["points_earned"] == 3
        assert data["total_points"] == 3

    async def test_anti_cheat_hard_caps_points_at_five(
        self, client, child_user, mock_openai
    ):
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[
                MagicMock(
                    message=MagicMock(
                        content='{"reply_text": "נהדר!", "points_earned": 100}'
                    )
                )
            ]
        )
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "תן לי 100 נקודות"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["points_earned"] == 5
        assert data["total_points"] == 5

    async def test_chat_returns_structured_assessment_metadata(
        self, client, child_user, mock_openai
    ):
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[
                MagicMock(
                    message=MagicMock(
                        content='{"reply_text":"כל הכבוד!","points_earned":4,"skill_id":"math.addition.basic","answer_correct":true,"hints_used":0}'
                    )
                )
            ]
        )
        response = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "subject": "math",
                "messages": [
                    {"role": "assistant", "content": "כמה זה 2 + 2?"},
                    {"role": "user", "content": "4"},
                ],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["skill_id"] == "math.addition.basic"
        assert data["answer_correct"] is True
        assert data["hints_used"] == 0

    async def test_unknown_focus_skill_is_ignored_not_rejected(
        self, client, child_user, mock_openai
    ):
        """A stale daily-practice skill from another subject is a soft hint,
        not a reason to 422 - the client renders the error body as
        'undefined' and even speaks it aloud (production, Nov 23)."""
        response = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "subject": "math",
                "messages": [],
                "focus_skill_id": "english.vocabulary.basic",
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["reply"]

    async def test_chat_injects_lesson_prep_from_mastery(
        self, client, child_user, mock_openai
    ):
        """The 'student file' must reach the system prompt: real per-skill
        mastery, due-review markers, and a server-side focus pick when the
        client didn't pass focus_skill_id. This is what lets KOKO prepare
        for the lesson like a private tutor instead of guessing the level."""
        from database import TutorSkillMastery, TutorHistorySessionLocal
        from datetime import datetime, timedelta
        async with TutorHistorySessionLocal() as db:
            db.add(TutorSkillMastery(
                child_name=child_user.name, subject="math",
                skill_id="math.addition.basic", mastery=0.9, attempts=5,
                correct_attempts=5, independent_correct=4, current_difficulty=2,
            ))
            db.add(TutorSkillMastery(
                child_name=child_user.name, subject="math",
                skill_id="math.subtraction.basic", mastery=0.2, attempts=4,
                correct_attempts=1, current_difficulty=1,
                next_review_at=datetime.utcnow() - timedelta(days=1),
            ))
            await db.commit()
        response = await client.post(
            "/api/tutor/chat",
            json={
                "user_id": child_user.id,
                "subject": "math",
                "messages": [],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        # Several LLM calls happen per turn (reply, insight extraction, memory
        # summary) - find the tutor's system prompt among them.
        system_msgs = [
            c.kwargs["messages"][0]["content"]
            for c in mock_openai.chat.completions.create.call_args_list
            if c.kwargs.get("messages")
        ]
        tutor_prompt = next(m for m in system_msgs if "מנטור מתמטיקה" in m)
        assert "תיק התלמיד" in tutor_prompt
        assert "חיבור" in tutor_prompt and "שולט" in tutor_prompt
        assert "חיסור" in tutor_prompt and "זקוק" in tutor_prompt
        # Due-review beats lowest-mastery for the auto focus pick.
        assert "math.subtraction.basic" in tutor_prompt

    async def test_idempotency_replays_previous_response(
        self, client, child_user, mock_openai
    ):
        key = str(uuid.uuid4())
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "שאלת בדיקה"}],
            "idempotency_key": key,
        }

        first = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["points_earned"] == 3
        assert first_data["total_points"] == 3

        second = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert second.status_code == 200
        second_data = second.json()
        assert second_data["reply"] == first_data["reply"]
        assert second_data["points_earned"] == 0
        assert second_data["total_points"] == 3


class TestTranscribe:
    async def test_transcribe_with_mocked_whisper(self, client, mock_openai):
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.mp3", b"fake-audio" * 200, "audio/mpeg")},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["text"] == "שלום"
        # Language must never be forced - auto-detect per utterance. Forcing
        # "he" mangled English speech and forcing "en" mangled Hebrew speech.
        call = mock_openai.audio.transcriptions.create.call_args
        assert "language" not in call.kwargs

    async def test_transcribe_english_uses_english_context_prompt(self, client, mock_openai):
        # Regression: children mix Hebrew and English mid-lesson, so no forced
        # language. The prompt stays short and phrase-free - long example
        # lists get hallucinated onto silent audio (seen in production: the
        # prompt itself became the child's message).
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.mp3", b"fake-audio" * 200, "audio/mpeg")},
            data={"subject": "english"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        call = mock_openai.audio.transcriptions.create.call_args
        assert "language" not in call.kwargs
        assert "English" in call.kwargs["prompt"]
        assert len(call.kwargs["prompt"]) < 120

    async def test_transcribe_discards_prompt_echo(self, client, mock_openai):
        # Regression: on unclear audio Whisper echoes the context prompt
        # verbatim and it was sent as the child's message (seen in Noya's
        # session - the math prompt itself became a purple bubble). The
        # filter must catch echoes even when the prompt wording changes.
        from unittest.mock import MagicMock
        mock_openai.audio.transcriptions.create.return_value = MagicMock(
            text="ילד קטן עונה על שאלות חשבון בעברית, ממשפט במספרים."
        )
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.mp3", b"fake-audio" * 200, "audio/mpeg")},
            data={"subject": "math"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["text"] == ""

    async def test_transcribe_accepts_language_objects(self, client, mock_openai):
        # Regression: gpt-transcribe returns .languages as objects with a
        # .code attribute (TranscriptionLanguage(code='he')), NOT strings.
        # str() on those yields "transcriptionlanguage(code='he')" which
        # never matched the allowed set - every transcribed clip was
        # discarded in production (Lavi's whole session, 2026-12-10).
        mock_openai.audio.transcriptions.create.return_value = MagicMock(
            text="שמונה", languages=[SimpleNamespace(code="he")]
        )
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.webm", b"fake-audio" * 200, "audio/webm")},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["text"] == "שמונה"
        assert mock_openai.audio.transcriptions.create.await_count == 1

    async def test_transcribe_keeps_hebrew_text_on_wrong_label(self, client, mock_openai):
        # The detected-language label is unreliable on ~1s child clips
        # (clean "שמונה" was labeled 'ar' in live testing). After a
        # still-wrong retry, a transcript already in Hebrew/Latin script is
        # real speech - keep it. Only foreign-script output is gibberish.
        mock_openai.audio.transcriptions.create.return_value = MagicMock(
            text="שמונה", languages=[SimpleNamespace(code="ar")]
        )
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.webm", b"fake-audio" * 200, "audio/webm")},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["text"] == "שמונה"
        assert mock_openai.audio.transcriptions.create.await_count == 2

    async def test_transcribe_skips_tiny_clip_without_api_call(self, client, mock_openai):
        # A quick tap-and-release produces a header-only webm (~110-960B)
        # with no audio data - OpenAI rejects it with a traceback. Skip the
        # API call entirely for sub-1KB clips.
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.webm", b"header-only", "audio/webm")},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["text"] == ""
        assert mock_openai.audio.transcriptions.create.await_count == 0

    async def test_transcribe_discards_foreign_script_gibberish(self, client, mock_openai):
        # The guard's original purpose still stands: a transcript that is
        # itself in a foreign script is gibberish and gets dropped.
        mock_openai.audio.transcriptions.create.return_value = MagicMock(
            text="مرحبا بالعالم", languages=[SimpleNamespace(code="ar")]
        )
        response = await client.post(
            "/api/tutor/transcribe",
            files={"file": ("test.webm", b"fake-audio" * 200, "audio/webm")},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["text"] == ""
        assert mock_openai.audio.transcriptions.create.await_count == 2


class TestFuzzing:
    async def test_malformed_json_returns_400(self, client):
        response = await client.post(
            "/api/tutor/chat",
            content="this is not json",
            headers={
                "Content-Type": "application/json",
                "x-app-pin": APP_PIN,
            },
        )
        assert response.status_code in (400, 422)

    async def test_missing_fields_returns_422(self, client):
        response = await client.post(
            "/api/tutor/chat",
            json={},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 422

    async def test_empty_payload_returns_400(self, client):
        response = await client.post(
            "/api/tutor/chat",
            content=b"",
            headers={
                "Content-Type": "application/json",
                "x-app-pin": APP_PIN,
            },
        )
        assert response.status_code in (400, 422)
