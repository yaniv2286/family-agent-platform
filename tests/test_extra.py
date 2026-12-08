import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

import json

from tutors import (
    MathTutor,
    _assess_english_speech,
    _column_facts_hebrew,
    _parse_gesture,
    _parse_json_reply,
    _parse_learned_interests,
    _pending_nudge,
    _transcript_needs_repeat,
)
from database import (
    ChatHistory,
    StudentProfile,
    TutorHistorySessionLocal,
    get_latest_parent_feedback,
    tutor_history_engine,
)

APP_PIN = "test-pin-1234"


class TestCreativePedagogy:
    def test_math_prompt_requires_testing_child_created_methods(self):
        prompt = MathTutor().generate_system_prompt(
            {"name": "נויה", "grade_level": "כיתה ה", "interests": None}
        )
        assert "אל תדחה/י אותה" in prompt
        assert "525 פחות 280" in prompt
        assert "יותר מדרך אחת" in prompt

    def test_truncated_json_never_reaches_child_as_raw_json(self):
        raw = '{"reply_text": "בואי ננסה דרך קלה יותר:\n1. נוסיף 2 לשני המספרים.\n2. נחשב 525 פחות 280'
        reply, points, skill_id, correct, hints = _parse_json_reply(raw)
        assert not reply.startswith('{')
        assert "דרך קלה יותר" in reply
        assert "525 פחות 280" in reply
        assert points == 1
        assert skill_id is None
        assert correct is None
        assert hints == 0


class TestAvatarGesture:
    """The tutor's JSON "gesture" field drives the on-screen avatar. Parsing
    must be whitelist-strict and never break the reply itself."""

    def test_valid_gesture_extracted(self):
        raw = '{"reply_text": "בוא נחלק את המילה!", "points_earned": 1, "gesture": "clap"}'
        assert _parse_gesture(raw) == "clap"

    def test_gesture_case_and_whitespace_normalized(self):
        raw = '{"reply_text": "שלום", "gesture": "  Wave "}'
        assert _parse_gesture(raw) == "wave"

    def test_unknown_gesture_rejected(self):
        raw = '{"reply_text": "שלום", "gesture": "backflip"}'
        assert _parse_gesture(raw) is None

    def test_missing_or_malformed_gesture(self):
        assert _parse_gesture('{"reply_text": "שלום"}') is None
        assert _parse_gesture("סתם טקסט בלי ג'ייסון") is None
        assert _parse_gesture("") is None
        assert _parse_gesture(None) is None

    def test_english_prompt_offers_gesture_field(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "נויה", "grade_level": "כיתה ג", "interests": None}
        )
        assert '"gesture"' in prompt
        assert "clap" in prompt and "celebrate" in prompt


class TestLearnedInterests:
    """KOK records new interests the child states mid-lesson, so the next
    lesson opens already knowing them."""

    def test_parse_extracts_items(self):
        raw = ('{"reply_text": "כל הכבוד!", "points_earned": 2, '
               '"learned_interests": ["ריקודים", "dinosaurs", " "]}')
        assert _parse_learned_interests(raw) == ["ריקודים", "dinosaurs"]

    def test_parse_tolerates_missing_or_malformed(self):
        assert _parse_learned_interests('{"reply_text": "היי"}') == []
        assert _parse_learned_interests("סתם טקסט") == []
        assert _parse_learned_interests("") == []
        assert _parse_learned_interests(
            '{"learned_interests": "ריקודים"}') == []

    async def test_english_turn_merges_interests_into_profile(
        self, client, child_user, mock_openai
    ):
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(
                content=(
                    '{"reply_text": "את אוהבת לרקוד? נלמד dance!", '
                    '"points_earned": 1, "skill_id": "english.vocabulary.basic", '
                    '"learned_interests": ["ריקודים", "חתולים", "football"]}'
                )
            ))],
            usage=MagicMock(model_dump=lambda: {}),
        )
        response = await client.post(
            "/api/tutor/english",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "אני אוהבת לרקוד וחתולים"}],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200

        users = (await client.get("/api/users", headers={"x-app-pin": APP_PIN})).json()
        stored = next(u for u in users if u["id"] == child_user.id)["interests"]
        # The fixture interest is kept; new ones are appended; "football" is
        # already known and must not be duplicated.
        assert stored.count("football") == 1
        assert "ריקודים" in stored and "חתולים" in stored

    def test_english_prompt_documents_learned_interests(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "נויה", "grade_level": "כיתה ה", "interests": "ריקודים"}
        )
        assert "learned_interests" in prompt


class TestLessonContent:
    """Every authored lesson file must load, grade, match its catalog entry,
    and never leak the answer key to the browser."""

    def test_all_authored_lessons_are_valid(self):
        from lesson_engine import available_lesson_ids, grade, load_lesson, public_slide
        from english_curriculum import COURSES

        authored = set(available_lesson_ids())
        catalog_ids = {
            lesson["lesson_id"]
            for course in COURSES for unit in course["units"]
            for lesson in unit["lessons"]
        }
        # Every authored file is in the catalog, and every catalog lesson is authored.
        assert authored == catalog_ids
        assert len(authored) >= 19

        for lesson_id in sorted(authored):
            lesson = load_lesson(lesson_id)
            assert lesson["stars_total"] == len(lesson["slides"]), lesson_id
            assert lesson.get("intro_he"), lesson_id
            for slide in lesson["slides"]:
                assert slide["type"] in {"speak", "letter", "choice", "listen", "true_false", "order"}
                for field in ("id", "prompt_en", "prompt_he", "say", "praise_he", "hint_he"):
                    assert slide.get(field), f"{lesson_id}/{slide['id']} missing {field}"
                kind = slide["type"]
                if kind in ("speak", "letter"):
                    assert slide["accept"], f"{lesson_id}/{slide['id']}"
                    assert grade(slide, slide["accept"][0])["correct"]
                    if kind == "letter":
                        assert slide.get("letter") and slide.get("hebrew_anchor"), \
                            f"{lesson_id}/{slide['id']} letter card needs letter+hebrew_anchor"
                elif kind in ("choice", "listen"):
                    option_ids = {o["id"] for o in slide["options"]}
                    assert slide["correct"] in option_ids, f"{lesson_id}/{slide['id']}"
                    assert grade(slide, slide["correct"])["correct"]
                elif kind == "true_false":
                    assert grade(slide, str(bool(slide["correct"])).lower())["correct"]
                elif kind == "order":
                    assert grade(slide, slide["expected_order"])["correct"]
                # The answer key must never reach the browser payload.
                pub = public_slide(slide)
                assert "correct" not in pub and "accept" not in pub
                assert "expected_order" not in pub


class TestEnglishCourses:
    """The parent assigns a course; age and grade never do. Any child may be
    placed in any course, including Pre-A."""

    async def test_catalog_lists_every_course(self, client):
        response = await client.get("/api/tutor/english/courses", headers={"x-app-pin": APP_PIN})
        assert response.status_code == 200
        courses = {c["course_id"]: c for c in response.json()["courses"]}
        assert set(courses) == {"pre_a", "a1", "a2"}
        # Pre-A teaches letters in phonics order, anchored to Hebrew.
        pre_a = courses["pre_a"]
        titles = [l["title_he"] for u in pre_a["units"] for l in u["lessons"]]
        assert titles[0] == "לפני שנתחיל"
        assert any("T" in l["title_he"] or "טומי" in l["title_he"] for l in
                   [lesson for u in pre_a["units"] for lesson in u["lessons"]])

    async def test_unassigned_until_a_parent_picks(self, client, child_user):
        response = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers={"x-app-pin": APP_PIN})
        assert response.status_code == 200
        assert response.json()["course"] is None

    async def test_parent_can_place_any_child_in_pre_a(self, client, child_user):
        response = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "pre_a"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["course_id"] == "pre_a"

        again = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers={"x-app-pin": APP_PIN})
        assert again.json()["course"]["cefr"] == "Pre-A"

    async def test_child_pin_cannot_change_placement(self, client, child_user, monkeypatch):
        monkeypatch.setenv("CHILD_PIN", "child-pin-9999")
        response = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "a2"},
            headers={"x-app-pin": "child-pin-9999"},
        )
        assert response.status_code == 403

    async def test_unknown_course_rejected(self, client, child_user):
        response = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "c2"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 422


