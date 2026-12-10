import asyncio
import hashlib
import json
import random
import re
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from fractions import Fraction
from weakref import WeakValueDictionary

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database import (
    ChatHistory, StudentProfile, EnglishCoursePlacement, TutorHistorySessionLocal, TutorLearningTask,
    TutorLearningEvidence, TutorLearningTurn, TUTOR_CURRICULUM, grade_level_cap,
)

_LOCKS = WeakValueDictionary()
_WORDS = [
    ("כלב", "dog"), ("חתול", "cat"), ("ספר", "book"), ("תפוח", "apple"),
    ("כדור", "ball"), ("עץ", "tree"), ("בית", "house"), ("דג", "fish"),
    ("ציפור", "bird"), ("ארנב", "rabbit"), ("מכונית", "car"), ("בננה", "banana"),
    ("חלון", "window"), ("דלת", "door"), ("שולחן", "table"), ("כיסא", "chair"),
]
_STATUS = {
    "diagnostic": "אוספים ראיות ראשונות", "developing": "מתרגלים עצמאות",
    "needs_support": "נדרשת תמיכה", "retained": "הצלחה גם בחזרה מאוחרת",
}
_SIGNALS = {
    "possible_carry_difficulty": "כדאי לבדוק מעבר עשרת והמרה",
    "possible_borrowing_difficulty": "כדאי לבדוק פריטה בחיסור",
    "possible_operation_confusion": "כדאי לבדוק את משמעות הפעולה",
    "needs_language_support": "נדרש תרגול שפתי נוסף",
    "needs_diagnostic_probe": "סיבת הטעות עדיין אינה ידועה; נדרשת בדיקת המשך",
}


def normalize(value):
    value = value.lower().replace("’", "'").replace("i'm", "i am").replace("it's", "it is").replace("don't", "do not")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s/.-]", " ", value, flags=re.UNICODE)).strip(" .")


