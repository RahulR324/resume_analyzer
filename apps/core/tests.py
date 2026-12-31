from io import BytesIO
from unittest.mock import MagicMock, patch

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, override_settings
from docx import Document
from docx.shared import Pt, RGBColor
import pymupdf

from apps.core.export import build_resume_docx
from apps.core.extract import parse_resume
from apps.core.layout import (
    apply_rewrites_to_docx,
    apply_rewrites_to_pdf,
    docx_bytes_to_pdf,
    extract_docx_slots,
    extract_pdf_slots,
    pdf_slots_to_docx,
    text_to_pdf_bytes,
    validate_generated_outputs,
)
from apps.core.llm import GroqError, enhance_rewrites, rewrite_full_resume, rewrite_layout_slots
from apps.core.parsing import extract_text_from_bytes, validate_resume_file
from apps.core.pipeline import run_analysis


RESUME = """
Ada Lovelace
ada@example.com
+1 415 555 0100
https://linkedin.com/in/ada
https://github.com/ada

Summary
Senior Python engineer with 6 years of experience shipping Django APIs and data products.

Skills
Python, Django, PostgreSQL, Docker, AWS, REST, Git, Leadership

Experience
Software Engineer, Analytical Engines, 2019 - 2025
- Built Django services used by 40,000 monthly researchers
- Reduced API latency 35% by introducing Redis caching
- Led a team of 4 engineers delivering machine learning features

Education
B.S. Mathematics, 2018
"""

JOB = """
We are hiring a Senior Python Engineer to own Django microservices on AWS.
Requirements: Python, Django, Docker, Kubernetes, PostgreSQL, CI/CD, REST APIs,
and experience leading engineers. Machine learning familiarity is a plus.
"""


class ParserTests(SimpleTestCase):
    def test_rejects_bad_extension(self):
        class Fake:
            name = "photo.png"
            size = 10

            def read(self, n=None):
                return b"not-an-image"

            def seek(self, n):
                return None

            def tell(self):
                return 0

        with self.assertRaises(ValidationError):
            validate_resume_file(Fake())

    def test_txt_extract(self):
        text = extract_text_from_bytes(RESUME.encode(), ".txt")
        self.assertIn("Ada Lovelace", text)


class ScoringTests(SimpleTestCase):
    def test_strong_resume_scores_well(self):
        payload = run_analysis(RESUME, JOB, "Senior Python Engineer")
        self.assertGreaterEqual(payload["overall_score"], 55)
        self.assertIn("python", payload["matched_skills"])
        self.assertTrue(payload["insights"]["rewrites"] or payload["insights"]["next_actions"])
        contacts = parse_resume(RESUME)["contacts"]
        self.assertTrue(contacts["emails"])
        self.assertTrue(contacts["phones"])


