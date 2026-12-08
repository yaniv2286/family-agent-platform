"""Study-material upload pipeline: extract text from school files (PDF,
PowerPoint, Word, plain text) and compress it into a focused study guide
Koko can teach from. Used for exam prep - a parent or child uploads the
handout, and the tutor teaches it as a structured lesson (explain, then
quiz), in both math and English.

Design rules:
- Extraction is deterministic and local; the only LLM call is the optional
  compression of long documents (once per upload, not per turn).
- The condensed guide - not the raw dump - is what enters the system
  prompt, so token cost per lesson stays flat.
"""
import io
import re

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_EXTRACTED_CHARS = 60_000         # beyond this the source is truncated
CONDENSE_THRESHOLD = 2_500           # longer texts get LLM-condensed
MAX_GUIDE_CHARS = 3_000              # per-file cap injected into prompts

_EXT_LABELS = {
    ".pdf": "PDF",
    ".pptx": "PowerPoint",
    ".docx": "Word",
    ".txt": "טקסט",
    ".md": "טקסט",
}


def supported_extension(filename: str) -> bool:
    lower = (filename or "").lower()
    return any(lower.endswith(ext) for ext in _EXT_LABELS)


def extract_text(filename: str, data: bytes) -> str:
    """Extract plain text from an uploaded school file. Raises ValueError
    with a Hebrew user-facing message on unsupported/corrupt input."""
    lower = (filename or "").lower()
    if lower.endswith((".txt", ".md")):
        return data.decode("utf-8", errors="replace")
    if lower.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            parts = [(page.extract_text() or "") for page in reader.pages]
        except Exception as exc:
            raise ValueError(f"לא הצלחתי לקרוא את קובץ ה-PDF ({exc})")
        return "\n".join(p for p in parts if p.strip())
    if lower.endswith(".pptx"):
        try:
            from pptx import Presentation
            prs = Presentation(io.BytesIO(data))
            parts = []
            for slide in prs.slides:
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        parts.append(shape.text_frame.text)
                    if shape.has_table:
                        for row in shape.table.rows:
                            parts.append(" | ".join(cell.text for cell in row.cells))
        except Exception as exc:
            raise ValueError(f"לא הצלחתי לקרוא את קובץ ה-PowerPoint ({exc})")
        return "\n".join(p for p in parts if p.strip())
    if lower.endswith(".docx"):
        try:
            import docx
            doc = docx.Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs]
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
        except Exception as exc:
            raise ValueError(f"לא הצלחתי לקרוא את קובץ ה-Word ({exc})")
        return "\n".join(p for p in parts if p.strip())
    raise ValueError("סוג קובץ לא נתמך - אפשר PDF, PowerPoint, Word או טקסט")


def clean_text(text: str) -> str:
    """Collapse whitespace runs and strip extraction noise."""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_EXTRACTED_CHARS]


async def condense_to_study_guide(text: str, filename: str, subject: str) -> str:
    """Compress a long document into a structured Hebrew study guide with a
    single LLM call. Short documents pass through as-is. The guide is what
    the tutor teaches from - ordered topics, key facts, examples - so the
    per-turn prompt stays compact even for a 30-page handout."""
    if len(text) <= CONDENSE_THRESHOLD:
        return text
    from tutors import BaseAgent  # late import: circular at module load
    subject_he = "חשבון" if subject == "math" else "אנגלית"
    system = (
        "אתה עורך פדגוגי. אתה מקבל טקסט גולמי שחולץ מקובץ לימוד של תלמיד בית ספר יסודי "
        f"(מקצוע: {subject_he}, שם הקובץ: {filename}). "
        "הפלט שלך הוא מדריך לימוד מובנה ותמציתי בעברית, שמורה פרטי ילמד ממנו את הילד/ה. "
        "מבנה הפלט: רשימת נושאים ממוספרת לפי הסדר בחומר; לכל נושא 1-3 משפטי ליבה עם העובדות/חוקים/מילים "
        "שחייבים לדעת, ודוגמה קצרה אם יש. אם מופיעות בחומר רשימות אוצר מילים (למשל אנגלית-עברית) - "
        "שמר/י אותן שלמות, אל תקצץ/י אותן. "
        "אל תוסיף/י הקדמות או הסברים מחוץ למדריך. אורך מקסימלי: 2200 תווים."
    )
    messages = [{"role": "user", "content": text[:MAX_EXTRACTED_CHARS]}]
    try:
        guide = await BaseAgent()._call_llm(system, messages, max_tokens=1500)
    except Exception:
        return text[:MAX_GUIDE_CHARS]  # never lose the material over an LLM hiccup
    guide = (guide or "").strip()
    return guide if guide else text[:MAX_GUIDE_CHARS]


def clamp_guide(guide: str) -> str:
    return guide[:MAX_GUIDE_CHARS]