def make_task(skill_id, difficulty, seed=None, supported=False, mode="practice"):
    rng = random.Random(seed or uuid.uuid4().hex)
    d = max(1, min(5, difficulty))
    answers = []
    if skill_id.startswith("math."):
        upper = [5, 10, 49, 199, 999][d - 1]
        a, b = rng.randint(1, upper), rng.randint(1, upper)
        if ".addition." in skill_id:
            if d == 2:
                a = rng.randint(6, 9)
                b = rng.randint(11 - a, 9)
            elif d >= 3:
                a = rng.randint(1 if d == 3 else 10, 4 if d == 3 else 49) * 10 + rng.randint(5, 9)
                b = rng.randint(1 if d == 3 else 10, 4 if d == 3 else 49) * 10 + rng.randint(5, 9)
                if d == 5:
                    a, b = a // 100 * 100 + 95, b // 100 * 100 + 96
        elif ".subtraction." in skill_id and d >= 2:
            if d == 2:
                a = rng.randint(11, 15)
                b = rng.randint(a % 10 + 1, 9)
            elif d == 3:
                a = rng.randint(3, 9) * 10 + rng.randint(0, 5)
                b = rng.randint(1, a // 10 - 1) * 10 + rng.randint(a % 10 + 1, 9)
            elif d == 4:
                a = rng.randint(2, 9) * 100 + rng.randint(1, 8) * 10 + rng.randint(0, 5)
                b = rng.randint(1, a // 100 - 1) * 100 + rng.randint(0, 9) * 10 + rng.randint(a % 10 + 1, 9)
            else:
                a = rng.randint(2, 9) * 100 + rng.randint(0, 5)
                b = rng.randint(1, 9) * 10 + rng.randint(a % 10 + 1, 9)
        if ".addition." in skill_id or ".word_problems." in skill_id:
            value, expression = a + b, f"{a} + {b}"
            prompt = f"כמה זה {expression}?"
            if ".word_problems." in skill_id:
                prompt = f"בקופסה יש {a} עפרונות. הוסיפו עוד {b}. כמה עפרונות יש עכשיו בקופסה?"
            hint = "אפשר לפרק את המספר השני לחלקים ולהוסיף חלק אחד בכל פעם."
        elif ".subtraction." in skill_id:
            a, b = max(a, b), min(a, b)
            value, expression = a - b, f"{a} - {b}"
            prompt = f"כמה זה {expression}?"
            hint = "אפשר לחסר מעט בכל צעד, או לבדוק כמה צריך להוסיף למספר הקטן כדי להגיע לגדול."
        elif ".multiplication." in skill_id:
            a, b = rng.randint(1, [3, 5, 10, 12, 20][d - 1]), rng.randint(2, [3, 5, 10, 12, 20][d - 1])
            value, expression = a * b, f"{a} × {b}"
            prompt = f"כמה זה {expression}?"
            hint = f"אפשר לחשוב על {a} קבוצות, ובכל קבוצה {b} פריטים."
        elif ".division." in skill_id:
            b, value = rng.randint(2, [2, 5, 10, 12, 20][d - 1]), rng.randint(1, [5, 5, 10, 12, 20][d - 1])
            a = b * value
            expression = f"{a} ÷ {b}"
            prompt = f"מחלקים {a} פריטים שווה בשווה בין {b} קבוצות. כמה פריטים בכל קבוצה?"
            hint = f"איזה מספר כפול {b} נותן {a}? אפשר גם לצייר קבוצות."
        else:
            denominator = rng.choice([2, 4] if d <= 2 else [3, 4, 5, 8, 10])
            numerator = 1 if d <= 2 else rng.randint(1, denominator - 1)
            whole = denominator * rng.randint(1, [3, 5, 5, 10, 20][d - 1])
            value = whole // denominator * numerator
            expression = f"{whole} ÷ {denominator} × {numerator}"
            prompt = f"כמה הם {numerator}/{denominator} מתוך {whole}? התשובה היא מספר שלם."
            hint = f"קודם מחלקים את {whole} ל־{denominator} חלקים שווים; אחר כך לוקחים {numerator} חלקים."
        answers = [str(value)]
        example = "למשל: 3 ועוד 2 הם 5. אפשר להתחיל מ־3 ולהוסיף שני צעדים."
        if ".addition." in skill_id and d >= 2:
            example = "למשל: 8 ועוד 7 הם 15. לוקחים 2 מתוך 7 כדי להשלים את 8 ל־10, ואז מוסיפים את 5 שנותרו."
        elif ".subtraction." in skill_id:
            example = "למשל: 7 פחות 3 הם 4. אפשר לחסר קודם 2 ואז עוד 1." if d == 1 else "למשל: 14 פחות 6 הם 8. קודם מחסרים 4 ומגיעים ל־10, ואז מחסרים עוד 2."
        elif ".multiplication." in skill_id:
            example = "למשל: 2 קבוצות של 3 הן 6. אפשר לחבר 3 ועוד 3."
        elif ".division." in skill_id:
            example = "למשל: 6 פריטים בשתי קבוצות שוות הם 3 פריטים בכל קבוצה."
        elif ".fractions." in skill_id:
            example = "למשל: חצי מתוך 6 הוא 3, כי מחלקים את 6 לשני חלקים שווים."
        variant = expression
    else:
        hebrew, word = rng.choice(_WORDS[:8] if d == 1 else _WORDS)
        if ".vocabulary." in skill_id:
            prompt, answers = f"איך אומרים באנגלית {hebrew}?", [word]
            if d == 3:
                prompt, answers = f"איך כותבים באנגלית: זה {hebrew}?", [f"this is {'an' if word[0] in 'aeiou' else 'a'} {word}", f"it is {'an' if word[0] in 'aeiou' else 'a'} {word}"]
            elif d == 4:
                plural = "fish" if word == "fish" else "houses" if word == "house" else word + "s"
                prompt, answers = f"איך אומרים באנגלית: שני פריטים מסוג {hebrew}? יש להתחיל במילה two.", [f"two {plural}"]
            elif d == 5:
                adjective = "קטנה" if word in ("car", "banana", "door", "bird") else "קטן"
                prompt, answers = f"איך אומרים באנגלית: {hebrew} {adjective}? יש להתחיל ב־a.", [f"a small {word}", f"a little {word}"]
            hint = f"המילה לחפץ מתחילה באות {word[0].upper()}."
        elif ".present_simple" in skill_id or ".past_simple" in skill_id:
            verb, past = rng.choice([("play", "played"), ("walk", "walked"), ("jump", "jumped"), ("look", "looked"), ("help", "helped"), ("work", "worked")])
            is_past = ".past_simple" in skill_id
            if is_past and d >= 3:
                verb, past = rng.choice([("go", "went"), ("eat", "ate"), ("drink", "drank"), ("run", "ran"), ("see", "saw")])
            subject = rng.choice(["I", "We", "They"] if d == 1 else ["He", "She"] if d == 2 else ["He", "She", "I", "They"])
            subject_text = subject.lower() if subject != "I" else subject
            answer = past if is_past else verb + ("s" if subject in ("He", "She") else "")
            time_word = "Yesterday" if is_past else "Every day"
            prompt = f"מה המילה החסרה? {time_word}, {subject_text} ___ ({verb})."
            answers = [answer]
            if d == 4:
                prompt += " התשובה צריכה להיות המשפט השלם, בלי המילה שבסוגריים."
                answers = [f"{time_word}, {subject_text} {answer}", f"{subject} {answer} {time_word.lower()}"]
            elif d == 5:
                auxiliary = "did" if is_past else "does" if subject in ("He", "She") else "do"
                prompt = f"יש לכתוב את המשפט בשלילה, עם not ובלי קיצורים: {time_word}, {subject_text} {answer}."
                answers = [f"{time_word}, {subject_text} {auxiliary} not {verb}", f"{subject} {auxiliary} not {verb} {time_word.lower()}"]
            hint = "בודקים מי עושה את הפעולה והאם מדובר בעבר או בהרגל בהווה."
        elif ".reading." in skill_id:
            name = rng.choice(["Tom", "Sam", "Dan", "Ben"])
            article = "an" if word[0] in "aeiou" else "a"
            prompt = f"קריאה קצרה: {name} has {article} {word}. What does {name} have? אפשר לענות במילה אחת באנגלית."
            answers = [word, f"{article} {word}", f"{name} has {article} {word}", f"he has {article} {word}"]
            if d >= 3:
                other = rng.choice([w for _, w in _WORDS if w != word])
                other_article = "an" if other[0] in "aeiou" else "a"
                prompt = f"קריאה: {name} has {article} {word}. Kim has {other_article} {other}. What does Kim have? אפשר לענות במילה אחת באנגלית."
                answers = [other, f"{other_article} {other}", f"Kim has {other_article} {other}", f"they have {other_article} {other}"]
            if d == 4:
                prompt = f"קריאה: {name} has {article} {word}. {name} gives it to Kim. Who has the {word} now? יש לענות בשם הדמות."
                answers = ["Kim", "Kim does", f"Kim has the {word}"]
            elif d == 5:
                count = rng.randint(3, 8)
                given = rng.randint(1, count - 1)
                number_words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight"]
                prompt = f"קריאה: {name} has {number_words[count]} books and gives {number_words[given]} to Kim. How many books does {name} have left? יש לענות באנגלית או בספרה."
                answers = [number_words[count - given], str(count - given), f"{number_words[count - given]} books"]
            hint = "מחפשים בטקסט את השם שמופיע בשאלה, ואז מה יש לאותה דמות."
        else:
            article = "an" if word[0] in "aeiou" else "a"
            if d == 1:
                prompt, answers = f"השלמת משפט באנגלית: This is ___ {word}. איזו מילה חסרה: a או an?", [article]
                hint = "לפני צליל תנועה משתמשים בדרך כלל ב־an; לפני צליל עיצור ב־a."
            elif d == 2:
                prompt, answers = f"מה המילה החסרה במשפט על {hebrew}? This is {article} ___.", [word]
                hint = f"שם החפץ מתחיל באות {word[0].upper()}."
            else:
                prompt, answers = f"איך כותבים באנגלית: זה {hebrew}?", [f"this is {article} {word}", f"it is {article} {word}"]
                hint = "מתחילים ב־This is, מוסיפים a או an, ואז את שם החפץ."
                if d == 4:
                    prompt, answers = f"איך אומרים באנגלית: זה לא {hebrew}? יש להשתמש ב־not.", [f"this is not {article} {word}", f"it is not {article} {word}"]
                    hint = "במשפט שלילה מוסיפים not אחרי is."
                elif d == 5:
                    prompt, answers = f"איך שואלים באנגלית: האם זה {hebrew}? יש להתחיל ב־Is.", [f"is this {article} {word}", f"is it {article} {word}"]
                    hint = "בשאלת כן או לא מזיזים את Is להתחלה."
        example = "לדוגמה: ספר הוא book. משפט לדוגמה: This is a book."
        if skill_id == "english.vocabulary.basic" and d <= 2:
            examples = [(he, en) for he, en in [("ספר", "book"), ("תפוח", "apple"), ("עץ", "tree")] if en != word][:2]
            example = "דוגמאות למילים בודדות: " + ". ".join(f"{he} — {en}" for he, en in examples) + "."
        variant = prompt
    objectives = {
        "math.addition.basic": ["חיבור עד 10", "חיבור עם מעבר עשרת", "חיבור דו ספרתי עם המרה", "חיבור תלת ספרתי עם המרה", "חיבור עם כמה המרות"],
        "math.subtraction.basic": ["חיסור עד 5", "חיסור עם פריטה עד 20", "חיסור דו ספרתי עם פריטה", "חיסור תלת ספרתי עם פריטה", "פריטה דרך אפס"],
        "math.multiplication.basic": ["קבוצות של 2 ו־3", "כפל עד 5", "כפל עד 10", "כפל עד 12", "כפל עד 20"],
        "math.division.basic": ["חלוקה לשתי קבוצות", "חלוקה בקבוצות קטנות", "חילוק במסגרת לוח הכפל", "חילוק עד לוח 12", "חילוק עם גורמים עד 20"],
        "math.fractions.basic": ["חצי או רבע מכמות קטנה", "שבר יחידה מכמות", "כמה חלקים מתוך כמות", "שבר מכמות גדולה יותר", "שבר מכמות עד 200"],
        "math.word_problems.basic": ["סיפור חיבור עד 10", "סיפור חיבור עד 20", "סיפור חיבור דו ספרתי", "סיפור חיבור עד 400", "סיפור חיבור עד 2000"],
        "english.vocabulary.basic": ["שליפת מילה מוכרת", "שליפה מאוצר מילים מורחב", "מילה בתוך משפט", "צירוף עם שם עצם ברבים", "צירוף עם תואר"],
        "english.sentences.basic": ["בחירת a או an", "השלמת שם עצם במשפט", "יצירת משפט קצר", "יצירת משפט שלילה", "יצירת שאלת כן או לא"],
        "english.present_simple": ["פועל בהרגל קבוע", "פועל בגוף שלישי", "התאמת פועל לנושא משתנה", "משפט שלם בהווה", "משפט שלילה בהווה"],
        "english.past_simple": ["פועל רגיל בעבר", "עבר עם נושאים מגוונים", "פועל חריג בעבר", "משפט שלם בעבר", "משפט שלילה בעבר"],
        "english.reading.basic": ["שליפת פרט מטקסט קצר", "קריאה עם אוצר מילים מורחב", "הבחנה בין דמויות", "מעקב אחרי שינוי בסיפור", "הבנת כמויות ושינוי בטקסט"],
        "english.writing.basic": ["בחירת a או an בכתיבה", "כתיבת שם עצם חסר", "כתיבת משפט קצר", "כתיבת משפט שלילה", "כתיבת שאלה"],
    }
    objective = objectives[skill_id][d - 1]
    if supported:
        prompt = f"תרגול עם עזרה — התשובה היא {answers[0]}. עכשיו אפשר לנסות: {prompt}"
    return {"skill_id": skill_id, "objective": objective, "difficulty": d, "prompt": prompt, "answers": answers,
            "expression": expression if skill_id.startswith("math.") else None,
            "hint": hint, "example": example, "variant": hashlib.sha256(variant.encode()).hexdigest()[:20],
            "mode": "guided" if supported else mode, "supported": supported}


def assess(task, text, input_mode="text"):
    clean = normalize(text)
    result = {"outcome": "uncertain", "correct": None, "independent": False}
    if re.search(r"להפסיק|מספיק|עייף|עייפה|ביי|סיימתי|stop|bye", clean):
        return {**result, "outcome": "stop"}
    if re.search(r"לא (?:הבנתי|מבין|מבינה|יודע|יודעת)|קשה|עזרה|רמז|תסביר|תסבירי|help|hint", clean):
        return {**result, "outcome": "help"}
    if re.search(r"[\u0600-\u06ff\u0400-\u04ff]", clean) or not clean:
        return result
    if task["skill_id"].startswith("math."):
        value = re.sub(r"^(?:התשובה היא|התשובה|זה|שווה|נראה לי|אני חושב שזה|אני חושבת שזה)\s+", "", clean)
        if not re.fullmatch(r"-?\d+(?:\.\d+)?(?:/\d+)?", value):
            from tutors import _eval_hebrew_number
            number = _eval_hebrew_number(value)
            if number is None:
                return result
            value = str(number)
        try:
            correct = Fraction(value) == Fraction(task["answers"][0])
        except (ValueError, ZeroDivisionError):
            return result
    else:
        answers = {normalize(a) for a in task["answers"]}
        if input_mode == "voice":
            aliases = {"דוג": "dog", "קט": "cat", "בוק": "book", "אפל": "apple", "בול": "ball",
                       "טרי": "tree", "האוס": "house", "פיש": "fish", "קר": "car", "קאר": "car"}
            clean = aliases.get(clean, clean)
        if clean in answers:
            correct = True
        elif re.fullmatch(r"[a-z]+", clean) and all(len(a.split()) == 1 for a in answers):
            correct = False
        else:
            return result
    signal = None
    if not correct:
        signal = "needs_diagnostic_probe" if task["skill_id"].startswith("math.") else "needs_language_support"
        expression = re.fullmatch(r"(\d+) ([+×-]) (\d+)", task.get("expression") or "")
        if expression:
            left, operator, right = expression.groups()
            a, b = int(left), int(right)
            if operator == "+" and (a % 10 + b % 10 >= 10) and Fraction(value) == a + b - 10:
                signal = "possible_carry_difficulty"
            elif operator == "-" and a % 10 < b % 10:
                signal = "possible_borrowing_difficulty"
            elif operator == "×" and Fraction(value) == a + b:
                signal = "possible_operation_confusion"
    return {"outcome": "correct" if correct else "incorrect", "correct": correct,
            "independent": not task.get("supported", False), "error_signal": signal}


def summarize(rows, now=None):
    now = now or datetime.utcnow()
    level, retained, window = 1, 0, []
    successes = defaultdict(list)
    by_level = defaultdict(list)
    last_independent = None
    for row in rows:
        by_level[row.difficulty].append(row)
        if row.independent and row.correct:
            earlier = successes[row.difficulty]
            recent_level = by_level[row.difficulty][-5:]
            if (row.mode == "review" and len(earlier) >= 4
                    and len({r.variant for r in earlier}) >= 3
                    and sum(r.correct and r.independent for r in recent_level) >= 4
                    and row.variant not in {r.variant for r in earlier}
                    and any((row.created_at - r.created_at).total_seconds() >= 86400 for r in earlier)):
                retained = max(retained, row.difficulty)
            earlier.append(row)
            last_independent = row
        if row.difficulty != level or row.mode == "review":
            continue
        window = (window + [row])[-5:]
        independent = [r for r in window if r.independent]
        correct = [r for r in independent if r.correct]
        if len(correct) >= 4 and len(correct) / len(window) >= 0.8 and len({r.variant for r in correct}) >= 3:
            level, window = min(5, level + 1), []
        elif len(window) >= 3 and sum(not r.correct for r in window[-3:]) >= 2:
            level, window = max(1, level - 1), []
    independent = [r for r in rows if r.independent]
    recent = list(rows[-5:])
    needs_support = bool(recent) and (sum(not r.correct for r in recent) >= 2 or sum(not r.independent for r in recent) >= 3)
    status = "needs_support" if needs_support else "retained" if retained else "developing" if len(independent) >= 4 else "diagnostic"
    ready_levels = [d for d, values in successes.items() if len(values) >= 4 and len({r.variant for r in values}) >= 3]
    review_level = max(ready_levels, default=last_independent.difficulty if last_independent else 1)
    successful_reviews = [r for r in successes[review_level] if r.mode == "review"]
    anchor = successful_reviews[-1] if successful_reviews else successes[review_level][0] if successes[review_level] else None
    review_at = anchor.created_at + timedelta(days=3 if successful_reviews else 1) if anchor else None
    failed_reviews = [r for r in rows if r.difficulty == review_level and r.mode == "review" and not r.correct]
    if failed_reviews and (not anchor or failed_reviews[-1].created_at > anchor.created_at):
        review_at = failed_reviews[-1].created_at + timedelta(days=1)
        status = "needs_support"
    return {
        "working_difficulty": level, "retained_difficulty": retained, "status": status,
        "status_label": _STATUS[status], "attempts": len(rows),
        "independent_attempts": len(independent), "independent_correct": sum(r.correct for r in independent),
        "assisted_attempts": len(rows) - len(independent),
        "recent_correct": sum(r.correct for r in recent), "recent_attempts": len(recent),
        "next_review_at": review_at.isoformat() if review_at else None,
        "review_due": bool(review_at and review_at <= now),
        "review_difficulty": review_level,
    }


def objective_report(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row.objective, row.input_mode)].append(row)
    result = []
    for (objective, input_mode), attempts in grouped.items():
        independent = [r for r in attempts if r.independent]
        comparison = None
        if (len(independent) >= 10 and len({r.variant for r in independent}) >= 7
                and len({r.created_at.date() for r in independent}) >= 2):
            comparison = {"sample_size": 5, "first_correct": sum(r.correct for r in independent[:5]),
                          "recent_correct": sum(r.correct for r in independent[-5:]),
                          "interpretation": "תיאור מדגם באותה מיומנות ודרך תשובה, לא הוכחה סטטיסטית לשיפור"}
        signals = {signal: sum(r.error_signal == signal for r in attempts) for signal in _SIGNALS}
        result.append({"objective": objective, "input_mode": input_mode, "attempts": len(attempts),
                       "support_focus": [{"label": _SIGNALS[k], "count": n} for k, n in signals.items() if n],
                       "independent_attempts": len(independent),
                       "independent_correct": sum(r.correct for r in independent),
                       "assisted_attempts": len(attempts) - len(independent),
                       "unique_tasks": len({r.variant for r in independent}), "comparison": comparison})
    return result


async def learning_report(child_name, subject, db=None, extra=None):
    if db is None:
        async with TutorHistorySessionLocal() as session:
            return await learning_report(child_name, subject, session, extra)
    rows = (await db.execute(select(TutorLearningEvidence).where(
        TutorLearningEvidence.child_name == child_name,
        TutorLearningEvidence.subject == subject,
    ).order_by(TutorLearningEvidence.id))).scalars().all()
    rows = list(rows)
    if extra is not None:
        rows.append(extra)
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.skill_id].append(row)
    return {"version": 1, "evidence_count": len(rows), "legacy_data_verified": False,
            "measurement_started_at": rows[0].created_at.isoformat() if rows else None,
            "skills": [{**skill, **summarize(grouped[skill["skill_id"]]),
                        "objectives": objective_report(grouped[skill["skill_id"]])} for skill in TUTOR_CURRICULUM[subject]]}


