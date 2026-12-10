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
import base64
import io
import re

from loguru import logger

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_EXTRACTED_CHARS = 60_000         # beyond this the source is truncated
CONDENSE_THRESHOLD = 2_500           # longer texts get LLM-condensed
MAX_GUIDE_CHARS = 3_000              # per-file cap injected into prompts
MIN_MEANINGFUL_CHARS = 20            # below this we try LLM decoding
MAX_OCR_PAGES = 12                   # scanned-PDF pages sent to vision OCR
OCR_IMAGES_PER_CALL = 4              # images per vision request
MAX_EMBEDDED_IMAGES = 20             # images OCRed inside pptx/docx

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
_AUDIO_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".webm", ".mp4")
_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_EXT_LABELS = {
    ".pdf": "PDF",
    ".pptx": "PowerPoint",
    ".docx": "Word",
    ".txt": "טקסט",
    ".md": "טקסט",
    ".png": "תמונה",
    ".jpg": "תמונה",
    ".jpeg": "תמונה",
    ".webp": "תמונה",
    ".mp3": "שמע",
    ".m4a": "שמע",
    ".wav": "שמע",
    ".ogg": "שמע",
    ".webm": "שמע",
    ".mp4": "שמע",
}


def supported_extension(filename: str) -> bool:
    lower = (filename or "").lower()
    return any(lower.endswith(ext) for ext in _EXT_LABELS)


def extract_text(filename: str, data: bytes) -> str:
    """Extract plain text from an uploaded school file. Raises ValueError
    with a Hebrew user-facing message on unsupported/corrupt input.
    Image and audio files have no local text - they return "" so the
    caller falls through to LLM decoding (vision OCR / transcription)."""
    lower = (filename or "").lower()
    if lower.endswith((".txt", ".md")):
        return data.decode("utf-8", errors="replace")
    if lower.endswith(_IMAGE_EXTENSIONS + _AUDIO_EXTENSIONS):
        return ""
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


# ---------------------------------------------------------------------------
# LLM decoding layer - used when local extraction finds no usable text:
# scanned PDFs (vision OCR on rendered pages), plain images (vision OCR),
# audio clips (transcription), and image-only slides/docs (OCR of the
# embedded pictures). Same cost model as condensation: once per upload.
# ---------------------------------------------------------------------------

def _render_pdf_pages(data: bytes) -> list:
    """Render the first MAX_OCR_PAGES PDF pages to PNG bytes for vision OCR."""
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(data)
    pngs = []
    for index in range(min(len(pdf), MAX_OCR_PAGES)):
        bitmap = pdf[index].render(scale=2.0)
        buf = io.BytesIO()
        bitmap.to_pil().save(buf, format="PNG")
        pngs.append(buf.getvalue())
    pdf.close()
    return pngs


def _embedded_images(filename: str, data: bytes) -> list:
    """Pull embedded pictures out of a pptx/docx so they can be OCRed."""
    lower = filename.lower()
    blobs = []
    if lower.endswith(".pptx"):
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE
        prs = Presentation(io.BytesIO(data))
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    blobs.append(shape.image.blob)
                    if len(blobs) >= MAX_EMBEDDED_IMAGES:
                        return blobs
    elif lower.endswith(".docx"):
        import docx
        doc = docx.Document(io.BytesIO(data))
        for rel in doc.part.rels.values():
            if "image" in rel.reltype:
                blobs.append(rel.target_part.blob)
                if len(blobs) >= MAX_EMBEDDED_IMAGES:
                    break
    return blobs


async def _vision_ocr(images: list, mime: str = "image/png") -> str:
    """Send images to the tutor's LLM and get an exact transcription back."""
    if not images:
        return ""
    from tutors import BaseAgent  # late import: circular at module load
    system = (
        "אתה מנוע OCR מדויק. תמלל/י את כל הטקסט שמופיע בתמונות בדיוק כפי שהוא כתוב, "
        "בעברית ובאנגלית, כולל מספרים, תרגילים וטבלאות. שמור/י על סדר הקריאה בין התמונות "
        "והפרד/י בין עמודים בשורה ריקה. אל תוסיף/י הסברים, כותרות או תרגום - פלט הטקסט בלבד. "
        "אם אין טקסט קריא, החזר/י מחרוזת ריקה."
    )
    parts = []
    for start in range(0, len(images), OCR_IMAGES_PER_CALL):
        chunk = images[start:start + OCR_IMAGES_PER_CALL]
        content = [
            {"type": "text", "text": "תמלל את הטקסט בתמונות האלה."},
            *(
                {"type": "image_url", "image_url": {
                    "url": f"data:{mime};base64,{base64.b64encode(blob).decode()}"}}
                for blob in chunk
            ),
        ]
        page_text = await BaseAgent()._call_llm(
            system, [{"role": "user", "content": content}], max_tokens=1500)
        if page_text and page_text.strip():
            parts.append(page_text.strip())
    return "\n\n".join(parts)


async def extract_with_llm(filename: str, data: bytes, subject: str) -> str:
    """Decode material the deterministic extractor could not read.

    - audio -> gpt-transcribe/whisper (same pipeline as voice answers)
    - images / scanned PDFs -> vision OCR
    - pptx/docx with no text layer -> OCR of their embedded pictures
    Returns "" when there is nothing to decode. Raises ValueError with a
    Hebrew user-facing message when the LLM path itself fails."""
    lower = (filename or "").lower()
    try:
        if lower.endswith(_AUDIO_EXTENSIONS):
            from tutors import transcribe_audio  # late import
            text = await transcribe_audio(data, filename=filename, subject=subject)
            return text or ""
        if lower.endswith(_IMAGE_EXTENSIONS):
            ext = next(e for e in _IMAGE_EXTENSIONS if lower.endswith(e))
            return await _vision_ocr([data], mime=_IMAGE_MIME[ext])
        if lower.endswith(".pdf"):
            return await _vision_ocr(_render_pdf_pages(data), mime="image/png")
        if lower.endswith((".pptx", ".docx")):
            return await _vision_ocr(_embedded_images(filename, data), mime="image/png")
    except ValueError:
        raise
    except Exception:
        logger.exception("LLM material decoding failed", filename=filename)
        raise ValueError("לא הצלחתי לפענח את הקובץ כרגע - נסו שוב בעוד רגע")
    return ""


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