class TestLessonEngine:
    """A scripted lesson grades itself. The browser must never receive the
    answer key, and there is no daily cap on completed lessons."""

    async def test_answer_key_never_reaches_the_browser(self, client, child_user):
        response = await client.get(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you?user_id={child_user.id}",
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["slides"]
        raw = json.dumps(body)
        assert '"correct"' not in raw
        assert '"accept"' not in raw

    async def test_spoken_answer_accepts_a_child_accent(self, client, child_user):
        response = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/answer?user_id={child_user.id}",
            json={"slide_id": "hello", "answer": "HELOO!!"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.json()["correct"] is True

    async def test_wrong_choice_is_not_marked_correct(self, client, child_user):
        response = await client.post(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you/answer?user_id={child_user.id}",
            json={"slide_id": "feelings", "answer": "angry"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.json()["correct"] is False
        assert response.json()["reveal"] == "happy"

    async def test_word_order(self, client, child_user):
        url = f"/api/tutor/english/lesson/a2.gtky.01_about_me/answer?user_id={child_user.id}"
        wrong = await client.post(url, json={"slide_id": "order", "answer": ["is", "Leo", "my", "brother"]},
                                  headers={"x-app-pin": APP_PIN})
        assert wrong.json()["correct"] is False
        right = await client.post(url, json={"slide_id": "order", "answer": ["Leo", "is", "my", "brother"]},
                                  headers={"x-app-pin": APP_PIN})
        assert right.json()["correct"] is True

    async def test_no_daily_lesson_limit(self, client, child_user):
        """Product decision: no daily cap - a child completes as many lessons
        as they want in one day."""
        headers = {"x-app-pin": APP_PIN}
        for lesson_id in ("pre_a.letters.00_hello", "a1.gtky.01_meet_you",
                          "a2.gtky.01_about_me"):
            done = await client.post(
                f"/api/tutor/english/lesson/{lesson_id}/complete?user_id={child_user.id}",
                headers=headers)
            assert done.status_code == 200, done.text

    async def test_lesson_payload_marks_replay_vs_new(self, client, child_user):
        """`already_completed` marks replays so the client can render 'שוב'
        and treat a re-opened lesson differently from a first run."""
        headers = {"x-app-pin": APP_PIN}
        done = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}",
            headers=headers)
        assert done.status_code == 200, done.text
        replay = await client.get(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello?user_id={child_user.id}",
            headers=headers)
        assert replay.status_code == 200
        assert replay.json()["already_completed"] is True
        fresh = await client.get(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you?user_id={child_user.id}",
            headers=headers)
        assert fresh.status_code == 200
        assert fresh.json()["already_completed"] is False

    async def test_complete_returns_closing_ritual_payload(self, client, child_user):
        """LEXI-style outro: /complete reports the words the lesson taught
        and the next lesson's title, so the client can recap and tease."""
        headers = {"x-app-pin": APP_PIN}
        done = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}",
            headers=headers)
        assert done.status_code == 200, done.text
        data = done.json()
        learned = data.get("learned_words")
        assert isinstance(learned, list) and learned
        assert all(isinstance(w, str) and w for w in learned)
        nxt = data.get("next_lesson")
        if nxt is not None:
            assert nxt["lesson_id"] and nxt["title_he"]

    async def test_lesson_duration_tracked_server_side(self, client, child_user):
        """Opening a lesson stamps `opened_at`; completing writes a
        server-measured `duration_seconds` visible to the parent via
        placement.lesson_stats. A 35-second 'finish' must be visible
        as such - the parent tells mastery from skip-tapping."""
        headers = {"x-app-pin": APP_PIN}
        lid = "pre_a.letters.00_hello"
        opened = await client.get(
            f"/api/tutor/english/lesson/{lid}?user_id={child_user.id}",
            headers=headers)
        assert opened.status_code == 200
        done = await client.post(
            f"/api/tutor/english/lesson/{lid}/complete?user_id={child_user.id}",
            headers=headers)
        assert done.status_code == 200, done.text
        placement = await client.get(
            f"/api/tutor/english/placement/{child_user.id}",
            headers=headers)
        assert placement.status_code == 200
        stats = placement.json().get("lesson_stats") or {}
        assert lid in stats, "lesson_stats must expose the completed lesson"
        secs = stats[lid].get("duration_seconds")
        assert isinstance(secs, int) and secs >= 0
        assert secs < 90, "open-then-complete in one test run is a rushed lesson"
        assert stats[lid].get("completed_at")

    async def test_lesson_replay_remeasures_duration(self, client, child_user):
        """A replay re-stamps `opened_at` and the second completion writes
        its own measured duration - the parent sees the latest attempt."""
        headers = {"x-app-pin": APP_PIN}
        lid = "a1.gtky.01_meet_you"
        for _ in range(2):
            assert (await client.get(
                f"/api/tutor/english/lesson/{lid}?user_id={child_user.id}",
                headers=headers)).status_code == 200
            assert (await client.post(
                f"/api/tutor/english/lesson/{lid}/complete?user_id={child_user.id}",
                headers=headers)).status_code == 200
        placement = await client.get(
            f"/api/tutor/english/placement/{child_user.id}",
            headers=headers)
        secs = (placement.json().get("lesson_stats") or {}).get(lid, {}).get("duration_seconds")
        assert isinstance(secs, int) and secs >= 0

    async def test_unbuilt_lesson_is_not_startable(self, client, child_user):
        response = await client.get(
            f"/api/tutor/english/lesson/pre_a.letters.99_future?user_id={child_user.id}",
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 404

    async def test_lesson_locked_outside_assigned_course(self, client, child_user):
        """Once the parent places a child, lessons in other courses are locked.
        Unplaced children can still preview any lesson."""
        headers = {"x-app-pin": APP_PIN}
        # Unplaced: any lesson is startable.
        open_lesson = await client.get(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you?user_id={child_user.id}",
            headers=headers)
        assert open_lesson.status_code == 200

        placed = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "pre_a"}, headers=headers)
        assert placed.status_code == 200

        locked = await client.get(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you?user_id={child_user.id}",
            headers=headers)
        assert locked.status_code == 403
        # Answers are locked too, not just the slide list.
        locked_answer = await client.post(
            f"/api/tutor/english/lesson/a1.gtky.01_meet_you/answer?user_id={child_user.id}",
            json={"slide_id": "name", "answer": "my name is test"},
            headers=headers)
        assert locked_answer.status_code == 403

        own = await client.get(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello?user_id={child_user.id}",
            headers=headers)
        assert own.status_code == 200

    async def test_placement_reports_lesson_progress(self, client, child_user):
        headers = {"x-app-pin": APP_PIN}
        done = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}",
            headers=headers)
        assert done.status_code == 200
        placement = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)
        assert placement.json()["lesson_progress"]["pre_a.letters.00_hello"] == 4


class TestEnglishWallet:
    """The star bank: per-slide stars count what the child actually earned,
    finishing a lesson adds a bonus star, a whole unit adds two more, and the
    parent's reward cycle produces claimable gifts."""

    async def test_earned_stars_and_lesson_bonus(self, client, child_user):
        headers = {"x-app-pin": APP_PIN}
        done = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}",
            json={"stars_earned": 2}, headers=headers)
        assert done.status_code == 200, done.text
        body = done.json()
        # 2 slide stars stored, 2 + 1 lesson bonus banked.
        assert body["stars"] == 2
        assert body["total_stars"] == 3
        assert body["reward_earned"] is False

        placement = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)
        assert placement.json()["wallet"]["total_stars"] == 3
        assert placement.json()["wallet"]["lessons_done"] == 1

    async def test_replay_does_not_double_count_stars(self, client, child_user):
        headers = {"x-app-pin": APP_PIN}
        url = f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}"
        first = await client.post(url, json={"stars_earned": 3}, headers=headers)
        again = await client.post(url, json={"stars_earned": 4}, headers=headers)
        assert again.json()["total_stars"] == first.json()["total_stars"]
        # A better replay still updates the best star count for the lesson.
        assert again.json()["stars"] == 4

    async def test_parent_reward_cycle_and_claim(self, client, child_user):
        headers = {"x-app-pin": APP_PIN}
        placed = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "pre_a",
                  "reward_every": 2, "reward_text": "גלידה"},
            headers=headers)
        assert placed.status_code == 200, placed.text

        first = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.00_hello/complete?user_id={child_user.id}",
            json={"stars_earned": 4}, headers=headers)
        assert first.json()["reward_earned"] is False

        second = await client.post(
            f"/api/tutor/english/lesson/pre_a.letters.01_backyard/complete?user_id={child_user.id}",
            json={"stars_earned": 5}, headers=headers)
        body = second.json()
        assert body["reward_earned"] is True
        assert body["reward_text"] == "גלידה"
        assert body["rewards_pending"] == 1

        placement = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)
        wallet = placement.json()["wallet"]
        assert wallet["reward_every"] == 2
        assert wallet["reward_text"] == "גלידה"
        assert wallet["rewards_pending"] == 1

        claim = await client.post(
            f"/api/tutor/english/rewards/claim/{child_user.id}", headers=headers)
        assert claim.json()["claimed"] == 1
        after = await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)
        assert after.json()["wallet"]["rewards_pending"] == 0

    async def test_child_pin_cannot_claim_rewards(self, client, child_user, monkeypatch):
        monkeypatch.setenv("CHILD_PIN", "child-pin-9999")
        response = await client.post(
            f"/api/tutor/english/rewards/claim/{child_user.id}",
            headers={"x-app-pin": "child-pin-9999"})
        assert response.status_code == 403

    async def test_chat_lesson_finish_marks_course_progress(
        self, client, child_user, mock_openai
    ):
        """A free-chat lesson that reaches its summary counts like a scripted
        one: the syllabus's next lesson is recorded with its stars."""
        headers = {"x-app-pin": APP_PIN}
        placed = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "pre_a"}, headers=headers)
        assert placed.status_code == 200
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(
                content=(
                    '{"reply_text": "כל הכבוד! סיימנו את השיעור!", '
                    '"points_earned": 5, "skill_id": "english.vocabulary.basic", '
                    '"lesson_finished": true}'
                )
            ))],
            usage=MagicMock(model_dump=lambda: {}),
        )
        response = await client.post(
            "/api/tutor/english",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "blue"}],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers=headers,
        )
        assert response.status_code == 200
        placement = (await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)).json()
        # The first uncompleted authored lesson in pre_a was marked.
        assert placement["lesson_progress"]["pre_a.letters.00_hello"] > 0
        assert placement["wallet"]["total_stars"] > 0
        assert placement["wallet"]["lessons_done"] == 1

    async def test_chat_lesson_finish_needs_placement(
        self, client, child_user, mock_openai
    ):
        """Without a parent placement there is no syllabus to mark against."""
        headers = {"x-app-pin": APP_PIN}
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(
                content=(
                    '{"reply_text": "סיימנו!", "points_earned": 1, '
                    '"skill_id": "english.vocabulary.basic", '
                    '"lesson_finished": true}'
                )
            ))],
            usage=MagicMock(model_dump=lambda: {}),
        )
        response = await client.post(
            "/api/tutor/english",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "blue"}],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers=headers,
        )
        assert response.status_code == 200
        placement = (await client.get(
            f"/api/tutor/english/placement/{child_user.id}", headers=headers)).json()
        assert placement["lesson_progress"] == {}

    def test_english_prompt_documents_lesson_finished(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "ליבי", "grade_level": "כיתה א"}
        )
        assert "lesson_finished" in prompt

    async def test_unit_bonus_on_last_lesson(self, client, child_user):
        """Finishing every authored lesson in a unit is worth +2 bonus stars."""
        headers = {"x-app-pin": APP_PIN}
        placed = await client.put(
            f"/api/tutor/english/placement/{child_user.id}",
            json={"course_id": "a1"},
            headers=headers)
        assert placed.status_code == 200
        unit_lessons = ["a1.gtky.00_hello", "a1.gtky.01_meet_you",
                        "a1.gtky.02_my_family", "a1.gtky.03_review"]
        totals = []
        for lesson_id in unit_lessons[:-1]:
            done = await client.post(
                f"/api/tutor/english/lesson/{lesson_id}/complete?user_id={child_user.id}",
                json={"stars_earned": 4}, headers=headers)
            assert done.status_code == 200, done.text
            assert done.json()["unit_completed"] is False
            totals.append(done.json()["total_stars"])
        last = await client.post(
            f"/api/tutor/english/lesson/{unit_lessons[-1]}/complete?user_id={child_user.id}",
            json={"stars_earned": 4}, headers=headers)
        body = last.json()
        assert body["unit_completed"] is True
        # Previous total + 4 earned + 1 lesson bonus + 2 unit bonus.
        assert body["total_stars"] == totals[-1] + 7