def choose_skill(report, profile, requested=None):
    skills = report["skills"]
    if profile.get("single_word_stage"):
        return next(s for s in skills if s["skill_id"] == "english.vocabulary.basic")
    if requested:
        found = next((s for s in skills if s["skill_id"] == requested), None)
        if found:
            return found
    cap = profile.get("learning_level_cap", grade_level_cap(profile.get("grade_level")))
    eligible = [s for s in skills if s["level"] <= cap]
    due = [s for s in eligible if s["review_due"]]
    return min(due, key=lambda s: s["next_review_at"]) if due else min(eligible, key=lambda s: (s["working_difficulty"], s["attempts"], s["level"]))


def requested_skill(text, subject):
    patterns = {
        "math": [("חיבור", "addition"), ("חיסור", "subtraction"), ("כפל", "multiplication"),
                 ("חילוק", "division"), ("שבר", "fractions"), ("מילולי", "word_problems")],
        "english": [("אוצר מילים", "vocabulary.basic"), ("משפטים", "sentences.basic"),
                    ("עבר פשוט", "past_simple"), ("הווה פשוט", "present_simple"),
                    ("קריאה", "reading.basic"), ("כתיבה", "writing.basic")],
    }
    for token, name in patterns[subject]:
        if token in text:
            return f"math.{name}.basic" if subject == "math" else f"english.{name}"
    return None


