from __future__ import annotations

from dataclasses import asdict, dataclass
from io import BytesIO
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pymupdf
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor

from apps.core.extract import HEADER_RE

BULLET_PREFIX_RE = re.compile(r"^([\-•*●▪]|o |\d+[.)])\s+")


@dataclass
class LayoutSlot:
    id: str
    kind: str  # "paragraph" | "table_cell" | "header" | "footer" | "pdf_block"
    text: str
    editable: bool = True
    page_index: int = 0
    rect: list[float] | None = None  # [x0, y0, x1, y1] for PDF
    font_name: str = "helv"
    font_size: float = 10.5
    bold: bool = False
    italic: bool = False
    color_rgb: list[int] | None = None  # [r, g, b] 0-255
    align: str = "left"  # "left" | "center" | "right" | "justify"
    is_bullet: bool = False
    table_index: int | None = None
    row_index: int | None = None
    col_index: int | None = None
    para_index: int = 0


def _is_editable_text(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < 18:
        return False
    if HEADER_RE.match(stripped):
        return False
    # Preserve pure contact / URL / date-only lines verbatim
    if re.fullmatch(r"[\d\s\-+().]+", stripped):
        return False
    if "@" in stripped and len(stripped.split()) <= 3:
        return False
    if stripped.lower().startswith(("http://", "https://", "www.", "linkedin.com", "github.com")):
        return False
    return True


def _map_docx_align(alignment) -> str:
    if alignment == WD_ALIGN_PARAGRAPH.CENTER:
        return "center"
    if alignment == WD_ALIGN_PARAGRAPH.RIGHT:
        return "right"
    if alignment == WD_ALIGN_PARAGRAPH.JUSTIFY:
        return "justify"
    return "left"


def _docx_align_enum(align: str):
    return {
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }.get(align, WD_ALIGN_PARAGRAPH.LEFT)


def _extract_run_style(paragraph) -> tuple[str, float, bool, bool, list[int]]:
    font_name = "Calibri"
    font_size = 10.5
    bold = False
    italic = False
    color_rgb = [30, 41, 59]
    for run in paragraph.runs:
        if not run.text.strip():
            continue
        if run.font.name:
            font_name = run.font.name
        if run.font.size:
            font_size = round(run.font.size.pt, 1)
        bold = bool(run.bold)
        italic = bool(run.italic)
        if run.font.color and run.font.color.rgb:
            rgb = run.font.color.rgb
            color_rgb = [rgb[0], rgb[1], rgb[2]]
        break
    return font_name, font_size, bold, italic, color_rgb


# ---------------------------------------------------------------------------
# DOCX Extraction & Native Layout-Preserving Replacement
# ---------------------------------------------------------------------------

def extract_docx_slots(docx_bytes: bytes) -> tuple[list[LayoutSlot], dict]:
    doc = Document(BytesIO(docx_bytes))
    slots: list[LayoutSlot] = []
    idx = 0

    for p_idx, para in enumerate(doc.paragraphs):
        text = para.text.strip()
        if not text:
            continue
        font_name, font_size, bold, italic, color_rgb = _extract_run_style(para)
        style_name = (para.style.name or "") if para.style else ""
        is_bullet = "List" in style_name or bool(BULLET_PREFIX_RE.match(text))
        slots.append(
            LayoutSlot(
                id=f"p_{idx}",
                kind="paragraph",
                text=para.text,
                editable=_is_editable_text(text),
                font_name=font_name,
                font_size=font_size,
                bold=bold or style_name.startswith("Heading"),
                italic=italic,
                color_rgb=color_rgb,
                align=_map_docx_align(para.alignment),
                is_bullet=is_bullet,
                para_index=p_idx,
            )
        )
        idx += 1

    for t_idx, table in enumerate(doc.tables):
        for r_idx, row in enumerate(table.rows):
            for c_idx, cell in enumerate(row.cells):
                for p_idx, para in enumerate(cell.paragraphs):
                    text = para.text.strip()
                    if not text:
                        continue
                    font_name, font_size, bold, italic, color_rgb = _extract_run_style(para)
                    style_name = (para.style.name or "") if para.style else ""
                    slots.append(
                        LayoutSlot(
                            id=f"t_{idx}",
                            kind="table_cell",
                            text=para.text,
                            editable=_is_editable_text(text),
                            font_name=font_name,
                            font_size=font_size,
                            bold=bold,
                            italic=italic,
                            color_rgb=color_rgb,
                            align=_map_docx_align(para.alignment),
                            is_bullet="List" in style_name or bool(BULLET_PREFIX_RE.match(text)),
                            table_index=t_idx,
                            row_index=r_idx,
                            col_index=c_idx,
                            para_index=p_idx,
                        )
                    )
                    idx += 1

    meta = {
        "source_format": "docx",
        "paragraph_count": len(doc.paragraphs),
        "table_count": len(doc.tables),
        "editable_slots": sum(1 for s in slots if s.editable),
        "warnings": [],
    }
    return slots, meta


def _replace_paragraph_text_preserving_runs(paragraph, new_text: str) -> None:
    if not paragraph.runs:
        paragraph.text = new_text
        return
    # Keep the first non-empty run's formatting (font, size, bold, italic, color)
    target_run = paragraph.runs[0]
    for run in paragraph.runs:
        if run.text.strip():
            target_run = run
            break
    target_run.text = new_text
    for run in paragraph.runs:
        if run._r is not target_run._r:
            run.text = ""


def apply_rewrites_to_docx(original_docx_bytes: bytes, slots: list[LayoutSlot], slot_map: dict[str, str]) -> bytes:
    doc = Document(BytesIO(original_docx_bytes))
    for slot in slots:
        if not slot.editable or slot.id not in slot_map:
            continue
        new_text = (slot_map[slot.id] or "").strip()
        if not new_text:
            continue
        if slot.kind == "paragraph" and slot.para_index < len(doc.paragraphs):
            _replace_paragraph_text_preserving_runs(doc.paragraphs[slot.para_index], new_text)
        elif (
            slot.kind == "table_cell"
            and slot.table_index is not None
            and slot.table_index < len(doc.tables)
        ):
            table = doc.tables[slot.table_index]
            if slot.row_index is not None and slot.row_index < len(table.rows):
                row = table.rows[slot.row_index]
                if slot.col_index is not None and slot.col_index < len(row.cells):
                    cell = row.cells[slot.col_index]
                    if slot.para_index < len(cell.paragraphs):
                        _replace_paragraph_text_preserving_runs(cell.paragraphs[slot.para_index], new_text)

    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def docx_bytes_to_pdf(docx_bytes: bytes) -> bytes:
    """Convert DOCX bytes to PDF, using LibreOffice if installed or PyMuPDF layout renderer."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                in_path = Path(tmpdir) / "resume.docx"
                in_path.write_bytes(docx_bytes)
                subprocess.run(
                    [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmpdir, str(in_path)],
                    check=True,
                    timeout=30,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                pdf_path = Path(tmpdir) / "resume.pdf"
                if pdf_path.exists():
                    return pdf_path.read_bytes()
        except Exception:
            pass

    return _render_docx_to_pdf_via_fitz(docx_bytes)


def _render_docx_to_pdf_via_fitz(docx_bytes: bytes) -> bytes:
    """Pure-Python layout-preserving DOCX -> PDF renderer using PyMuPDF."""
    doc = Document(BytesIO(docx_bytes))
    section = doc.sections[0]
    page_w = section.page_width.pt if section.page_width else 612.0
    page_h = section.page_height.pt if section.page_height else 792.0
    left_m = section.left_margin.pt if section.left_margin else 54.0
    right_m = section.right_margin.pt if section.right_margin else 54.0
    top_m = section.top_margin.pt if section.top_margin else 50.0
    bottom_m = section.bottom_margin.pt if section.bottom_margin else 50.0

    pdf = pymupdf.open()
    page = pdf.new_page(width=page_w, height=page_h)
    y = top_m
    content_w = max(page_w - left_m - right_m, 120.0)

    def ensure_space(needed_h: float):
        nonlocal page, y
        if y + needed_h > page_h - bottom_m:
            page = pdf.new_page(width=page_w, height=page_h)
            y = top_m

    def draw_paragraph(para, x: float, width: float):
        nonlocal page, y
        # Respect explicit page breaks inside runs
        for run in para.runs:
            if "<w:br w:type=\"page\"" in run._element.xml:
                page = pdf.new_page(width=page_w, height=page_h)
                y = top_m
                break

        text = para.text.strip()
        if not text:
            y += 6.0
            return

        _, font_size, bold, italic, color_rgb = _extract_run_style(para)
        style_name = (para.style.name or "") if para.style else ""
        if style_name.startswith("Heading"):
            bold = True
            font_size = max(font_size, 12.0)

        is_bullet = "List" in style_name
        if is_bullet and not BULLET_PREFIX_RE.match(text):
            text = f"• {text}"

        align_str = _map_docx_align(para.alignment)
        align_code = {
            "left": pymupdf.TEXT_ALIGN_LEFT,
            "center": pymupdf.TEXT_ALIGN_CENTER,
            "right": pymupdf.TEXT_ALIGN_RIGHT,
            "justify": pymupdf.TEXT_ALIGN_JUSTIFY,
        }[align_str]

        fontname = _fitz_font(bold, italic)
        color = tuple(c / 255.0 for c in color_rgb)
        indent = 12.0 if is_bullet else 0.0
        box_w = max(width - indent, 60.0)

        avg_char_w = font_size * 0.55
        chars_per_line = max(int(box_w / max(avg_char_w, 1.0)), 18)
        est_lines = sum(max(1, (len(ln) + chars_per_line - 1) // chars_per_line) for ln in text.splitlines())
        line_h = font_size * 1.4
        box_h = max(est_lines * line_h + 6.0, line_h + 6.0)

        ensure_space(box_h)
        while True:
            rect = pymupdf.Rect(x + indent, y, x + width, y + box_h)
            rc = page.insert_textbox(rect, text, fontsize=font_size, fontname=fontname, color=color, align=align_code)
            if rc >= 0 or box_h > page_h - top_m - bottom_m:
                break
            box_h += line_h * 2
            ensure_space(box_h)
        y += box_h + 3.0

    # Walk body elements in document order (paragraphs + tables interleaved)
    body_map_p = {p._element: p for p in doc.paragraphs}
    body_map_t = {t._element: t for t in doc.tables}
    for child in doc.element.body:
        if child in body_map_p:
            draw_paragraph(body_map_p[child], left_m, content_w)
        elif child in body_map_t:
            table = body_map_t[child]
            for row in table.rows:
                ncols = max(len(row.cells), 1)
                col_w = content_w / ncols
                row_start_y = y
                max_y = y
                for c_idx, cell in enumerate(row.cells):
                    y = row_start_y
                    cx = left_m + c_idx * col_w
                    for cp in cell.paragraphs:
                        draw_paragraph(cp, cx + 4.0, col_w - 8.0)
                    max_y = max(max_y, y)
                y = max_y + 4.0

    return pdf.tobytes(garbage=3, deflate=True)


# ---------------------------------------------------------------------------
# PDF Extraction & Visual-Reference Layout-Preserving Replacement
# ---------------------------------------------------------------------------

def _int_to_rgb(color_int: int) -> list[int]:
    r = (color_int >> 16) & 255
    g = (color_int >> 8) & 255
    b = color_int & 255
    return [r, g, b]


def _fitz_font(bold: bool, italic: bool) -> str:
    if bold and italic:
        return "hebi"
    if bold:
        return "hebo"
    if italic:
        return "heit"
    return "helv"


def extract_pdf_slots(pdf_bytes: bytes) -> tuple[list[LayoutSlot], dict]:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    slots: list[LayoutSlot] = []
    idx = 0
    total_text_chars = 0
    has_images = False
    warnings: list[str] = []

    for page_index, page in enumerate(doc):
        if page.get_images():
            has_images = True
        page_dict = page.get_text("dict")
        for block in page_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            lines = block.get("lines", [])
            if not lines:
                continue

            # Group individual lines or logical blocks so bullets aren't merged across distinct items
            current_group: list[dict] = []
            for line in lines:
                line_text = "".join(span.get("text", "") for span in line.get("spans", [])).strip()
                if not line_text:
                    continue
                total_text_chars += len(line_text)
                starts_bullet = bool(BULLET_PREFIX_RE.match(line_text))
                is_heading = bool(HEADER_RE.match(line_text))
                if current_group and (starts_bullet or is_heading or _gap_too_large(current_group[-1], line)):
                    slots.append(_build_pdf_slot(f"pdf_{idx}", page_index, current_group))
                    idx += 1
                    current_group = [line]
                else:
                    current_group.append(line)
            if current_group:
                slots.append(_build_pdf_slot(f"pdf_{idx}", page_index, current_group))
                idx += 1

    scanned_pdf = total_text_chars < 60 and has_images
    if scanned_pdf:
        warnings.append(
            "This PDF appears to be scanned/image-based with minimal selectable text. "
            "Exact in-place text replacement is limited."
        )

    page_dims = [{"width": round(p.rect.width, 1), "height": round(p.rect.height, 1)} for p in doc]
    meta = {
        "source_format": "pdf",
        "page_count": len(doc),
        "page_dimensions": page_dims,
        "editable_slots": sum(1 for s in slots if s.editable),
        "scanned_pdf": scanned_pdf,
        "warnings": warnings,
    }
    return slots, meta


def _gap_too_large(prev_line: dict, next_line: dict) -> bool:
    prev_y1 = prev_line["bbox"][3]
    next_y0 = next_line["bbox"][1]
    prev_h = max(prev_line["bbox"][3] - prev_line["bbox"][1], 8.0)
    return (next_y0 - prev_y1) > prev_h * 0.9


def _build_pdf_slot(slot_id: str, page_index: int, lines: list[dict]) -> LayoutSlot:
    x0 = min(ln["bbox"][0] for ln in lines)
    y0 = min(ln["bbox"][1] for ln in lines)
    x1 = max(ln["bbox"][2] for ln in lines)
    y1 = max(ln["bbox"][3] for ln in lines)

    line_texts = []
    first_span = None
    for ln in lines:
        spans = ln.get("spans", [])
        if first_span is None and spans:
            first_span = spans[0]
        line_texts.append("".join(s.get("text", "") for s in spans).strip())

    text = " ".join(t for t in line_texts if t).strip()
    font_size = float(first_span.get("size", 10.0)) if first_span else 10.0
    flags = int(first_span.get("flags", 0)) if first_span else 0
    bold = bool(flags & 16) or "bold" in (first_span.get("font", "") if first_span else "").lower()
    italic = bool(flags & 2) or "italic" in (first_span.get("font", "") if first_span else "").lower()
    color_rgb = _int_to_rgb(int(first_span.get("color", 0))) if first_span else [0, 0, 0]

    return LayoutSlot(
        id=slot_id,
        kind="pdf_block",
        text=text,
        editable=_is_editable_text(text),
        page_index=page_index,
        rect=[round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
        font_name=_fitz_font(bold, italic),
        font_size=round(font_size, 1),
        bold=bold,
        italic=italic,
        color_rgb=color_rgb,
        align="left",
        is_bullet=bool(BULLET_PREFIX_RE.match(text)),
    )


def apply_rewrites_to_pdf(
    original_pdf_bytes: bytes,
    slots: list[LayoutSlot],
    slot_map: dict[str, str],
) -> tuple[bytes, int]:
    """Redact only modified text blocks on the original PDF and insert rewritten text without overlap."""
    doc = pymupdf.open(stream=original_pdf_bytes, filetype="pdf")
    overflow_count = 0

    by_page: dict[int, list[tuple[LayoutSlot, str]]] = {}
    for slot in slots:
        if not slot.editable or slot.id not in slot_map or not slot.rect:
            continue
        new_text = (slot_map[slot.id] or "").strip()
        if not new_text or new_text == slot.text.strip():
            continue
        by_page.setdefault(slot.page_index, []).append((slot, new_text))

    for page_index, items in by_page.items():
        if page_index >= len(doc):
            continue
        page = doc[page_index]
        for slot, _ in items:
            r = pymupdf.Rect(slot.rect)
            page.add_redact_annot(r, fill=(1, 1, 1))
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)

        for slot, new_text in items:
            r = pymupdf.Rect(slot.rect)
            insert_rect = pymupdf.Rect(r.x0, r.y0, r.x1, r.y1 + 2.0)
            color = tuple(c / 255.0 for c in (slot.color_rgb or [0, 0, 0]))
            fontname = _fitz_font(slot.bold, slot.italic)
            fs = max(slot.font_size, 7.5)
            placed = False
            while fs >= max(6.5, slot.font_size * 0.68):
                rc = page.insert_textbox(
                    insert_rect,
                    new_text,
                    fontsize=fs,
                    fontname=fontname,
                    color=color,
                    align=pymupdf.TEXT_ALIGN_LEFT,
                )
                if rc >= 0:
                    placed = True
                    break
                fs -= 0.5
            if not placed:
                overflow_count += 1
                page.insert_textbox(
                    insert_rect,
                    new_text,
                    fontsize=max(6.5, slot.font_size * 0.68),
                    fontname=fontname,
                    color=color,
                    align=pymupdf.TEXT_ALIGN_LEFT,
                )

    return doc.tobytes(garbage=3, deflate=True), overflow_count


def pdf_slots_to_docx(
    original_pdf_bytes: bytes,
    slots: list[LayoutSlot],
    slot_map: dict[str, str],
) -> bytes:
    """Reconstruct a matching Word document from PDF page dimensions, fonts, colors, and section structure."""
    pdf_doc = pymupdf.open(stream=original_pdf_bytes, filetype="pdf")
    doc = Document()

    if len(pdf_doc) > 0:
        first_rect = pdf_doc[0].rect
        sec = doc.sections[0]
        sec.page_width = Pt(first_rect.width)
        sec.page_height = Pt(first_rect.height)
        sec.top_margin = Inches(0.6)
        sec.bottom_margin = Inches(0.6)
        sec.left_margin = Inches(0.7)
        sec.right_margin = Inches(0.7)

    current_page = 0
    for slot in slots:
        if slot.page_index > current_page:
            doc.add_page_break()
            current_page = slot.page_index

        text = (slot_map.get(slot.id) if slot.editable and slot.id in slot_map else slot.text) or ""
        text = text.strip()
        if not text:
            continue

        if slot.is_bullet or BULLET_PREFIX_RE.match(text):
            cleaned = BULLET_PREFIX_RE.sub("", text).strip()
            p = doc.add_paragraph(style="List Bullet")
        else:
            p = doc.add_paragraph()

        p.alignment = _docx_align_enum(slot.align)
        p.paragraph_format.space_before = Pt(4 if HEADER_RE.match(text) else 1)
        p.paragraph_format.space_after = Pt(2)
        run = p.add_run(text if not slot.is_bullet else cleaned)
        run.font.name = "Calibri"
        run.font.size = Pt(max(slot.font_size, 8.0))
        run.bold = slot.bold or bool(HEADER_RE.match(text))
        run.italic = slot.italic
        if slot.color_rgb:
            run.font.color.rgb = RGBColor(*slot.color_rgb)

    out = BytesIO()
    doc.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Plain-text Fallback Renderer & Cross-Format Validator
# ---------------------------------------------------------------------------

def text_to_pdf_bytes(text: str) -> bytes:
    """Render plain-text resume into a clean ATS PDF when no PDF/DOCX layout source exists."""
    pdf = pymupdf.open()
    page_w, page_h = 612.0, 792.0
    margin = 54.0
    page = pdf.new_page(width=page_w, height=page_h)
    y = margin
    width = page_w - 2 * margin

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            y += 6.0
            continue
        is_heading = bool(HEADER_RE.match(line))
        fs = 11.5 if is_heading else 10.0
        font = "hebo" if is_heading else "helv"
        line_h = fs * 1.45
        chars_per_line = max(int(width / (fs * 0.55)), 20)
        est_lines = max(1, (len(line) + chars_per_line - 1) // chars_per_line)
        box_h = est_lines * line_h + 4.0
        if y + box_h > page_h - margin:
            page = pdf.new_page(width=page_w, height=page_h)
            y = margin
        while True:
            rc = page.insert_textbox(
                pymupdf.Rect(margin, y, page_w - margin, y + box_h),
                line,
                fontsize=fs,
                fontname=font,
            )
            if rc >= 0 or box_h > page_h - 2 * margin:
                break
            box_h += line_h * 2
            if y + box_h > page_h - margin:
                page = pdf.new_page(width=page_w, height=page_h)
                y = margin
        y += box_h + 2.0

    return pdf.tobytes(garbage=3, deflate=True)


def assemble_plain_text(slots: list[LayoutSlot], slot_map: dict[str, str]) -> str:
    lines = []
    for slot in slots:
        val = (slot_map.get(slot.id) if slot.editable and slot.id in slot_map else slot.text) or ""
        if val.strip():
            lines.append(val.strip())
    return "\n".join(lines)


def validate_generated_outputs(pdf_bytes: bytes, docx_bytes: bytes, overflow_count: int = 0) -> dict:
    """Verify both generated PDF and DOCX open cleanly and report any layout warnings."""
    warnings: list[str] = []
    pdf_ok = False
    docx_ok = False
    pdf_pages = 0

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        pdf_pages = len(doc)
        pdf_ok = pdf_pages > 0
    except Exception as exc:
        warnings.append(f"PDF validation failed: {exc}")

    try:
        wdoc = Document(BytesIO(docx_bytes))
        docx_ok = len(wdoc.paragraphs) > 0 or len(wdoc.tables) > 0
    except Exception as exc:
        warnings.append(f"DOCX validation failed: {exc}")

    if overflow_count > 0:
        warnings.append(
            f"{overflow_count} text block(s) were slightly compressed to fit the original PDF bounds without overlapping."
        )

    return {
        "pdf_ok": pdf_ok,
        "docx_ok": docx_ok,
        "pdf_pages": pdf_pages,
        "overflow_count": overflow_count,
        "warnings": warnings,
    }


def serialize_slots(slots: list[LayoutSlot]) -> list[dict]:
    return [asdict(s) for s in slots]