class TestUserExpressionEval:
    """Deterministic evaluation of expressions the child sends (e.g. homework).

    Regression for the production bug where Noya sent "(5+5:5)*5" and Koko
    computed (5+5)/5*5 = 10 — doing addition before division inside the
    parentheses. The correct value is (5+1)*5 = 30.
    """

    def setup_method(self):
        self.tutor = MathTutor.__new__(MathTutor)

    def _history(self, user_text):
        return [{"role": "user", "content": user_text}]

    def test_israeli_division_colon_inside_parens(self):
        # 5+5:5 => 5 + (5/5) = 6; 6*5 = 30. Koko answered 10 in production.
        result = self.tutor._extract_user_expression_eval(
            self._history("(5+5:5)*5")
        )
        assert result is not None
        expr, value, claim_correct = result
        assert value == "30"
        assert claim_correct is None

    def test_no_expression_returns_none(self):
        assert self.tutor._extract_user_expression_eval(
            self._history("אני לא יודעת")
        ) is None

    def test_single_number_is_not_an_expression(self):
        assert self.tutor._extract_user_expression_eval(
            self._history("21")
        ) is None

    def test_multiplication_sign_x(self):
        result = self.tutor._extract_user_expression_eval(
            self._history("כמה זה 3×4?")
        )
        assert result is not None
        assert result[1] == "12"

    def test_spoken_hebrew_expression_with_correct_claim(self):
        # Whisper transcript style: digits + operator words + "זה N".
        # Production bug: Koko said "קרוב" to 456-213=243 and re-checked twice.
        result = self.tutor._extract_user_expression_eval(
            self._history("456 פחות 213 זה 243!")
        )
        assert result is not None
        expr, value, claim_correct = result
        assert value == "243"
        assert claim_correct is True

    def test_spoken_hebrew_expression_with_wrong_claim(self):
        result = self.tutor._extract_user_expression_eval(
            self._history("456 פחות 213 זה 240")
        )
        assert result is not None
        assert result[1] == "243"
        assert result[2] is False

    def test_spoken_hebrew_expression_no_claim(self):
        result = self.tutor._extract_user_expression_eval(
            self._history("כמה זה 20 חלקי 5?")
        )
        assert result is not None
        assert result[1] == "4"
        assert result[2] is None

    def test_non_math_hebrew_text_returns_none(self):
        assert self.tutor._extract_user_expression_eval(
            self._history("איך אומרים חתול באנגלית?")
        ) is None

    def test_fully_spoken_expression_in_hebrew_words(self):
        # Whisper often produces the whole expression as words:
        # "מאה פחות חמישים זה חמישים".
        result = self.tutor._extract_user_expression_eval(
            self._history("מאה פחות חמישים זה חמישים")
        )
        assert result is not None
        assert result[1] == "50"
        assert result[2] is True

    def test_hebrew_words_claim_after_digits(self):
        result = self.tutor._extract_user_expression_eval(
            self._history("456 פחות 213 זה מאתיים ארבעים ושלוש")
        )
        assert result is not None
        assert result[1] == "243"
        assert result[2] is True


class TestCorrectArithmeticExtraction:
    """KOKO's question -> child's bare number answer must get deterministic
    ground truth so the LLM never doubts a correct answer.

    Regression for the live QA run where KOKO asked
    '15 מכוניות צעצוע ומישהו לוקח 7 מכוניות, כמה נשארו?', the child answered
    '8' (correct) - and KOKO replied 'בוא נבדוק שוב, נסה שוב'. The
    sentence-segment scan read offsets against assistant_text while the
    numbers came from a question substring, so no candidate was found and no
    fact was injected.
    """

    def setup_method(self):
        self.tutor = MathTutor.__new__(MathTutor)

    def _history(self, assistant_q, user_a):
        return [
            {"role": "assistant", "content": assistant_q},
            {"role": "user", "content": user_a},
        ]

    def test_worded_takeaway_question_inside_longer_reply(self):
        # 'מישהו לוקח N' = subtraction; 'כמה נשארו' in the same sentence.
        result = self.tutor._extract_correct_arithmetic_answer(
            self._history(
                "כל הכבוד! עכשיו, בוא ננסה חידה קטנה על מכוניות: "
                "אם יש לך 15 מכוניות צעצוע ומישהו לוקח 7 מכוניות, כמה מכוניות נשארו לך?",
                "8",
            )
        )
        assert result is not None
        assert result[1] == "8"

    def test_wrong_answer_does_not_confirm(self):
        result = self.tutor._extract_correct_arithmetic_answer(
            self._history(
                "אם יש לך 15 מכוניות צעצוע ומישהו לוקח 7 מכוניות, כמה מכוניות נשארו לך?",
                "9",
            )
        )
        assert result is None

    def test_spoken_hebrew_number_words_confirmed(self):
        # Production miss (Noya, 21.11): after struggling through 64-29 she
        # said "שלושים וחמש" - correct - and got generic encouragement, not
        # "נכון!". Whisper transcribes spoken numbers as words, so the
        # verifier must parse Hebrew number phrases too.
        result = self.tutor._extract_correct_arithmetic_answer(
            self._history(
                "מה ההפרש בין 64 ל-29?",
                "שלושים וחמש, אני כל כך התבלבלתי.",
            )
        )
        assert result is not None
        assert result[1] == "35"

    def test_spoken_wrong_hebrew_number_not_confirmed(self):
        result = self.tutor._extract_correct_arithmetic_answer(
            self._history(
                "מה ההפרש בין 64 ל-29?",
                "התשובה היא בעצם ארבעים וחמש.",
            )
        )
        assert result is None


