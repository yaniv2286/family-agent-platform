import pytest

from scripts.qa_math import spoken_sum_candidates


def test_translation_followed_by_a_spoken_addition_question():
    reply = "חתול באנגלית אומרים cat. עכשיו נוספה בובה אחת לבובה אחת — כמה בובות יש יחד?"
    assert spoken_sum_candidates(reply) == [2]


def test_spoken_sum_preserves_compound_numbers():
    assert spoken_sum_candidates("עשרים ואחת גולות ועוד שתי גולות, כמה יש בסך הכול?") == [23]
    assert spoken_sum_candidates("נוספו שתי בובות לשלוש בובות, כמה בובות יש יחד?") == [5]


@pytest.mark.parametrize("reply", [
    "חתול באנגלית אומרים cat. איך אומרים כלב באנגלית?",
    "חתול באנגלית אומרים cat. כמה מילים למדנו יחד?",
    "חתול באנגלית אומרים cat. נוספה בובה אחת, כמה בובות יש יחד?",
    "שתי בובות ושלושה כדורים, כמה חפצים יש יחד?",
    "נוספה בובה אחת לבובה אחת. איך אומרים בובה באנגלית?",
    "נוספו שתי בובות לשלוש בובות ועוד ארבע בובות, כמה יש יחד?",
])
def test_no_sum_without_two_operands_addition_and_a_total_question(reply):
    assert spoken_sum_candidates(reply) == []
