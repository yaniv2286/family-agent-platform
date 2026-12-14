"""Arithmetic evidence for the child simulator's word-problem checks."""
import re

from tutors import _HEB_NUM_SEQ_RE, _HEB_NUM_WORD, _eval_hebrew_number


_ADDITION = re.compile(r"\b(?:ו?נוסף|ו?נוספה|ו?נוספו|ו?הצטרף|ו?הצטרפה|ו?הצטרפו|ועוד|פלוס)\b")
_TOTAL = re.compile(r"\bו?כמה\b[^?]*\b(?:ב?יחד|בסך הכו?ל)\s*\?$")
_TO_NUMBER = re.compile(rf"\bל(?=(?:{_HEB_NUM_WORD})\b)")


def spoken_sum_candidates(text: str) -> list[float]:
    """Require two spoken quantities, addition and a question about their total."""
    answers = []
    for question in re.findall(r"[^.!?\n]+\?", text):
        prompt = _TOTAL.search(question)
        if not prompt or re.search(r"\d", question):
            continue
        story = question[:prompt.start()]
        if not _ADDITION.search(story):
            continue
        # Separate the preposition in "לשלוש" without merging adjacent operands.
        story = _TO_NUMBER.sub("ל ", story)
        amounts = [_eval_hebrew_number(m.group()) for m in _HEB_NUM_SEQ_RE.finditer(story)]
        if len(amounts) == 2 and None not in amounts:
            answers.append(sum(amounts))
    return answers