class TestAnswerVerdict:
    """Wrong answers get deterministic ground truth too - the LLM must never
    praise '3' for 6-2 (production bug: KOKO confirmed a wrong answer).
    The verdict only fires for answer-shaped replies and unambiguous
    questions, so free chat is never falsely graded."""

    def setup_method(self):
        self.tutor = MathTutor.__new__(MathTutor)

    def _history(self, assistant_q, user_a):
        return [
            {"role": "assistant", "content": assistant_q},
            {"role": "user", "content": user_a},
        ]

    def test_wrong_bare_answer_gets_wrong_verdict(self):
        result = self.tutor._extract_answer_verdict(
            self._history("כמה זה 6 - 2?", "3")
        )
        assert result is not None
        q, correct, ua, ok = result
        assert correct == "4" and ua == "3" and ok is False

    def test_correct_answer_gets_correct_verdict(self):
        result = self.tutor._extract_answer_verdict(
            self._history("כמה זה 6 - 2?", "4")
        )
        assert result is not None and result[3] is True

    def test_free_chat_number_is_not_graded(self):
        assert self.tutor._extract_answer_verdict(
            self._history("כמה זה 6 - 2?", "יש לי 5 בובות היום")
        ) is None

    def test_ambiguous_question_gets_no_verdict(self):
        assert self.tutor._extract_answer_verdict(
            self._history("כמה זה 6 - 2? וגם כמה זה 9 - 4?", "3")
        ) is None

    def test_late_answer_after_side_talk_still_correct(self):
        # Production miss (Noya, 1.12): tutor asked 54÷9, she detoured to a
        # mic complaint, then answered 'שווה גם שש' - correct - but the
        # verdict paired her reply with the meta-answer and Koko called it
        # 'כיוון יפה אבל...' instead of נכון.
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "42 חלקי 7 אכן שווה ל-6. את ממש מעולה בזה! בואי נמשיך: מה דעתך לחלק 54 ל-9?"},
            {"role": "user", "content": "נכון שאתה אומר שכתוב מעבד, כאילו אחרי שאתה אומר משהו?"},
            {"role": "assistant", "content": "אני מבין שהתגובה לפעמים לוקחת זמן. אשתדל לשפר את המהירות."},
            {"role": "user", "content": "שווה גם שש. הכול שווה שש."},
        ])
        assert result is not None
        q, correct, ua, ok = result
        assert correct == "6" and ok is True

    def test_late_wrong_answer_still_gets_wrong_verdict(self):
        # Same detour, wrong value: the pending question must grade it.
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "מה דעתך לחלק 54 ל-9?"},
            {"role": "user", "content": "רגע, למה זה לוקח זמן?"},
            {"role": "assistant", "content": "אשתדל לענות מהר יותר."},
            {"role": "user", "content": "שווה חמש."},
        ])
        assert result is not None
        assert result[1] == "6" and result[3] is False

    def test_free_chat_during_detour_not_graded(self):
        # A non-answer reply inside the detour must not inherit the pending
        # question's verdict.
        assert self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "מה דעתך לחלק 54 ל-9?"},
            {"role": "user", "content": "רגע, שאלה אחרת"},
            {"role": "assistant", "content": "בטח, שאלי."},
            {"role": "user", "content": "יש לי 5 בובות בבית"},
        ]) is None

    def test_addition_via_arriving_more_is_confirmed(self):
        # QA catch (Lavi, כיתה א): "5 עכבישים ומגיעים עוד 3" hides the
        # addition behind 'עוד' separated from 'ומגיעים' - the parser saw no
        # operator, produced only trick-number candidates, and the verdict
        # was ambiguous so the LLM called a correct 8 'קרובה'.
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "מצוין, לביא! 10 פחות 2 באמת שווה ל-8! כל הכבוד! עכשיו: כמה עכבישים ישנם אם יש לך 5 עכבישים ומגיעים עוד 3? כמה עכבישים יש לך עכשיו?"},
            {"role": "user", "content": "8"},
        ])
        assert result is not None
        assert result[1] == "8" and result[3] is True

    def test_scaffold_statement_does_not_ambiguate(self):
        # Production (ינאי, 6.12): the tutor's reasoning contained an
        # embedded כמה inside a statement ('רוצים לדעת כמה פעמים 5 נכנס
        # ב-27') whose bogus candidate made the verdict ambiguous - so a
        # wrong 'עשרים' to 5×5 went unverdicted and Koko praised it. Only
        # real question sentences count.
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "ניסיון אמיץ! אנחנו רוצים לדעת כמה פעמים 5 יכול להיכנס ל-27 בלי לעבור את המספר. בוא נתחיל קטן: כמה זה 5 כפול 5?"},
            {"role": "user", "content": "עשרים."},
        ])
        assert result is not None
        assert result[1] == "25" and result[3] is False

    def test_praise_stripped_from_wrong_verdict(self):
        reply = self.tutor._sanitize_wrong_verdict_praise(
            "נכון מאוד, 5 כפול 5 הם 25! עכשיו, בוא נראה: כמה נשאר?")
        assert "נכון" not in reply and "בוא נראה" in reply

    def test_doubled_spoken_answer_gets_wrong_verdict(self):
        # Production (ינאי, 7.12): Whisper doubled his spoken answer to
        # "336 336" - not a bare-number fullmatch, so NO verdict fired and
        # Koko freely confirmed a wrong answer. A repeated identical number
        # is still one answer.
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "כמה זה 873 פחות 547?"},
            {"role": "user", "content": "336 336"},
        ])
        assert result is not None
        q, correct, ua, ok = result
        assert correct == "326" and ua == "336" and ok is False

    def test_doubled_correct_answer_confirmed(self):
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "כמה זה 873 פחות 547?"},
            {"role": "user", "content": "326 326"},
        ])
        assert result is not None and result[3] is True

    def test_two_different_numbers_stay_ambiguous(self):
        # "336 250" is not one answer repeated - no verdict at all.
        assert self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "כמה זה 6 - 2?"},
            {"role": "user", "content": "3 5"},
        ]) is None

    def test_production_replay_scaffolded_wrong_conclusion(self):
        # Exact 7.12 production chain: child wrong (337), the LLM's corrective
        # decomposition slipped on the borrow and concluded 336, child parroted
        # it doubled. The pending question must still grade it WRONG with 326.
        explanation = (
            "היינו ממש קרובים! בוא נעבור על זה יחד שוב. 873 פחות 547: "
            "1. בחיסור המאות: 800 פחות 500 שווה ל-300. 2. בעשרות: 70 פחות 40 שווה ל-30. "
            "3. ביחידות: 3 פחות 7. כאן נצטרך לשאול מעשרות ונחשב 13 פחות 7 = 6. "
            "כשנחבר את התוצאות, נקבל 300 + 30 + 6 = 336. בוא ננסה שוב: כמה זה 873 פחות 547?")
        result = self.tutor._extract_answer_verdict([
            {"role": "assistant", "content": "כמה זה 873 פחות 547?"},
            {"role": "user", "content": "337"},
            {"role": "assistant", "content": explanation},
            {"role": "user", "content": "336 336"},
        ])
        assert result is not None
        assert result[1] == "326" and result[3] is False


class TestReplyArithmeticSanitizer:
    """KOKO's own equations are verified before reaching the child."""

    def setup_method(self):
        self.tutor = MathTutor.__new__(MathTutor)

    def test_wrong_equation_is_fixed(self):
        out = self.tutor._sanitize_reply_arithmetic("כל הכבוד! 6 - 2 = 3. נכון!")
        assert "6 - 2 = 4" in out

    def test_worded_equation_is_fixed(self):
        out = self.tutor._sanitize_reply_arithmetic("20 חלקי 5 זה 3")
        assert "זה 4" in out

    def test_correct_equation_untouched(self):
        text = "456 פחות 213 זה 243"
        assert self.tutor._sanitize_reply_arithmetic(text) == text

    def test_chained_expression_untouched(self):
        text = "החישוב 2+3+4=9 נכון"
        assert self.tutor._sanitize_reply_arithmetic(text) == text

    def test_shave_le_prefix_wrong_equation_fixed(self):
        # Production (ינאי, 7.12): "873 פחות 547 אכן שווה ל-336" reached the
        # child unfixed - the regex demanded digits right after 'שווה' and
        # missed both the 'אכן' adverb and the 'ל-' prefix. 873-547=326.
        out = self.tutor._sanitize_reply_arithmetic(
            "מעולה, ינאי! 873 פחות 547 אכן שווה ל-336! כל הכבוד!")
        assert "ל-326" in out and "336" not in out

    def test_shave_le_correct_equation_untouched(self):
        text = "42 חלקי 7 אכן שווה ל-6"
        assert self.tutor._sanitize_reply_arithmetic(text) == text

    def test_shave_without_prefix_still_fixed(self):
        out = self.tutor._sanitize_reply_arithmetic("873 פחות 547 שווה 336")
        assert "שווה 326" in out


class TestColumnFacts:
    """The LLM cannot be trusted with borrow/carry arithmetic in corrective
    explanations (production, 7.12: it computed 140-80=60 for 645-389 without
    reducing the hundreds, teaching 366 instead of 256). The correct column
    decomposition is computed in Python and injected into the prompt."""

    def test_subtraction_with_borrow_facts(self):
        facts = _column_facts_hebrew("873 - 547")
        assert facts is not None
        assert "13 - 7 = 6" in facts      # units borrow
        assert "60 - 40 = 20" in facts    # tens AFTER lending (not 70-40!)
        assert "800 - 500 = 300" in facts
        assert "= 326" in facts           # correct total

    def test_subtraction_double_borrow(self):
        facts = _column_facts_hebrew("645 - 389")
        assert facts is not None
        assert "15 - 9 = 6" in facts
        assert "130 - 80 = 50" in facts   # tens borrow from hundreds
        assert "500 - 300 = 200" in facts
        assert "= 256" in facts

    def test_addition_with_carry(self):
        facts = _column_facts_hebrew("245 + 349")
        assert facts is not None
        assert "5 + 9 = 14" in facts
        assert "מעבירים 1" in facts
        assert "= 594" in facts or "התוצאה: 594" in facts

    def test_non_additive_question_returns_none(self):
        assert _column_facts_hebrew("5 * 5") is None
        assert _column_facts_hebrew("not a question") is None

    def test_wrong_verdict_prompt_contains_facts(self):
        tutor = MathTutor.__new__(MathTutor)
        prompt = tutor.generate_system_prompt(
            {"name": "ינאי", "grade_level": "3rd Grade"},
            answer_verdict=("873 - 547", "326", "336", False),
        )
        assert "326" in prompt
        assert "60 - 40 = 20" in prompt  # correct decomposition, not the LLM's
        assert "אסור לחשב את החישוב בעצמך" in prompt


class TestWrongVerdictPraise:
    """Regression: a wrong answer got praise wrapped around the correction
    ('הצלחת להבין… הרחקה נהדרת' for wrong 24/3). When the verdict is wrong,
    pure-praise sentences and praise openers must not reach the child."""

    def setup_method(self):
        self.tutor = MathTutor.__new__(MathTutor)

    def test_praise_sentence_dropped(self):
        out = self.tutor._sanitize_wrong_verdict_praise(
            "מעולה! התשובה הנכונה היא 8. בואי ננסה עוד.")
        assert "מעולה" not in out and "8" in out

    def test_praise_opener_stripped(self):
        out = self.tutor._sanitize_wrong_verdict_praise(
            "נהדר, אבל בעצם התשובה היא 8")
        assert not out.startswith("נהדר") and "8" in out

    def test_embedded_praise_word_kept(self):
        text = "יופי של ניסיון, אבל התשובה היא 8"
        assert self.tutor._sanitize_wrong_verdict_praise(text) == text

    def test_neutral_reply_untouched(self):
        text = "כמעט! התשובה הנכונה היא 4, בוא נספור ביחד."
        assert self.tutor._sanitize_wrong_verdict_praise(text) == text