class GroqRewriteAndExportTests(SimpleTestCase):
    @override_settings(
        ALLOW_LLM_IN_TESTS=True,
        GROQ_API_KEY="test-groq-key",
        GROQ_MODEL="openai/gpt-oss-120b",
        GROQ_BASE_URL="https://api.groq.com/openai/v1",
    )
    @patch("apps.core.llm.httpx.post")
    def test_enhance_rewrites_uses_groq_model(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "Architected Django APIs serving 40,000 monthly users."}}]
        }
        mock_post.return_value = mock_resp

        sample = [{"original": "Built Django services", "improved": "Built Django services.", "why": "test"}]
        upgraded = enhance_rewrites(RESUME, JOB, sample)
        self.assertEqual(upgraded[0]["source"], "ai")
        self.assertIn("Architected Django APIs", upgraded[0]["improved"])
        call_kwargs = mock_post.call_args.kwargs
        self.assertEqual(call_kwargs["json"]["model"], "openai/gpt-oss-120b")
        self.assertEqual(mock_post.call_args.args[0], "https://api.groq.com/openai/v1/chat/completions")

    @override_settings(
        GROQ_API_KEY="test-groq-key",
        GROQ_MODEL="openai/gpt-oss-120b",
        GROQ_BASE_URL="https://api.groq.com/openai/v1",
    )
    @patch("apps.core.llm.httpx.post")
    def test_rewrite_full_resume_parses_json_and_handles_rate_limit(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"rewritten_text": "Ada Lovelace\\nSUMMARY\\nSenior Python Engineer", '
                            '"summary_of_changes": ["Strengthened summary"], '
                            '"ats_keywords_added": ["Kubernetes"]}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        result = rewrite_full_resume(RESUME, JOB, "Senior Python Engineer", ["Kubernetes"], ["docker"])
        self.assertEqual(result["model"], "openai/gpt-oss-120b")
        self.assertIn("Senior Python Engineer", result["rewritten_text"])
        self.assertEqual(result["ats_keywords_added"], ["Kubernetes"])

        rate_limited = MagicMock()
        rate_limited.status_code = 429
        mock_post.return_value = rate_limited
        with self.assertRaises(GroqError):
            rewrite_full_resume(RESUME, JOB, "Senior Python Engineer")

    def test_docx_export_roundtrip_with_parser(self):
        docx_bytes = build_resume_docx(RESUME, title="Ada Lovelace")
        doc = Document(BytesIO(docx_bytes))
        self.assertTrue(any("Ada Lovelace" in p.text for p in doc.paragraphs))
        extracted = extract_text_from_bytes(docx_bytes, ".docx")
        self.assertIn("Ada Lovelace", extracted)

    def test_docx_layout_preservation_and_pdf_cross_export(self):
        doc = Document()
        heading = doc.add_paragraph()
        h_run = heading.add_run("EXPERIENCE")
        h_run.bold = True
        h_run.font.size = Pt(13)
        h_run.font.color.rgb = RGBColor(20, 40, 120)

        bullet = doc.add_paragraph(style="List Bullet")
        b_run = bullet.add_run("- Built Django services used by 40,000 monthly researchers across core teams.")
        b_run.font.name = "Georgia"
        b_run.font.size = Pt(11)

        buf = BytesIO()
        doc.save(buf)
        orig_docx = buf.getvalue()

        slots, meta = extract_docx_slots(orig_docx)
        self.assertEqual(meta["source_format"], "docx")
        editable = [s for s in slots if s.editable]
        self.assertEqual(len(editable), 1)

        new_text = "- Architected scalable Django microservices serving 40,000 monthly researchers."
        rewritten_docx = apply_rewrites_to_docx(orig_docx, slots, {editable[0].id: new_text})
        reopened = Document(BytesIO(rewritten_docx))
        self.assertEqual(reopened.paragraphs[0].runs[0].font.color.rgb, RGBColor(20, 40, 120))
        self.assertEqual(reopened.paragraphs[1].text, new_text)
        self.assertTrue(any(r.font.name == "Georgia" and r.text == new_text for r in reopened.paragraphs[1].runs))

        cross_pdf = docx_bytes_to_pdf(rewritten_docx)
        pdf_doc = pymupdf.open(stream=cross_pdf, filetype="pdf")
        self.assertGreaterEqual(len(pdf_doc), 1)
        self.assertIn("Architected scalable Django microservices", pdf_doc[0].get_text())

        val = validate_generated_outputs(cross_pdf, rewritten_docx)
        self.assertTrue(val["pdf_ok"])
        self.assertTrue(val["docx_ok"])

    def test_pdf_layout_preservation_and_docx_cross_export(self):
        orig_pdf = text_to_pdf_bytes(RESUME)
        slots, meta = extract_pdf_slots(orig_pdf)
        self.assertEqual(meta["source_format"], "pdf")
        self.assertFalse(meta["scanned_pdf"])
        editable = [s for s in slots if s.editable]
        self.assertGreater(len(editable), 0)

        target_slot = editable[0]
        replacement = "Senior Python engineer delivering scalable Django APIs and ML data systems."
        rewritten_pdf, overflow = apply_rewrites_to_pdf(orig_pdf, slots, {target_slot.id: replacement})
        self.assertEqual(overflow, 0)

        pdf_doc = pymupdf.open(stream=rewritten_pdf, filetype="pdf")
        self.assertIn("scalable Django APIs", pdf_doc[0].get_text())

        cross_docx = pdf_slots_to_docx(orig_pdf, slots, {target_slot.id: replacement})
        wdoc = Document(BytesIO(cross_docx))
        self.assertTrue(any("scalable Django APIs" in p.text for p in wdoc.paragraphs))

        val = validate_generated_outputs(rewritten_pdf, cross_docx, overflow_count=overflow)
        self.assertTrue(val["pdf_ok"])
        self.assertTrue(val["docx_ok"])
