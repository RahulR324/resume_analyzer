from __future__ import annotations

from io import BytesIO
import re

from docx import Document
from docx.shared import Inches, Pt

SECTION_HEADING_RE = re.compile(
    r"^(SUMMARY|PROFESSIONAL SUMMARY|OBJECTIVE|PROFILE|EXPERIENCE|WORK EXPERIENCE|"
    r"PROFESSIONAL EXPERIENCE|SKILLS|TECHNICAL SKILLS|CORE COMPETENCIES|EDUCATION|"
    r"PROJECTS|CERTIFICATIONS|AWARDS|ACHIEVEMENTS|LANGUAGES)\s*:?$"
)


def build_resume_docx(text: str, title: str = "Rewritten Resume") -> bytes:
    """Render plain-text rewritten resume into a clean, ATS-friendly DOCX document."""
    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.65)
        section.bottom_margin = Inches(0.65)
        section.left_margin = Inches(0.75)
        section.right_margin = Inches(0.75)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)

    lines = [line.rstrip() for line in (text or "").splitlines()]
    first_non_empty = True

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if first_non_empty:
            first_non_empty = False
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(2)
            run = p.add_run(line)
            run.bold = True
            run.font.size = Pt(15)
            continue

        if SECTION_HEADING_RE.match(line):
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(10)
            p.paragraph_format.space_after = Pt(3)
            run = p.add_run(line.rstrip(":"))
            run.bold = True
            run.font.size = Pt(11.5)
            continue

        if re.match(r"^[-•*]\s+", line):
            bullet_text = re.sub(r"^[-•*]\s+", "", line).strip()
            p = doc.add_paragraph(style="List Bullet")
            p.paragraph_format.space_before = Pt(1)
            p.paragraph_format.space_after = Pt(2)
            p.add_run(bullet_text)
            continue

        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(3)
        p.add_run(line)

    if first_non_empty:
        doc.add_paragraph(title)

    buffer = BytesIO()
    doc.save(buffer)
    return buffer.getvalue()