class TestTranscriptNeedsRepeat:
    """Whisper can return empty, foreign-script or noise transcripts - those
    are ASR failures, not answers. KOKO must ask to repeat instead of
    grading gibberish (and a bare number is a real answer)."""

    def test_empty_and_noise(self):
        assert _transcript_needs_repeat("") is True
        assert _transcript_needs_repeat("...") is True
        assert _transcript_needs_repeat("؟؟؟") is True

    def test_foreign_script(self):
        assert _transcript_needs_repeat("أكي بول") is True

    def test_meta_echo_shape(self):
        # A lone 'word:' token is a Whisper meta/prompt echo - 'context:'
        # reached the tutor in production and got answered with a raw
        # profile analysis the child could see.
        assert _transcript_needs_repeat("context:") is True
        assert _transcript_needs_repeat("transcript:") is True
        assert _transcript_needs_repeat("context: שלום") is False  # real text after it

    def test_real_attempts_not_flagged(self):
        assert _transcript_needs_repeat("אקי בול") is False
        assert _transcript_needs_repeat("שלום") is False
        assert _transcript_needs_repeat("42") is False


class TestPendingNudge:
    """A reopened session arrives with an empty message list and used to
    trigger a fresh identical greeting over an unanswered question
    (production: same greeting twice minutes apart). A recent pending
    question must produce a short nudge instead."""

    def _hist(self, content, minutes=10):
        return [{"role": "assistant", "content": content,
                 "timestamp": datetime.utcnow() - timedelta(minutes=minutes)}]

    def test_pending_question_gets_nudge(self):
        out = _pending_nudge(
            self._hist("שלום! כמה זה 18-6?"), [], "לביא")
        assert out is not None and "18-6?" in out and "לביא" in out

    def test_no_question_no_nudge(self):
        assert _pending_nudge(self._hist("נתראה מחר!"), [], "x") is None

    def test_stale_question_no_nudge(self):
        assert _pending_nudge(self._hist("כמה זה 5+5?", minutes=300), [], "x") is None

    def test_active_session_no_nudge(self):
        assert _pending_nudge(
            self._hist("כמה זה 5+5?"),
            [{"role": "user", "content": "x"}], "x") is None

    def test_user_turn_last_no_nudge(self):
        hist = [{"role": "user", "content": "שלום",
                 "timestamp": datetime.utcnow()}]
        assert _pending_nudge(hist, [], "x") is None

    def test_fresh_nudge_not_reduplicated(self):
        # Production: mobile reconnects fired 'עוד מחכה לך' twice 10s apart.
        # A nudge sent minutes ago must not trigger an identical one.
        assert _pending_nudge(
            self._hist("עוד מחכה לך, ינאי! איך נוכל לחלק את 12 ל-4?", minutes=2),
            [], "ינאי") is None

    def test_stale_nudge_can_repeat(self):
        out = _pending_nudge(
            self._hist("עוד מחכה לך, ינאי! איך נוכל לחלק את 12 ל-4?", minutes=30),
            [], "ינאי")
        assert out is not None and "עוד מחכה לך" in out


class TestDrillLoopEscalation:
    """Regression: a child was drilled on 'I kick ball' five turns in a row
    while Whisper kept corrupting it. After 3 failed attempts on the same
    target the prompt must force a strategy change."""

    def _conv(self, n_extra_asks):
        conv = [{"role": "assistant", "content": 'בואי נאמר "I kick ball"'},
                {"role": "user", "content": "אקי בול"}]
        for i in range(n_extra_asks):
            conv += [{"role": "assistant", "content": 'כמעט! שוב "I kick ball"'},
                     {"role": "user", "content": "cake ball"}]
        return conv

    def test_counts_same_target_asks(self):
        """Prior asks of the same phrase are counted; the current attempt is
        count+1 - so 2 prior asks means attempt #3 triggers escalation."""
        from tutors import _same_target_attempts, _quoted_english_phrase
        conv = self._conv(2)
        exp = _quoted_english_phrase(conv[-2]["content"])
        assert exp == "I kick ball"
        assert _same_target_attempts(conv, exp) == 2

    def test_stops_on_different_target(self):
        from tutors import _same_target_attempts
        conv = [
            {"role": "assistant", "content": 'אמור "I kick ball"'},
            {"role": "user", "content": "אקי בול"},
            {"role": "assistant", "content": 'אמור "my cat"'},
            {"role": "user", "content": "my cat"},
            {"role": "assistant", "content": 'שוב "I kick ball"'},
            {"role": "user", "content": "cake ball"},
        ]
        assert _same_target_attempts(conv, "I kick ball") == 0

    def test_escalation_in_prompt(self):
        from tutors import EnglishTutor
        assessment = ("I kick ball", "partial", ["kick"], ["I", "ball"])
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "לביא", "grade_level": "כיתה א", "interests": None},
            speech_assessment=assessment, drill_attempts=2)
        assert "ניסיון מספר 3" in prompt
        assert "אסור לחזור על אותו תרגיל" in prompt

    def test_no_escalation_on_first_fail(self):
        from tutors import EnglishTutor
        assessment = ("I kick ball", "partial", ["kick"], ["I", "ball"])
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "לביא", "grade_level": "כיתה א", "interests": None},
            speech_assessment=assessment, drill_attempts=0)
        assert "ניסיון מספר" not in prompt


class TestColorDrillStreak:
    """QA catch: KOKO drilled pink->orange->purple for 6 consecutive turns
    though the written prompt bans self-chosen color sequences. The streak
    counter feeds a mandatory system fact that ends the run after 2 turns."""

    def test_color_sentence_targets_count(self):
        from tutors import _color_drill_streak
        conv = [
            {"role": "assistant", "content": "בואי נלמד 'pink'"},
            {"role": "user", "content": "pink"},
            {"role": "assistant", "content": "תגידי 'I have a pink toy.'"},
            {"role": "user", "content": "I have a pink toy"},
            {"role": "assistant", "content": "מילה חדשה: 'orange'"},
            {"role": "user", "content": "x"},
        ]
        assert _color_drill_streak(conv) == 3

    def test_non_color_target_resets(self):
        from tutors import _color_drill_streak
        conv = [
            {"role": "assistant", "content": "בואי נלמד 'pink'"},
            {"role": "user", "content": "pink"},
            {"role": "assistant", "content": "בואי נלמד 'dog'"},
            {"role": "user", "content": "x"},
        ]
        assert _color_drill_streak(conv) == 0


class TestBeginnerTierWordLevel:
    """QA catch: ליבי (גן) was asked to repeat a full sentence ('I have a
    tiger') though Pre-A/kindergarten means single words only. The tier-0
    rules must forbid sentence targets, and a child who stops producing
    English mid-lesson forces an immediate drop to single words."""

    def test_kindergarten_prompt_forbids_sentence_targets(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "ליבי", "grade_level": "גן", "interests": None}
        )
        assert "אסור לבקש מהילד/ה לקרוא או לחזור על משפט" in prompt
        assert "אותיות, חיות, חפצים" in prompt
        # Colors must not be listed as core tier content - the same prompt
        # bans them as a lesson topic with no exceptions (QA catch: the
        # contradiction made the LLM open colors-dominated lessons).
        assert "אותיות, צבעים" not in prompt

    def test_pre_a_course_also_gets_word_only_rules(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "ליבי", "grade_level": "כיתה א", "interests": None},
            course_cefr="Pre-A")
        assert "אסור לבקש מהילד/ה לקרוא או לחזור על משפט" in prompt

    def test_immersion_tier_mapping(self):
        from tutors import _immersion_tier
        assert _immersion_tier("Pre-A", "כיתה ה") == 0
        assert _immersion_tier(None, "גן") == 0
        assert _immersion_tier(None, "כיתה א") == 1
        assert _immersion_tier("A1", "גן") == 2
        assert _immersion_tier("A2", "גן") == 4
        assert _immersion_tier(None, "כיתה ה") == 5

    def test_turns_without_english(self):
        from tutors import _turns_without_english
        conv = [
            {"role": "assistant", "content": "תגידי 'dog'"},
            {"role": "user", "content": "כלב"},
            {"role": "assistant", "content": "נסי 'cat'"},
            {"role": "user", "content": "חתול"},
        ]
        assert _turns_without_english(conv) == 2
        conv.append({"role": "assistant", "content": "נסי 'bird'"})
        conv.append({"role": "user", "content": "bird"})
        assert _turns_without_english(conv) == 0

    async def test_word_level_drop_injected(self, monkeypatch):
        """Two consecutive child turns without English at beginner tier
        injects the mandatory single-word fact into the system prompt."""
        import tutors
        captured = {}

        async def fake_llm(self, system_prompt, conversation, **kw):
            captured["prompt"] = system_prompt
            return '{"reply_text": "נסי dog!", "points_earned": 0}'

        async def _none(*a, **k):
            return None

        async def _empty_list(*a, **k):
            return []

        async def _empty_dict(*a, **k):
            return {}

        async def _no_course(*a, **k):
            return ("", None)

        monkeypatch.setattr(tutors.EnglishTutor, "_call_llm", fake_llm)
        monkeypatch.setattr(tutors, "get_student_profile_summary", _none)
        monkeypatch.setattr(tutors, "get_chat_history", _empty_list)
        monkeypatch.setattr(tutors, "get_skill_mastery", _empty_dict)
        monkeypatch.setattr(tutors, "_english_course_context", _no_course)
        monkeypatch.setattr(tutors.memory_manager, "get_active_directives", _empty_list)

        conv = [
            {"role": "user", "content": "היי"},
            {"role": "assistant", "content": "בואי נלמד מילה: 'tiger' - נמר! תגידי tiger?"},
            {"role": "user", "content": "לא יודעת"},
            {"role": "assistant", "content": "בסדר, נסי 'cat'"},
            {"role": "user", "content": "לא מבינה"},
        ]
        reply, *_ = await tutors.EnglishTutor().get_llm_response(
            conv, {"name": "ליבי", "grade_level": "גן", "interests": None})
        assert "לא הפיק/ה אנגלית בשני התורים האחרונים" in captured["prompt"]
        assert "אסור לבקש משפטים בתורות הקרובים" in captured["prompt"]


