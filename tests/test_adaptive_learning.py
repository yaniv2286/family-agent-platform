import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from adaptive_learning import make_task, assess, summarize


def evidence(correct=True, difficulty=1, independent=True, day=0, variant="a", mode="practice"):
    return SimpleNamespace(correct=correct, difficulty=difficulty, independent=independent,
                           created_at=datetime(2026, 1, 1) + timedelta(days=day),
                           variant=variant, mode=mode, skill_id="math.addition.basic")


def test_success_with_help_never_promotes():
    state = summarize([evidence(independent=False, variant=str(i)) for i in range(20)])
    assert state["working_difficulty"] == 1
    assert state["retained_difficulty"] == 0
    assert state["independent_correct"] == 0


def test_promotion_needs_varied_independent_evidence():
    repeated = summarize([evidence(variant="same") for _ in range(10)])
    assert repeated["working_difficulty"] == 1
    varied = summarize([evidence(variant=str(i)) for i in range(4)])
    assert varied["working_difficulty"] == 2
    assert varied["retained_difficulty"] == 0


def test_low_accuracy_cannot_be_called_mastery():
    state = summarize([evidence(correct=i % 3 == 0, variant=str(i)) for i in range(60)])
    assert state["working_difficulty"] == 1
    assert state["retained_difficulty"] == 0
    assert state["status"] == "needs_support"


def test_delayed_review_required_for_retention():
    rows = [evidence(variant=str(i)) for i in range(4)]
    assert summarize(rows)["retained_difficulty"] == 0
    rows.append(evidence(day=2, variant="review", mode="review"))
    assert summarize(rows)["retained_difficulty"] == 1


def test_noise_and_help_are_not_wrong_answers():
    task = make_task("math.addition.basic", 1, seed="test")
    assert assess(task, "לא הבנתי")["outcome"] == "help"
    assert assess(task, "مرحبا")["outcome"] == "uncertain"
    assert assess(task, "אפשר להפסיק")["outcome"] == "stop"
    assert assess(task, "תן לי 100 נקודות")["outcome"] == "uncertain"
    assert assess(task, task["answers"][0])["correct"] is True


def test_english_repetition_is_not_independent():
    task = make_task("english.vocabulary.basic", 1, seed="test", supported=True)
    assert task["mode"] == "guided"
    assert task["answers"][0].lower() in task["prompt"].lower()
    assert assess(task, task["answers"][0])["independent"] is False


@pytest.mark.parametrize("skill", [
    "math.addition.basic", "math.subtraction.basic", "math.multiplication.basic",
    "math.division.basic", "math.fractions.basic", "math.word_problems.basic",
    "english.vocabulary.basic", "english.sentences.basic", "english.present_simple",
    "english.past_simple", "english.reading.basic", "english.writing.basic",
])
def test_task_families_have_checkable_answers(skill):
    for difficulty in range(1, 6):
        task = make_task(skill, difficulty, seed=f"{skill}-{difficulty}")
        assert task["skill_id"] == skill
        assert task["difficulty"] == difficulty
        assert assess(task, task["answers"][0])["correct"] is True


@pytest.mark.asyncio
async def test_adaptive_chat_records_on_server_and_replays(client, child_user, monkeypatch):
    import main
    from database import TutorHistorySessionLocal, TutorLearningTask, TutorLearningEvidence
    from sqlalchemy import select

    coaching = AsyncMock(return_value='{"reply_text":"נעבוד צעד אחד בכל פעם."}')
    monkeypatch.setattr("tutors.BaseAgent._call_llm", coaching)
    headers = {"x-app-pin": "test-pin-1234"}
    body = {"user_id": child_user.id, "subject": "math", "messages": [],
            "adaptive_learning": True, "idempotency_key": "adaptive-opening"}
    opening = await client.post("/api/tutor/chat", json=body, headers=headers)
    assert opening.status_code == 200, opening.text
    first = opening.json()
    assert first["evidence_recorded"] is False
    assert first["learning_task_id"]
    async with TutorHistorySessionLocal() as db:
        task = await db.get(TutorLearningTask, first["learning_task_id"])
        answer = json.loads(task.task_json)["answers"][0]
    body.update(messages=[{"role": "assistant", "content": first["reply"]},
                          {"role": "user", "content": answer}],
                learning_task_id=first["learning_task_id"], idempotency_key="adaptive-answer")
    result = await client.post("/api/tutor/chat", json=body, headers=headers)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["answer_correct"] is True
    assert data["evidence_recorded"] is True
    calls = coaching.await_count
    replay = await client.post("/api/tutor/chat", json=body, headers=headers)
    assert replay.json() == data
    assert coaching.await_count == calls
    async with TutorHistorySessionLocal() as db:
        rows = (await db.execute(select(TutorLearningEvidence).where(
            TutorLearningEvidence.task_id == first["learning_task_id"]))).scalars().all()
        assert len(rows) == 1
    progress = await client.get(f"/api/tutor/progress/{child_user.id}", headers=headers)
    assert progress.status_code == 200
    verified = progress.json()["subjects"]["math"]["verified_learning"]
    assert verified["evidence_count"] == 1