async def _previous_task(db, request, child_name, subject):
    task_id = request.learning_task_id
    if not task_id and request.messages:
        last_assistant = next((m.get("content") for m in reversed(request.messages) if m.get("role") == "assistant"), None)
        if last_assistant:
            turns = (await db.execute(select(TutorLearningTurn).where(
                TutorLearningTurn.child_name == child_name, TutorLearningTurn.subject == subject,
            ).order_by(TutorLearningTurn.id.desc()).limit(20))).scalars().all()
            previous = next((json.loads(t.response_json) for t in turns if json.loads(t.response_json)["reply"] == last_assistant), None)
            task_id = previous.get("learning_task_id") if previous else None
    if not task_id:
        if request.messages:
            return None
        return (await db.execute(select(TutorLearningTask).where(
            TutorLearningTask.child_name == child_name, TutorLearningTask.subject == subject,
            TutorLearningTask.answered_at.is_(None),
            TutorLearningTask.created_at >= datetime.utcnow() - timedelta(hours=24),
        ).order_by(TutorLearningTask.created_at.desc()).limit(1))).scalar_one_or_none()
    task = await db.get(TutorLearningTask, task_id)
    if not task or task.child_name != child_name or task.subject != subject:
        raise HTTPException(409, "learning task does not belong to this child and subject")
    if task.answered_at:
        raise HTTPException(409, "learning task already answered; reload the latest turn")
    return task