class TestProfileSummaryGuard:
    """QA catch: ליבי's English profile was overwritten by the mic-hint UI
    string ('המיקרופון מוכן 🎤...') leaving the tutor with no level signal.
    A summary with no pedagogical content must be discarded."""

    async def _run_memory(self, monkeypatch, llm_result):
        import tutors
        saved = []

        async def fake_append(*a, **k):
            return None

        async def fake_get(*a, **k):
            return None

        async def fake_llm(*a, **k):
            return llm_result

        async def fake_update(child, subject, summary):
            saved.append(summary)

        monkeypatch.setattr(tutors, "append_chat_messages", fake_append)
        monkeypatch.setattr(tutors, "get_student_profile_summary", fake_get)
        monkeypatch.setattr(tutors, "call_llm", fake_llm)
        monkeypatch.setattr(tutors, "update_student_profile_summary", fake_update)
        await tutors.update_tutor_memory(
            "ליבי", {"grade_level": "גן"},
            [{"role": "user", "content": "dog"}], "כל הכבוד!",
            subject="english")
        return saved

    async def test_ui_text_summary_rejected(self, monkeypatch):
        saved = await self._run_memory(
            monkeypatch, "המיקרופון מוכן 🎤 עכשיו החזיקו את הרווח, דברו, ושחררו בסוף.")
        assert saved == []

    async def test_pedagogical_summary_saved(self, monkeypatch):
        saved = await self._run_memory(
            monkeypatch,
            "רמה מוכחת: מילים בודדות. התלמידה שלטה ב-dog ו-cat. המלצה: חיות.")
        assert len(saved) == 1
        assert "רמה מוכחת" in saved[0]


class TestLetterSlideAndClosingRitual:
    """LEXI-level features: a dedicated letter-card slide (B=ב phonics
    anchor) and a closing ritual that tells the child what they learned
    and which lesson comes next."""

    def test_letter_slide_grades_like_speak(self):
        from lesson_engine import grade
        slide = {"id": "b", "type": "letter", "letter": "B",
                 "accept": ["b"], "hint_he": "x"}
        assert grade(slide, "B")["correct"] is True
        assert grade(slide, "cat")["correct"] is False

    def test_public_slide_keeps_letter_and_image(self):
        from lesson_engine import public_slide
        s = public_slide({"type": "letter", "letter": "B", "letter_small": "b",
                          "hebrew_anchor": "B זה ב'", "accept": ["b"], "image": "🎈"})
        assert s["letter"] == "B" and s["hebrew_anchor"] == "B זה ב'"
        assert s["image"] == "🎈" and "accept" not in s

    def test_learned_words_derives_targets(self):
        from lesson_engine import learned_words
        lesson = {"slides": [
            {"type": "speak", "accept": ["tiger"]},
            {"type": "choice", "correct": "black",
             "options": [{"id": "black", "label": "black"},
                         {"id": "red", "label": "red"}]},
            {"type": "letter", "letter": "B"},
        ]}
        assert learned_words(lesson) == ["tiger", "black", "B"]

    def test_next_lesson_meta_skips_done(self):
        from lesson_engine import next_lesson_meta
        nxt = next_lesson_meta("pre_a.letters.00_hello", {"pre_a.letters.00_hello"})
        assert nxt and nxt["lesson_id"] == "pre_a.letters.01_backyard"
        nxt = next_lesson_meta(
            "pre_a.letters.00_hello",
            {"pre_a.letters.00_hello", "pre_a.letters.01_backyard"})
        assert nxt and nxt["lesson_id"] == "pre_a.letters.02_backyard_2"

    def test_kindergarten_prompt_teaches_hebrew_letter_anchor(self):
        from tutors import EnglishTutor
        prompt = EnglishTutor().generate_system_prompt(
            {"name": "ליבי", "grade_level": "גן", "interests": None})
        assert "אות עברית מקבילה" in prompt
        assert "בלון" in prompt


class TestTtsSanitize:
    """Markdown formatting must never reach the TTS engine.

    Regression for the production bug where a numbered/bulleted explanation
    like "- 20 חלקי 4 זה 5" was read aloud as "פחות עשרים חלקי 4 זה 5"
    because the leading '-' was translated as the word "פחות".
    """

    def test_leading_dash_is_not_minus(self):
        from tutors import _sanitize_numbers_for_tts
        out = _sanitize_numbers_for_tts("- עשרים חלקי ארבע זה חמש")
        assert "פחות" not in out

    def test_markdown_bullet_before_number(self):
        from tutors import _sanitize_numbers_for_tts
        out = _sanitize_numbers_for_tts("1. נחלק את 32\n   - 20 חלקי 4 זה 5\n   - 12 חלקי 4 זה 3")
        assert "פחות" not in out
        assert "עשרים" in out

    def test_real_minus_between_numbers_still_works(self):
        from tutors import _sanitize_numbers_for_tts
        out = _sanitize_numbers_for_tts("כמה זה 10 - 4?")
        assert "פחות" in out

    def test_colon_division_read_as_chalki(self):
        from tutors import _sanitize_numbers_for_tts
        out = _sanitize_numbers_for_tts("32:4 = 8")
        assert "חלקי" in out

    def test_bold_markers_not_read_aloud(self):
        from tutors import _sanitize_numbers_for_tts
        out = _sanitize_numbers_for_tts("**כל הכבוד!**")
        assert "*" not in out


class TestEnglishSpeechAssessment:
    """Deterministic grading of corrupted child ASR transcripts.

    Regression for the production bug where Yanai said "saw a dog today"
    and Whisper produced 'song dog today' / 'סונג dog today' — the tutor
    then marked him wrong ~20 turns in a row.
    """

    def _history(self, assistant_text, user_text):
        return [
            {"role": "assistant", "content": assistant_text},
            {"role": "user", "content": user_text},
        ]

    def test_correct_pronunciation_despite_garbled_transcript(self):
        result = _assess_english_speech(
            self._history('נסה לומר: "I saw a dog today"', "song dog today")
        )
        assert result is not None
        expected, verdict, matched, missing = result
        assert verdict == "correct"
        assert {"saw", "dog", "today"}.issubset(set(matched))

    def test_hebrew_script_asr_artifacts_map_to_english(self):
        result = _assess_english_speech(
            self._history('נסה לומר: "I saw a dog today"', "סונג dog טודיי")
        )
        assert result is not None
        _, verdict, matched, missing = result
        assert verdict == "correct"
        assert {"saw", "dog", "today"}.issubset(set(matched))

    def test_partial_answer_isolated(self):
        result = _assess_english_speech(
            self._history('נסה לומר: "I saw a dog today"', "dog today")
        )
        assert result is not None
        _, verdict, matched, missing = result
        assert verdict == "partial"
        assert "saw" in missing

    def test_unrelated_answer_not_forced_into_verdict(self):
        result = _assess_english_speech(
            self._history('נסה לומר: "I saw a dog today"', "אני רוצה לשחק")
        )
        assert result is None

    def test_no_expected_phrase_returns_none(self):
        result = _assess_english_speech(
            self._history("כל הכבוד! בוא נמשיך", "ok")
        )
        assert result is None