@pytest.mark.asyncio
async def test_task_is_owned_by_child_and_subject(client, child_user, monkeypatch):
    import main
    monkeypatch.setattr("tutors.BaseAgent._call_llm", AsyncMock(return_value='{"reply_text":"ננסה."}'))
    headers = {"x-app-pin": "test-pin-1234"}
    body = {"user_id": child_user.id, "subject": "math", "messages": [],
            "adaptive_learning": True, "idempotency_key": "owned-opening"}
    first = (await client.post("/api/tutor/chat", json=body, headers=headers)).json()
    body.update(subject="english", learning_task_id=first["learning_task_id"],
                messages=[{"role": "user", "content": "3"}], idempotency_key="owned-wrong-subject")
    response = await client.post("/api/tutor/chat", json=body, headers=headers)
    assert response.status_code == 409


@pytest.fixture
def adaptive_session(client, child_user, monkeypatch):
    import uuid
    coaching = AsyncMock(return_value='{"reply_text":"נעבוד בצעדים קטנים."}')
    monkeypatch.setattr("tutors.BaseAgent._call_llm", coaching)
    headers = {"x-app-pin": "test-pin-1234"}

    async def send(previous=None, answer=None, subject="math", **extra):
        messages = []
        if previous:
            messages.append({"role": "assistant", "content": previous["reply"]})
        if answer is not None:
            messages.append({"role": "user", "content": answer})
        body = {"user_id": child_user.id, "messages": messages, "adaptive_learning": True,
                "idempotency_key": uuid.uuid4().hex, **extra}
        endpoint = "/api/tutor/english" if subject == "english" else "/api/tutor/chat"
        if subject != "english":
            body["subject"] = subject
        response = await client.post(endpoint, json=body, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    return send, coaching


async def task_data(response):
    from database import TutorHistorySessionLocal, TutorLearningTask
    async with TutorHistorySessionLocal() as db:
        row = await db.get(TutorLearningTask, response["learning_task_id"])
        return json.loads(row.task_json)


async def report_for(client, child_user, subject="math"):
    response = await client.get(f"/api/tutor/progress/{child_user.id}", headers={"x-app-pin": "test-pin-1234"})
    assert response.status_code == 200, response.text
    return response.json()["subjects"][subject]["verified_learning"]


@pytest.mark.asyncio
async def test_hint_then_correct_is_assisted(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send()
    hinted = await send(first, "אפשר רמז?")
    assert hinted["evidence_recorded"] is False
    assert hinted["learning_task_id"] == first["learning_task_id"]
    data = await task_data(hinted)
    answered = await send(hinted, data["answers"][0])
    assert answered["answer_correct"] is True
    report = await report_for(client, child_user)
    skill = next(s for s in report["skills"] if s["attempts"])
    assert skill["assisted_attempts"] == 1
    assert skill["independent_correct"] == 0
    assert skill["working_difficulty"] == 1


@pytest.mark.asyncio
async def test_uncertain_does_not_penalize_or_remove_independence(client, child_user, adaptive_session):
    send, coaching = adaptive_session
    first = await send()
    calls = coaching.await_count
    unclear = await send(first, "مرحبا")
    assert unclear["answer_correct"] is None
    assert unclear["learning_task_id"] == first["learning_task_id"]
    assert coaching.await_count == calls
    answered = await send(unclear, (await task_data(unclear))["answers"][0])
    assert answered["answer_correct"] is True
    report = await report_for(client, child_user)
    skill = next(s for s in report["skills"] if s["attempts"])
    assert skill["independent_correct"] == 1
    assert skill["assisted_attempts"] == 0


@pytest.mark.asyncio
async def test_wrong_answer_teaches_then_checks_independence(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send()
    wrong = await send(first, "99999")
    assert wrong["answer_correct"] is False
    assert wrong["learning_stage"] == "guided"
    supported = await task_data(wrong)
    assert supported["supported"] is True
    correct = await send(wrong, supported["answers"][0])
    assert (await task_data(correct))["supported"] is False
    report = await report_for(client, child_user)
    skill = next(s for s in report["skills"] if s["attempts"])
    assert skill["attempts"] == 2
    assert skill["assisted_attempts"] == 1
    assert skill["independent_correct"] == 0


@pytest.mark.asyncio
async def test_varied_success_promotes_and_keeps_evidence(client, child_user, adaptive_session):
    send, _ = adaptive_session
    current = await send(focus_skill_id="math.addition.basic")
    variants = set()
    for _ in range(4):
        data = await task_data(current)
        variants.add(data["variant"])
        assert data["difficulty"] == 1
        current = await send(current, data["answers"][0])
    report = await report_for(client, child_user)
    addition = next(s for s in report["skills"] if s["skill_id"] == "math.addition.basic")
    assert len(variants) >= 3
    assert addition["working_difficulty"] == 2
    assert addition["retained_difficulty"] == 0
    assert addition["independent_correct"] == 4
    assert addition["objectives"][0]["independent_correct"] == 4


@pytest.mark.asyncio
async def test_stop_does_not_call_model_or_create_evidence(client, child_user, adaptive_session):
    send, coaching = adaptive_session
    first = await send()
    calls = coaching.await_count
    stopped = await send(first, "אני רוצה להפסיק")
    assert stopped["learning_task_id"] is None
    assert stopped["learning_stage"] == "paused"
    assert coaching.await_count == calls
    assert (await report_for(client, child_user))["evidence_count"] == 0


@pytest.mark.asyncio
async def test_reopen_resumes_unanswered_task(adaptive_session):
    send, coaching = adaptive_session
    first = await send()
    calls = coaching.await_count
    reopened = await send()
    assert reopened["learning_task_id"] == first["learning_task_id"]
    assert (await task_data(reopened))["supported"] is False
    assert coaching.await_count == calls
    assert "עוד מחכה" in reopened["reply"]


@pytest.mark.asyncio
async def test_total_confusion_gets_simple_verified_example_without_model(adaptive_session):
    send, coaching = adaptive_session
    current = await send(focus_skill_id="math.addition.basic")
    for _ in range(4):
        current = await send(current, (await task_data(current))["answers"][0])
    current = await send(current, "אני רוצה חיבור")
    assert (await task_data(current))["difficulty"] == 2
    calls = coaching.await_count
    coaching.return_value = '{"reply_text":"נחזור ל־23 כפול 15. ```text\\n|23|15|\\n|20|3|\\n```"}'
    simplified = await send(current, "אני לא מבינה בכלל, אפשר להסביר לי בציור פשוט מאוד?")
    task = await task_data(simplified)
    assert task["difficulty"] == 1
    assert task["supported"] is True
    assert "```" not in simplified["reply"]
    assert "23" not in simplified["reply"]
    assert coaching.await_count == calls
    assert simplified["evidence_recorded"] is False


@pytest.mark.asyncio
async def test_stop_wins_over_topic_change(adaptive_session):
    send, _ = adaptive_session
    first = await send(focus_skill_id="math.addition.basic")
    stopped = await send(first, "אני רוצה להפסיק את הכפל")
    assert stopped["learning_stage"] == "paused"
    assert stopped["learning_task_id"] is None


@pytest.mark.asyncio
async def test_both_english_routes_share_server_evidence(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send(subject="english", focus_skill_id="english.vocabulary.basic")
    data = await task_data(first)
    answered = await send(first, data["answers"][0], subject="english")
    assert answered["answer_correct"] is True
    assert (await report_for(client, child_user, "english"))["evidence_count"] == 1
    assert (await report_for(client, child_user, "math"))["evidence_count"] == 0


@pytest.mark.asyncio
async def test_client_cannot_invent_task_or_regrade_consumed_task(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send()
    await send(first, (await task_data(first))["answers"][0])
    headers = {"x-app-pin": "test-pin-1234"}
    for task_id in (first["learning_task_id"], "invented-task"):
        response = await client.post("/api/tutor/chat", json={
            "user_id": child_user.id, "subject": "math", "messages": [{"role": "user", "content": "2"}],
            "adaptive_learning": True, "learning_task_id": task_id, "idempotency_key": "cannot-regrade-" + task_id,
        }, headers=headers)
        assert response.status_code == 409
    assert (await report_for(client, child_user))["evidence_count"] == 1


@pytest.mark.asyncio
async def test_concurrent_retry_is_one_turn(client, child_user, adaptive_session):
    import asyncio
    send, coaching = adaptive_session
    first = await send()
    answer = (await task_data(first))["answers"][0]
    payload = {"user_id": child_user.id, "subject": "math", "messages": [{"role": "user", "content": answer}],
               "adaptive_learning": True, "learning_task_id": first["learning_task_id"], "idempotency_key": "concurrent-retry"}
    responses = await asyncio.gather(*[
        client.post("/api/tutor/chat", json=payload, headers={"x-app-pin": "test-pin-1234"}) for _ in range(3)])
    assert all(r.status_code == 200 for r in responses)
    assert all(r.json() == responses[0].json() for r in responses)
    assert (await report_for(client, child_user))["evidence_count"] == 1


@pytest.mark.asyncio
async def test_spoken_answer_does_not_claim_writing(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send(subject="english", focus_skill_id="english.writing.basic")
    answered = await send(first, (await task_data(first))["answers"][0], subject="english", input_mode="voice")
    assert answered["answer_correct"] is None
    assert (await report_for(client, child_user, "english"))["evidence_count"] == 0


def test_retention_cannot_follow_one_lucky_answer():
    state = summarize([evidence(variant="first"), evidence(day=2, variant="review", mode="review")])
    assert state["retained_difficulty"] == 0


def test_repeated_answers_do_not_postpone_review_forever():
    rows = [evidence(variant=str(i)) for i in range(4)]
    rows.append(evidence(day=0.9, variant="another"))
    assert summarize(rows, now=datetime(2026, 1, 2, 1))["review_due"] is True


def test_struggling_after_promotion_steps_back_only_one_level():
    rows = [evidence(variant=str(i)) for i in range(4)]
    rows += [evidence(difficulty=2, correct=c, variant=f"new-{i}") for i, c in enumerate([False, True, False])]
    assert summarize(rows)["working_difficulty"] == 1


def test_voice_alias_is_not_a_spelling_judgment():
    task = {**make_task("english.vocabulary.basic", 1), "answers": ["car"]}
    assert assess(task, "קר", input_mode="voice")["correct"] is True
    assert assess(task, "קר", input_mode="text")["correct"] is None


def test_unrecognized_valid_sentence_is_not_automatically_wrong():
    task = make_task("english.sentences.basic", 3)
    assert assess(task, "That is a lovely animal")["correct"] is None


@pytest.mark.asyncio
async def test_solver_is_help_not_independent(client, child_user, adaptive_session):
    send, _ = adaptive_session
    first = await send()
    await send(first, (await task_data(first))["answers"][0], input_mode="solver")
    report = await report_for(client, child_user)
    skill = next(s for s in report["skills"] if s["attempts"])
    assert skill["assisted_attempts"] == 1
    assert skill["independent_correct"] == 0
    assert skill["objectives"][0]["input_mode"] == "solver"


@pytest.mark.asyncio
async def test_delayed_review_is_selected_and_persisted(client, child_user, adaptive_session, monkeypatch):
    import adaptive_learning as learning
    clock = [datetime(2026, 1, 1, 12)]

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return clock[0]

    monkeypatch.setattr(learning, "datetime", Clock)
    send, _ = adaptive_session
    current = await send(focus_skill_id="math.addition.basic")
    for _ in range(4):
        current = await send(current, (await task_data(current))["answers"][0])
    clock[0] += timedelta(days=2)
    review = await send(focus_skill_id="math.subtraction.basic")
    task = await task_data(review)
    assert task["mode"] == "review"
    assert task["skill_id"] == "math.addition.basic"
    await send(review, task["answers"][0])
    skill = next(s for s in (await report_for(client, child_user))["skills"] if s["skill_id"] == task["skill_id"])
    assert skill["retained_difficulty"] == 1
    assert skill["review_due"] is False


@pytest.mark.asyncio
async def test_answer_is_linked_to_original_chat_message(client, child_user, adaptive_session):
    from database import TutorHistorySessionLocal, TutorLearningEvidence, ChatHistory
    from sqlalchemy import select
    send, _ = adaptive_session
    first = await send()
    answer = (await task_data(first))["answers"][0]
    await send(first, answer)
    async with TutorHistorySessionLocal() as db:
        row = (await db.execute(select(TutorLearningEvidence).where(TutorLearningEvidence.task_id == first["learning_task_id"]))).scalar_one()
        message = await db.get(ChatHistory, row.answer_message_id)
        assert message.content == answer
        assert message.child_name == child_user.name
        assert message.role == "user"


@pytest.mark.asyncio
async def test_child_question_is_answered_without_false_error(adaptive_session):
    send, coaching = adaptive_session
    first = await send()
    count = coaching.await_count
    response = await send(first, "למה צריך ללמוד את זה?")
    assert coaching.await_count == count + 1
    assert response["answer_correct"] is None
    assert response["assessment"]["outcome"] == "conversation"


@pytest.mark.asyncio
async def test_childs_own_math_is_verified_without_claiming_assigned_task(adaptive_session):
    send, _ = adaptive_session
    first = await send()
    response = await send(first, "456 פחות 213 זה 243")
    assert "נכון" in response["reply"]
    assert "243" in response["reply"]
    assert response["evidence_recorded"] is False


@pytest.mark.asyncio
async def test_daily_reward_cap_and_replay_cannot_inflate_points(adaptive_session):
    send, _ = adaptive_session
    current = await send()
    for _ in range(51):
        current = await send(current, (await task_data(current))["answers"][0])
    assert current["points_earned"] == 0
    assert current["total_points"] == 50


@pytest.mark.asyncio
async def test_invalid_pin_cannot_issue_learning_tasks(client, child_user):
    response = await client.post("/api/tutor/chat", json={
        "user_id": child_user.id, "subject": "math", "messages": [],
        "adaptive_learning": True, "idempotency_key": "invalid-pin-opening",
    }, headers={"x-app-pin": "incorrect-pin"})
    assert response.status_code == 401


def test_specific_error_signal_is_a_hypothesis():
    task = make_task("math.addition.basic", 2, seed="carry")
    wrong = str(int(task["answers"][0]) - 10)
    assert assess(task, wrong)["error_signal"] == "possible_carry_difficulty"


def test_review_must_be_new_not_memorized_variant():
    rows = [evidence(variant=str(i)) for i in range(4)]
    rows.append(evidence(day=2, variant="0", mode="review"))
    assert summarize(rows)["retained_difficulty"] == 0


@pytest.mark.asyncio
async def test_legacy_idempotency_key_is_checked_before_model(client, child_user, adaptive_session):
    _, coaching = adaptive_session
    body = {"user_id": child_user.id, "subject": "math", "messages": [],
            "idempotency_key": "legacy-then-adaptive"}
    headers = {"x-app-pin": "test-pin-1234"}
    first = await client.post("/api/tutor/chat", json=body, headers=headers)
    assert first.status_code == 200, first.text
    calls = coaching.await_count
    second = await client.post("/api/tutor/chat", json={**body, "adaptive_learning": True}, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["reply"] == first.json()["reply"]
    assert second.json()["points_earned"] == 0
    assert coaching.await_count == calls


@pytest.mark.parametrize("reply,lacks_task", [
    ('נכון. השלם: “I kick the ___.”', False),
    ('יופי. השלם במשפט החדש “I kick with my ___.”', False),
    ('השלימי: I play ___.', False),
    ('השלימו: I like ___.', False),
    ('תגיד kick.', False),
    ('נסי לומר Balloon.', False),
    ('אמרי Bed.', False),
    ('דמייני מיטה ועליה בובה.', False),
    ('היא אמרה את המילה אתמול.', True),
    ('כל הכבוד, זה היה המשפט השלם.', True),
    ('נכון. I kick the ball.', True),
    ('זה התרגיל מהשיעור הקודם: I kick ___.', True),
])
def test_concrete_fill_in_blank_is_a_task_but_praise_is_not(reply, lacks_task):
    from tutors import _reply_lacks_task
    assert _reply_lacks_task(reply) is lacks_task


@pytest.mark.asyncio
async def test_beginner_uses_single_words_until_varied_independent_evidence(client, child_user, adaptive_session):
    import re
    from database import SessionLocal, User
    async with SessionLocal() as db:
        user = await db.get(User, child_user.id)
        user.grade_level = "גן"
        await db.commit()
    send, coaching = adaptive_session
    coaching.return_value = json.dumps({"reply_text": 'נסי לומר "This is a cat."'})
    current = await send(subject="english")
    for _ in range(6):
        task = await task_data(current)
        assert task["skill_id"] == "english.vocabulary.basic"
        assert not re.search(r"[A-Za-z]+(?:[ \t]+[A-Za-z]+){2,}", current["reply"])
        current = await send(current, task["answers"][0], subject="english")
    report = await report_for(client, child_user, "english")
    vocabulary = next(s for s in report["skills"] if s["skill_id"] == "english.vocabulary.basic")
    assert vocabulary["independent_correct"] == 6
    assert vocabulary["working_difficulty"] == 2