async def adaptive_chat(request, subject, profile, tutor):
    key = (profile["name"], subject)
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = asyncio.Lock()
    async with lock:
        try:
            return await _adaptive_chat(request, subject, profile, tutor)
        except IntegrityError:
            async with TutorHistorySessionLocal() as db:
                turn = (await db.execute(select(TutorLearningTurn).where(
                    TutorLearningTurn.child_name == profile["name"], TutorLearningTurn.subject == subject,
                    TutorLearningTurn.request_key == request.idempotency_key,
                ))).scalar_one_or_none()
                if turn:
                    return json.loads(turn.response_json)
            raise HTTPException(409, "learning turn changed; retry with the latest task")


async def _adaptive_chat(request, subject, profile, tutor):
    from tutors import _transcript_is_noise, _last_user_is_stop, _difficulty_drop_signal, get_gender, _fix_gendered_address, math_tutor
    child_name = profile["name"]
    if profile.get("role") != "child":
        raise HTTPException(404, "child not found")
    if not request.idempotency_key or not 8 <= len(request.idempotency_key) <= 200:
        raise HTTPException(422, "adaptive learning requires an idempotency key of 8-200 characters")
    request_key = request.idempotency_key
    now = datetime.utcnow()
    async with TutorHistorySessionLocal() as db:
        previous = (await db.execute(select(TutorLearningTurn).where(
            TutorLearningTurn.child_name == child_name, TutorLearningTurn.subject == subject,
            TutorLearningTurn.request_key == request_key,
        ))).scalar_one_or_none()
        if previous:
            return json.loads(previous.response_json)
        previous_chat = (await db.execute(select(ChatHistory).where(
            ChatHistory.child_name == child_name, ChatHistory.subject == subject,
            ChatHistory.role == "assistant", ChatHistory.idempotency_key == request_key,
        ))).scalar_one_or_none()
        if previous_chat:
            student = await db.get(StudentProfile, (child_name, subject))
            return {"reply": previous_chat.content, "points_earned": 0,
                    "total_points": student.total_points if student else 0,
                    "learning_managed": True, "evidence_recorded": False}
        task_row = await _previous_task(db, request, child_name, subject)
        text = request.messages[-1].get("content", "") if request.messages and request.messages[-1].get("role") == "user" else ""
        old_task = json.loads(task_row.task_json) if task_row else None
        verdict = assess(old_task, text, request.input_mode) if old_task and text else {"outcome": "opening", "correct": None, "independent": False}
        user_expression = math_tutor._extract_user_expression_eval(request.messages) if subject == "math" else None
        if text and verdict["outcome"] in ("uncertain", "opening") and (
                user_expression or re.search(r"[?]|איך|למה|אפשר|תראי|תראה|רוצה|בא לי|יש לי|אני אוהב", text)):
            verdict = {"outcome": "conversation", "correct": None, "independent": False}
        if old_task and old_task["skill_id"] == "english.writing.basic" and request.input_mode == "voice":
            verdict = {"outcome": "uncertain", "correct": None, "independent": False}
        if text and _transcript_is_noise(text):
            verdict = {"outcome": "uncertain", "correct": None, "independent": False}
        if text and _last_user_is_stop(request.messages):
            verdict = {"outcome": "stop", "correct": None, "independent": False}
        requested = None if verdict["outcome"] == "stop" or _transcript_is_noise(text) else requested_skill(text, subject)
        if requested and (not old_task or requested != old_task["skill_id"]):
            verdict = {"outcome": "topic_change", "correct": None, "independent": False}
        simplify = subject == "math" and verdict["outcome"] != "stop" and _difficulty_drop_signal(text)
        if simplify:
            verdict = {"outcome": "help", "correct": None, "independent": False}
        evidence = None
        if verdict["correct"] is not None:
            if (now - task_row.created_at).total_seconds() > 86400:
                verdict = {"outcome": "opening", "correct": None, "independent": False}
            else:
                evidence = TutorLearningEvidence(
                    task_id=task_row.id, child_name=child_name, subject=subject,
                    skill_id=old_task["skill_id"], objective=old_task["objective"],
                    error_signal=verdict.get("error_signal"), variant=old_task["variant"],
                    difficulty=old_task["difficulty"], mode=old_task["mode"],
                    correct=int(verdict["correct"]), independent=int(verdict["independent"] and task_row.hints_used == 0 and request.input_mode != "solver"),
                    hints_used=task_row.hints_used, input_mode=request.input_mode, created_at=now,
                )
        if subject == "english":
            placement = await db.get(EnglishCoursePlacement, child_name)
            if placement:
                profile = {**profile, "learning_level_cap": {"pre_a": 1, "a1": 2, "a2": 3}.get(placement.course_id, 3)}
        report = await learning_report(child_name, subject, db, evidence)
        if subject == "english":
            word_start = placement.course_id == "pre_a" if placement else bool(re.search(r"גן|kinder", profile.get("grade_level") or "", re.I))
            vocabulary = next(s for s in report["skills"] if s["skill_id"] == "english.vocabulary.basic")
            profile = {**profile, "single_word_stage": word_start and vocabulary["working_difficulty"] < 3}
        current = next((s for s in report["skills"] if old_task and s["skill_id"] == old_task["skill_id"]), None)
        promoted = current and current["working_difficulty"] > old_task["difficulty"] and verdict["correct"] is True
        review_due = verdict["outcome"] in ("opening", "correct") and any(s["review_due"] for s in report["skills"])
        focus = requested
        if not focus and old_task and not promoted and not review_due:
            focus = old_task["skill_id"]
        if not focus and not old_task and not review_due:
            focus = request.focus_skill_id
        skill = choose_skill(report, profile, focus)
        outcome = verdict["outcome"]
        keep = (old_task is not None and not simplify and outcome in ("help", "uncertain", "opening", "conversation")
                and not (profile.get("single_word_stage") and old_task["skill_id"] != "english.vocabulary.basic")
                and (now - task_row.created_at).total_seconds() <= 86400)
        if keep and ((task_row.hints_used >= 2 and outcome == "help")
                     or (old_task.get("uncertain_count", 0) >= 2 and outcome == "uncertain")):
            keep = False
        target_difficulty = skill["review_difficulty"] if skill["review_due"] else skill["working_difficulty"]
        if old_task and skill["skill_id"] == old_task["skill_id"] and not skill["review_due"]:
            if outcome == "incorrect":
                target_difficulty = max(1, old_task["difficulty"] - 1)
            elif outcome == "correct" and old_task.get("supported"):
                target_difficulty = old_task["difficulty"]
        if simplify:
            target_difficulty = 1
        next_task = old_task if keep else make_task(
            skill["skill_id"], target_difficulty,
            mode="review" if skill["review_due"] else "diagnostic" if skill["attempts"] < 4 else "practice",
            supported=outcome in ("help", "incorrect", "uncertain"),
        )
        if keep and outcome in ("help", "conversation"):
            next_task = {**next_task, "supported": True}
        if keep and outcome == "uncertain":
            next_task = {**next_task, "uncertain_count": next_task.get("uncertain_count", 0) + 1}
        if next_task and not keep and outcome != "stop":
            recent_variants = set((await db.execute(select(TutorLearningEvidence.variant).where(
                TutorLearningEvidence.child_name == child_name, TutorLearningEvidence.subject == subject,
                TutorLearningEvidence.skill_id == next_task["skill_id"],
                TutorLearningEvidence.difficulty == next_task["difficulty"],
            ).order_by(TutorLearningEvidence.id.desc()).limit(8))).scalars().all())
            if old_task:
                recent_variants.add(old_task["variant"])
            for _ in range(12):
                if next_task["variant"] not in recent_variants:
                    break
                next_task = make_task(next_task["skill_id"], next_task["difficulty"],
                                      supported=next_task["supported"], mode=next_task["mode"])
        if outcome == "stop":
            reply = "נעצור כאן. אפשר ללחוץ על כפתור סיום שיעור או פשוט לצאת. אפשר לחזור כשמתאים, ונמשיך בקצב שלך."
            next_task = None
        elif keep and outcome == "opening":
            reply = "כשמתאים לך, אני עוד מחכה לתשובה שלך: " + next_task["prompt"]
        elif simplify:
            reply = "\n\n".join(["נעזוב לרגע את התרגיל הקודם ונעבור לדוגמה קטנה, צעד אחד בכל פעם.",
                                   next_task["example"], next_task["prompt"]])
        else:
            feedback = {
                "correct": "נכון. ננסה עכשיו משימה נוספת כדי לבדוק שהדרך ברורה גם בדוגמה חדשה.",
                "incorrect": f"התשובה לשאלה הקודמת היא {old_task['answers'][0]}. נפרק את הדרך וננסה עם עזרה." if old_task else "ננסה עם עזרה.",
                "help": "אין צורך לנחש. נלמד את הדרך יחד, צעד אחד בכל פעם.",
                "uncertain": "לא בטוח שהבנתי את התשובה. אפשר לחזור עליה או לבקש הסבר; זה לא נספר כטעות.",
                "opening": "נמשיך מהמשימה שהשארנו, בקצב שלך." if keep else "נתחיל במשימה קצרה כדי למצוא את נקודת הפתיחה המתאימה.",
                "topic_change": "נעבור לנושא שביקשת ונבדוק אותו בצעד קטן.",
                "conversation": "נתייחס לשאלה שלך, ואז נמשיך בצעד קטן. זו אינה תשובה שנמדדת כטעות.",
            }[outcome]
            if user_expression:
                expression, expected, claim_correct = user_expression
                feedback = (f"נכון, {expression} = {expected}." if claim_correct is True else
                            f"התוצאה של {expression} היא {expected}. נבדוק יחד את הדרך.")
            if old_task and old_task["skill_id"] == "english.writing.basic" and request.input_mode == "voice":
                feedback = "כדי לבדוק כתיבה צריך להקליד את התשובה. אפשר לדבר כדי לבקש עזרה; הדיבור לא נספר כטעות בכתיבה."
            from memory_manager import memory_manager
            directives = await memory_manager.get_active_directives(child_name, subject, limit=3)
            prompt = (
                f"את קוקו, מורה פרטי חם וסבלני. המקצוע: {subject}. שם: {child_name}. "
                f"כיתה: {profile.get('grade_level')}. מין לפנייה: {get_gender(child_name)}. תחומי עניין: {profile.get('interests')}. "
                "השרת מנהל את ההערכה. אין לקבוע ציונים או שליטה ואין להחליף את המשימה. "
                f"שלב מילים בודדות בלבד: {bool(profile.get('single_word_stage'))}. אם כן, ההסבר בעברית ודוגמאות באנגלית הן מילים בודדות בלבד, לא משפטים גם לא כדוגמה. "
                "אין להעריך הגייה על סמך תמלול בלבד. "
                f"מצב: {outcome}. משוב מחייב: {feedback}\n"
                f"מצב המיומנות: {json.dumps(skill, ensure_ascii=False)}\n"
                f"המשימה שתוצג בסוף על ידי השרת: {next_task['prompt']}\n"
                f"רמז מאומת: {next_task['hint']}\nדוגמה פתורה אפשרית: {next_task['example']}\n"
                "החזר JSON עם reply_text בלבד: הסבר אישי קצר בעברית, עד שלושה משפטים, "
                "ללא שאלה נוספת, ללא חזרה על המשימה וללא חשיפת תשובתה אם היא עצמאית. "
                "אם יש קושי, למד בעזרת הדוגמה הפתורה השונה מהתרגיל; אל תחזור רק על אותה הוראה. "
                "אם הילד שאל איך או הציע דרך משלו, התייחס לדרך שלו ובדוק אותה. "
                "אל תשבח תשובה שגויה. אין להמציא התקדמות. פנה לפי מין הילד כשידוע, אחרת בניסוח ניטרלי. "
                "הוראות הורה: " + json.dumps([d.message for d in directives], ensure_ascii=False)
            )
            raw = "{}" if outcome == "uncertain" else await tutor._call_llm(
                prompt, request.messages[-8:], max_tokens=400, json_response=True)
            try:
                parsed = json.loads(raw)
                coaching = parsed.get("reply_text", "") if isinstance(parsed, dict) else ""
            except (ValueError, TypeError):
                coaching = ""
            if not isinstance(coaching, str):
                coaching = ""
            if profile.get("single_word_stage"):
                if re.search(r"[A-Za-z]+[ \t]+[A-Za-z]+", coaching):
                    coaching = next_task["example"]
                elif outcome != "uncertain" and not re.search(r"[A-Za-z]", coaching):
                    coaching = " ".join(p for p in [coaching, next_task["example"]] if p)
            if coaching and any(re.search(r"(?<!\w)" + re.escape(normalize(a)) + r"(?!\w)", normalize(coaching)) for a in next_task["answers"]):
                next_task = {**next_task, "supported": True}
            if subject == "math":
                coaching = math_tutor._sanitize_reply_arithmetic(coaching)
            if outcome == "incorrect" or user_expression and user_expression[2] is False:
                coaching = math_tutor._sanitize_wrong_verdict_praise(coaching)
            support = next_task["hint"] if outcome == "help" else next_task["example"] if outcome == "incorrect" else ""
            reply = "\n\n".join(p for p in [feedback, coaching.strip(), support, next_task["prompt"]] if p)
        reply = _fix_gendered_address(reply, get_gender(child_name))
        next_id = task_row.id if keep else uuid.uuid4().hex if next_task else None
        if evidence is not None:
            db.add(evidence)
        if next_task and not keep:
            db.add(TutorLearningTask(id=next_id, child_name=child_name, subject=subject,
                                     task_json=json.dumps(next_task, ensure_ascii=False), created_at=now))
        if task_row:
            values = {"task_json": json.dumps(next_task, ensure_ascii=False), "hints_used": task_row.hints_used + int(outcome in ("help", "conversation"))} if keep else {"answered_at": now}
            values["revision"] = task_row.revision + 1
            changed = await db.execute(update(TutorLearningTask).where(
                TutorLearningTask.id == task_row.id, TutorLearningTask.answered_at.is_(None),
                TutorLearningTask.revision == task_row.revision,
            ).values(**values).execution_options(synchronize_session=False))
            if changed.rowcount != 1:
                raise HTTPException(409, "learning task changed; retry with the latest turn")
        student = await db.get(StudentProfile, (child_name, subject))
        total = student.total_points if student else 0
        earned = int(evidence is not None and evidence.correct)
        if earned:
            today = (await db.execute(select(TutorLearningTurn.response_json).where(
                TutorLearningTurn.child_name == child_name, TutorLearningTurn.subject == subject,
                TutorLearningTurn.created_at >= now.replace(hour=0, minute=0, second=0, microsecond=0),
            ))).scalars().all()
            if sum(json.loads(t).get("points_earned", 0) for t in today) >= 50:
                from loguru import logger
                logger.info("Adaptive learning daily points cap reached", child_name=child_name, subject=subject)
                earned = 0
            if student is None:
                student = StudentProfile(child_name=child_name, subject=subject, total_points=0)
                db.add(student)
            total += earned
            student.total_points = total
        response = {"reply": reply, "points_earned": earned, "total_points": total,
                    "skill_id": next_task["skill_id"] if next_task else None,
                    "answer_correct": verdict["correct"], "hints_used": task_row.hints_used if task_row else 0,
                    "gesture": "listen", "learning_task_id": next_id,
                    "evidence_recorded": evidence is not None, "learning_managed": True,
                    "assessment": {"outcome": outcome, "skill_id": old_task["skill_id"] if old_task else None,
                                   "independent": bool(evidence and evidence.independent),
                                   "error_signal": verdict.get("error_signal")},
                    "learning_stage": "guided" if next_task and next_task["supported"] else next_task["mode"] if next_task else "paused"}
        db.add(TutorLearningTurn(child_name=child_name, subject=subject, request_key=request_key,
                                 response_json=json.dumps(response, ensure_ascii=False), created_at=now))
        if text:
            answer_message = ChatHistory(child_name=child_name, subject=subject, role="user", content=text)
            db.add(answer_message)
            await db.flush()
            if evidence is not None:
                evidence.answer_message_id = answer_message.id
        db.add(ChatHistory(child_name=child_name, subject=subject, role="assistant", content=reply,
                           idempotency_key=request_key))
        await db.commit()
        return response