class TestTTS:
    async def test_speech_without_pin_is_child_scope(self, client, mock_openai):
        # Anonymous resolves to child scope, so speech is allowed through.
        response = await client.post("/api/tutor/speech", json={"text": "שלום", "subject": "math"})
        assert response.status_code != 401

    async def test_speech_returns_mp3(self, client, mock_openai):
        response = await client.post(
            "/api/tutor/speech",
            json={"text": "שלום", "subject": "math"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == "audio/mpeg"
        assert response.content == b"fake-mp3-bytes"
        # math voice is "shimmer" by default
        call = mock_openai.chat.completions.create.call_args
        assert call.kwargs["audio"]["voice"] == "shimmer"
        assert call.kwargs["model"] == "gpt-audio-1.5"

    async def test_speech_failure_returns_error_status(self, client, mock_openai):
        """TTS failures must NOT return 200 with a JSON body - the client fed
        the error JSON into MediaSource and the child heard silence with no
        recovery (production bug: 'לא שומעים, אמרת תקשיבי')."""
        mock_openai.chat.completions.create.side_effect = Exception("quota")
        response = await client.post(
            "/api/tutor/speech",
            json={"text": "שלום", "subject": "math"},
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code >= 500
        assert "audio" not in response.headers["content-type"]


class TestEndSession:
    async def test_end_session_creates_learning_log(self, client, child_user):
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [
                {"role": "user", "content": "2 plus 2"},
                {"role": "assistant", "content": "4"},
            ],
            "duration_minutes": 5,
        }
        response = await client.post(
            "/api/tutor/end-session",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["user_id"] == child_user.id
        assert data["subject"] == "math"
        assert data["topic"] == "addition"
        assert data["session_duration_minutes"] == 5


class TestHistory:
    async def test_history_without_pin_is_child_scope(self, client, child_user):
        # Anonymous resolves to child scope; history is a member endpoint.
        response = await client.get(f"/api/history/{child_user.name}")
        assert response.status_code != 401

    async def test_history_returns_messages(self, client, child_user):
        now = datetime.now(timezone.utc)
        async with TutorHistorySessionLocal() as session:
            session.add(
                ChatHistory(
                    child_name=child_user.name,
                    subject="math",
                    role="user",
                    content="שלום",
                    timestamp=now,
                )
            )
            session.add(
                ChatHistory(
                    child_name=child_user.name,
                    subject="math",
                    role="assistant",
                    content="היי!",
                    timestamp=now,
                )
            )
            await session.commit()

        response = await client.get(
            f"/api/history/{child_user.name}?subject=math",
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert len(data["messages"]) == 2
        assert data["messages"][0]["role"] == "user"
        assert data["messages"][1]["role"] == "assistant"


class TestEnglish:
    async def test_english_idempotency_replays_previous_response(
        self, client, child_user, mock_openai
    ):
        key = str(uuid.uuid4())
        body = {
            "user_id": child_user.id,
            "messages": [{"role": "user", "content": "Hello"}],
            "idempotency_key": key,
        }

        first = await client.post(
            "/api/tutor/english",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert first.status_code == 200
        first_data = first.json()
        assert first_data["points_earned"] == 3

        second = await client.post(
            "/api/tutor/english",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        second_data = second.json()
        assert second_data["reply"] == first_data["reply"]
        assert second_data["points_earned"] == 0
        assert second_data["total_points"] == first_data["total_points"]


class TestTutorMastery:
    async def test_daily_practice_returns_deterministic_skill_plan(self, client, child_user):
        response = await client.get(
            f"/api/tutor/daily-practice/{child_user.id}?subject=math",
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["child_id"] == child_user.id
        assert data["subject"] == "math"
        assert len(data["activities"]) == 3
        assert [item["purpose"] for item in data["activities"]] == ["review", "practice", "challenge"]
        assert all(item["skill_id"].startswith("math.") for item in data["activities"])
        assert data["curriculum_level"] == 1
        assert data["activities"][0]["level"] <= 1
        assert data["activities"][1]["level"] <= 1
        assert data["activities"][2]["level"] >= 1

    async def test_attempt_updates_mastery_and_parent_progress(self, client, child_user):
        payload = {
            "subject": "math",
            "skill_id": "math.addition.basic",
            "correct": True,
            "hints_used": 0,
            "difficulty": 1,
            "idempotency_key": str(uuid.uuid4()),
        }
        attempt = await client.post(
            f"/api/tutor/mastery/{child_user.id}/attempt",
            json=payload,
            headers={"x-app-pin": APP_PIN},
        )
        assert attempt.status_code == 200
        result = attempt.json()
        assert result["attempts"] == 1
        assert result["independent_correct"] == 1
        assert result["mastery"] > 0

        progress = await client.get(
            f"/api/tutor/progress/{child_user.id}",
            headers={"x-app-pin": APP_PIN},
        )
        assert progress.status_code == 200
        math = progress.json()["subjects"]["math"]
        skill = next(item for item in math["skills"] if item["skill_id"] == "math.addition.basic")
        assert skill["attempts"] == 1
        assert skill["independent_accuracy"] == 1.0
        assert math["practiced_skills"] == 1

    async def test_attempt_idempotency_does_not_double_count(self, client, child_user):
        key = str(uuid.uuid4())
        payload = {
            "subject": "english",
            "skill_id": "english.vocabulary.basic",
            "correct": False,
            "hints_used": 1,
            "difficulty": 1,
            "idempotency_key": key,
        }
        first = await client.post(
            f"/api/tutor/mastery/{child_user.id}/attempt",
            json=payload,
            headers={"x-app-pin": APP_PIN},
        )
        second = await client.post(
            f"/api/tutor/mastery/{child_user.id}/attempt",
            json=payload,
            headers={"x-app-pin": APP_PIN},
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json()["attempts"] == 1
        assert second.json()["idempotent_replay"] is True

    async def test_unknown_skill_is_rejected(self, client, child_user):
        response = await client.post(
            f"/api/tutor/mastery/{child_user.id}/attempt",
            json={
                "subject": "math",
                "skill_id": "math.unknown",
                "correct": True,
                "hints_used": 0,
                "difficulty": 1,
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 422


class TestChatValidation:
    async def test_chat_nonexistent_user(self, client, mock_openai):
        body = {
            "user_id": 999999,
            "subject": "math",
            "messages": [{"role": "user", "content": "שלום"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["points_earned"] == 0
        assert data["total_points"] == 0
        assert "לא מצאתי" in data["reply"] or "not found" in data["reply"].lower()


class TestPINMiddleware:
    @pytest.mark.parametrize(
        "method, url, body",
        [
            ("GET", "/api/ping", None),
            ("GET", "/api/users", None),
            ("POST", "/api/tutor/chat", {"user_id": 1, "subject": "math", "messages": [], "idempotency_key": str(uuid.uuid4())}),
            ("GET", "/api/history/NoOne", None),
            ("POST", "/api/tutor/speech", {"text": "שלום", "subject": "math"}),
            ("POST", "/api/tutor/end-session", {"user_id": 1, "subject": "math", "messages": [], "duration_minutes": 1}),
        ],
    )
    async def test_endpoint_without_pin_is_child_scope(self, client, mock_openai, method, url, body):
        """Missing PIN resolves to child scope, so the auth middleware must
        let member-facing endpoints through (never a bare 401)."""
        if method == "GET":
            response = await client.get(url)
        else:
            response = await client.post(url, json=body or {})
        assert response.status_code != 401

    @pytest.mark.parametrize(
        "method, url, body",
        [
            ("GET", "/api/ping", None),
            ("POST", "/api/tutor/chat", {"user_id": 1, "subject": "math", "messages": [], "idempotency_key": str(uuid.uuid4())}),
            ("GET", "/api/history/NoOne", None),
            ("POST", "/api/tutor/speech", {"text": "שלום", "subject": "math"}),
        ],
    )
    async def test_endpoint_accepts_valid_pin(self, client, method, url, body):
        if method == "GET":
            response = await client.get(url, headers={"x-app-pin": APP_PIN})
        else:
            response = await client.post(
                url,
                json=body or {},
                headers={"x-app-pin": APP_PIN},
            )
        assert response.status_code != 401


class TestLLMFallbacks:
    async def test_malformed_llm_response_returns_one_point(
        self, client, child_user, mock_openai
    ):
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content="this is not json"))],
            usage=MagicMock(model_dump=lambda: {}),
        )
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "שלום"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["reply"] == "this is not json"
        assert data["points_earned"] == 1

    async def test_empty_json_object_reply_gets_friendly_fallback(
        self, client, child_user, mock_openai
    ):
        # Regression: production showed Koko bubbles containing literally "{}".
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[MagicMock(message=MagicMock(content="{}"))],
            usage=MagicMock(model_dump=lambda: {}),
        )
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "שלום"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        resp = await client.post(
            "/api/tutor/chat", json=body, headers={"x-app-pin": APP_PIN}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["reply"] != "{}"
        assert "ננסה שוב" in data["reply"]

    async def test_negative_points_gets_hard_capped_to_one(
        self, client, child_user, mock_openai
    ):
        mock_openai.chat.completions.create.return_value = MagicMock(
            choices=[
                MagicMock(
                    message=MagicMock(
                        content='{"reply_text": "ככה", "points_earned": -100}'
                    )
                )
            ],
            usage=MagicMock(model_dump=lambda: {}),
        )
        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "שלום"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat",
            json=body,
            headers={"x-app-pin": APP_PIN},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["points_earned"] == 1


class TestSubjectSeparation:
    async def test_math_and_english_history_are_separate(
        self, client, child_user, mock_openai
    ):
        math_body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "1+1"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        english_body = {
            "user_id": child_user.id,
            "messages": [{"role": "user", "content": "cat"}],
            "idempotency_key": str(uuid.uuid4()),
        }

        math_resp = await client.post(
            "/api/tutor/chat",
            json=math_body,
            headers={"x-app-pin": APP_PIN},
        )
        english_resp = await client.post(
            "/api/tutor/english",
            json=english_body,
            headers={"x-app-pin": APP_PIN},
        )
        assert math_resp.json()["total_points"] == 3
        assert english_resp.json()["total_points"] == 3

        math_hist = await client.get(
            f"/api/history/{child_user.name}?subject=math",
            headers={"x-app-pin": APP_PIN},
        )
        english_hist = await client.get(
            f"/api/history/{child_user.name}?subject=english",
            headers={"x-app-pin": APP_PIN},
        )
        assert len(math_hist.json()["messages"]) == 2
        assert len(english_hist.json()["messages"]) == 2


class TestChatHistoryPersistence:
    async def test_new_session_user_message_saved_with_prior_history(
        self, client, child_user, mock_openai
    ):
        # Regression: append_chat_messages used to slice the session payload by
        # the total DB row count, so once a child had accumulated history, every
        # new session message was silently dropped (production DB held only
        # assistant messages). Seed prior rows to simulate that state.
        now = datetime.now(timezone.utc)
        async with TutorHistorySessionLocal() as session:
            for i in range(5):
                session.add(
                    ChatHistory(
                        child_name=child_user.name,
                        subject="math",
                        role="assistant",
                        content=f"old reply {i}",
                        timestamp=now,
                    )
                )
            await session.commit()

        body = {
            "user_id": child_user.id,
            "subject": "math",
            "messages": [{"role": "user", "content": "הודעה חדשה מסשן חדש"}],
            "idempotency_key": str(uuid.uuid4()),
        }
        response = await client.post(
            "/api/tutor/chat", json=body, headers={"x-app-pin": APP_PIN}
        )
        assert response.status_code == 200

        hist = await client.get(
            f"/api/history/{child_user.name}?subject=math",
            headers={"x-app-pin": APP_PIN},
        )
        contents = [m["content"] for m in hist.json()["messages"]]
        assert "הודעה חדשה מסשן חדש" in contents

    async def test_second_turn_persists_both_messages(
        self, client, child_user, mock_openai
    ):
        first = await client.post(
            "/api/tutor/english",
            json={
                "user_id": child_user.id,
                "messages": [{"role": "user", "content": "first msg"}],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/tutor/english",
            json={
                "user_id": child_user.id,
                "messages": [
                    {"role": "user", "content": "first msg"},
                    {"role": "assistant", "content": first.json()["reply"]},
                    {"role": "user", "content": "second msg"},
                ],
                "idempotency_key": str(uuid.uuid4()),
            },
            headers={"x-app-pin": APP_PIN},
        )
        assert second.status_code == 200

        hist = await client.get(
            f"/api/history/{child_user.name}?subject=english",
            headers={"x-app-pin": APP_PIN},
        )
        contents = [m["content"] for m in hist.json()["messages"]]
        assert "first msg" in contents
        assert "second msg" in contents


class TestOrchestrator:
    async def test_israel_day_is_converted_to_utc_bounds(self, monkeypatch):
        import orchestrator

        israel_time = datetime(2026, 9, 1, 21, 30, tzinfo=ZoneInfo("Asia/Jerusalem"))
        monkeypatch.setattr(orchestrator, "_local_now", lambda: israel_time)

        since, until = orchestrator._today_utc_bounds()

        assert since == datetime(2026, 8, 31, 21, 0)
        assert until.date() == datetime(2026, 9, 1).date()
        assert until.hour == 20
        assert until.minute == 59

    async def test_telegram_feedback_is_stored_per_child_and_acknowledged(
        self, monkeypatch
    ):
        from agents import messenger_agent

        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
        monkeypatch.setattr(
            messenger_agent,
            "_get_children",
            AsyncMock(
                return_value=[SimpleNamespace(name="נויה"), SimpleNamespace(name="ינאי")]
            ),
        )
        send_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(messenger_agent, "send_telegram_message", send_mock)

        await messenger_agent.check_telegram_feedback(
            {
                "update_id": 987654,
                "message": {
                    "chat": {"id": 123456},
                    "from": {"is_bot": False},
                    "text": "נויה - לחזק תרגילי לוח הכפל\nינאי - לתרגל אנגלית",
                },
            }
        )

        noya_directives = await get_latest_parent_feedback("נויה", "math")
        yanai_directives = await get_latest_parent_feedback("ינאי", "english")
        assert "נויה - לחזק תרגילי לוח הכפל" in noya_directives
        assert "ינאי - לתרגל אנגלית" in yanai_directives
        acknowledgement = send_mock.await_args.args[0]
        assert "ההנחיות התקבלו ונשמרו" in acknowledgement
        assert "נויה / חשבון" in acknowledgement
        assert "ינאי / אנגלית" in acknowledgement

    async def test_daily_report_lock_prevents_duplicate_telegrams(self, monkeypatch):
        import orchestrator

        # Pin "today" to a deterministic date so this test does not collide with
        # other tests that may have acquired the daily-report lock.
        fixed_now = datetime(2030, 1, 1, 21, 30, tzinfo=ZoneInfo("Asia/Jerusalem"))
        monkeypatch.setattr(orchestrator, "_local_now", lambda: fixed_now)

        # Stub the messenger so no real Telegram calls are made.
        send_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(orchestrator, "_send_via_messenger", send_mock)

        # First run should acquire the lock and "send" the report.
        result1 = await orchestrator.run_daily_orchestration()
        assert result1["skipped"] is False
        assert result1["telegram_sent"] is True
        assert send_mock.call_count == 1

        # Second run must be skipped by the daily-report lock and never send.
        result2 = await orchestrator.run_daily_orchestration()
        assert result2["skipped"] is True
        assert result2["telegram_sent"] is False
        assert send_mock.call_count == 1

    async def test_daily_report_strips_llm_fabricated_inactive_line(self, monkeypatch):
        # Regression: the LLM invented its own "לא פעל היום" line with a wrong
        # name (ליבי vs לביא) while also writing an active section for the same
        # child. The fabricated line must be stripped and the deterministic
        # inactive list appended instead.
        import orchestrator
        import tutors

        llm_summary = (
            "📅 דוח יומי - 20/10/2026\n"
            "**לביא**\n"
            "📐 שליטה בחיבור.\n"
            "💤 לא פעל היום: לביא"
        )

        async def fake_call_llm(system_prompt, conversation, max_tokens=None):
            return llm_summary

        monkeypatch.setattr(tutors, "call_llm", fake_call_llm)
        monkeypatch.setattr(orchestrator, "call_llm", fake_call_llm, raising=False)

        report_data = [
            {
                "child_name": "לביא",
                "grade_level": "כיתה א",
                "subjects": {
                    "math": {
                        "message_count": 5,
                        "average_words_per_message": 1.5,
                        "is_lazy_spam": False,
                        "profile_summary": "מתקדם יפה",
                    },
                    "english": {
                        "message_count": 0,
                        "average_words_per_message": 0.0,
                        "is_lazy_spam": False,
                        "profile_summary": "",
                    },
                },
                "wellness": {"workouts_completed": 0, "activity_minutes": 0, "recommendations": []},
            },
            {
                "child_name": "ליבי",
                "grade_level": "גן",
                "subjects": {
                    "math": {
                        "message_count": 0,
                        "average_words_per_message": 0.0,
                        "is_lazy_spam": False,
                        "profile_summary": "",
                    },
                    "english": {
                        "message_count": 0,
                        "average_words_per_message": 0.0,
                        "is_lazy_spam": False,
                        "profile_summary": "",
                    },
                },
                "wellness": {"workouts_completed": 0, "activity_minutes": 0, "recommendations": []},
            },
        ]

        summary = await orchestrator._generate_summary_text(report_data)

        assert "לא פעלו היום: ליבי" in summary
        assert "לא פעל היום: לביא" not in summary

    async def test_daily_report_strips_cross_child_name_mentions(self, monkeypatch):
        # Regression: the 21/10 report leaked "ונויה מתבקשת לשמור על תזונה"
        # inside לביא's fitness bullet. Any bullet under **X** that names a
        # different child must be dropped.
        import orchestrator
        import tutors

        llm_summary = (
            "📅 דוח יומי - 21/10/2026\n"
            "**נויה**\n"
            "🔤 נויה השתתפה באנגלית.\n"
            "**לביא**\n"
            "📐 לביא הצטיין בחיבור.\n"
            "🏃 אין פעילות גופנית ונויה מתבקשת לשמור על תזונה מאוזנת.\n"
            "**ליבי**\n"
            "📐 ליבי טובה בחשבון פשוט."
        )

        async def fake_call_llm(system_prompt, conversation, max_tokens=None):
            return llm_summary

        monkeypatch.setattr(tutors, "call_llm", fake_call_llm)
        monkeypatch.setattr(orchestrator, "call_llm", fake_call_llm, raising=False)

        def subject_data(count):
            return {
                "message_count": count,
                "average_words_per_message": 2.0,
                "is_lazy_spam": False,
                "profile_summary": "",
            }

        report_data = [
            {
                "child_name": name,
                "grade_level": "כיתה",
                "subjects": {"math": subject_data(5), "english": subject_data(0)},
                "wellness": {"workouts_completed": 0, "activity_minutes": 0, "recommendations": []},
            }
            for name in ("נויה", "לביא", "ליבי")
        ]

        summary = await orchestrator._generate_summary_text(report_data)

        # The mixed-name bullet inside לביא's section must be gone.
        assert "נויה מתבקשת" not in summary
        # Other sections stay intact.
        assert "לביא הצטיין בחיבור" in summary
        assert "ליבי טובה בחשבון פשוט" in summary
        assert "נויה השתתפה באנגלית" in summary


class TestDatabaseMigrations:
    async def test_chat_history_has_required_columns(self, setup_database):
        async with tutor_history_engine.begin() as conn:
            result = await conn.execute(text("PRAGMA table_info(chat_history)"))
            columns = {row[1] for row in result.fetchall()}
        assert "id" in columns
        assert "child_name" in columns
        assert "subject" in columns
        assert "content" in columns
        assert "idempotency_key" in columns

    async def test_student_profiles_has_total_points(self, setup_database):
        # student_profiles lives in the tutor-history database (per-sub-child data).
        async with tutor_history_engine.begin() as conn:
            result = await conn.execute(text("PRAGMA table_info(student_profiles)"))
            columns = {row[1] for row in result.fetchall()}
        assert "total_points" in columns

    async def test_idempotency_unique_index_exists(self, setup_database):
        async with tutor_history_engine.begin() as conn:
            result = await conn.execute(text("PRAGMA index_list(chat_history)"))
            indexes = {row[1] for row in result.fetchall()}
        assert "uq_chat_idempotency" in indexes
