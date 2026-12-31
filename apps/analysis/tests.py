from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.pipeline import run_analysis
from apps.resumes.models import Resume

User = get_user_model()

RESUME_TEXT = (
    "Jordan Lee\njordan@example.com\n555-222-0101\n\n"
    "Summary\nProduct manager with SQL, analytics, and stakeholder management.\n\n"
    "Experience\nPM, Northwind, 2020-2025\n- Launched a billing workflow used by 120 customers\n"
    "- Improved onboarding completion 22% using A/B testing\n\n"
    "Education\nMBA 2019\n\nSkills\nSQL, Excel, Jira, Agile, Communication"
)


class AnalysisFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("jordan", "jordan@example.com", "a-quite-Long-pass-99")
        self.client.force_login(self.user)
        self.resume = Resume.objects.create(
            user=self.user,
            title="Jordan PM",
            file=SimpleUploadedFile("jordan.txt", RESUME_TEXT.encode(), content_type="text/plain"),
            original_name="jordan.txt",
            file_type=".txt",
            extracted_text=RESUME_TEXT,
            parsed_data={},
            word_count=40,
            is_primary=True,
        )

    def test_dashboard_ok(self):
        response = self.client.get(reverse("accounts:dashboard"))
        self.assertEqual(response.status_code, 200)

    def test_create_analysis(self):
        response = self.client.post(
            reverse("analysis:create"),
            {
                "resume": self.resume.pk,
                "job_title": "Product Manager",
                "job_company": "Acme",
                "job_description": "Seeking a product manager with SQL, agile, roadmap, and stakeholder management. A/B testing required.",
                "save_job": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.user.analyses.count(), 1)
        analysis = self.user.analyses.first()
        self.assertGreater(analysis.overall_score, 0)
        detail = self.client.get(analysis.get_absolute_url())
        self.assertContains(detail, "Keyword map")

    def test_pipeline_is_deterministic_enough(self):
        first = run_analysis(RESUME_TEXT, "SQL agile roadmap stakeholder A/B testing product manager", "PM")
        second = run_analysis(RESUME_TEXT, "SQL agile roadmap stakeholder A/B testing product manager", "PM")
        self.assertEqual(first["overall_score"], second["overall_score"])

    @override_settings(
        GROQ_API_KEY="test-groq-key",
        GROQ_MODEL="openai/gpt-oss-120b",
        GROQ_BASE_URL="https://api.groq.com/openai/v1",
    )
    @patch("apps.core.llm.httpx.post")
    def test_ai_resume_rewrite_and_downloads(self, mock_post):
        self.client.post(
            reverse("analysis:create"),
            {
                "resume": self.resume.pk,
                "job_title": "Product Manager",
                "job_company": "Acme",
                "job_description": "Seeking a product manager with SQL, agile, roadmap, and stakeholder management.",
            },
        )
        analysis = self.user.analyses.first()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"rewritten_text": "Jordan Lee\\nSUMMARY\\nProduct Manager driving SQL & Agile delivery.", '
                            '"summary_of_changes": ["Aligned summary to Product Manager role"], '
                            '"ats_keywords_added": ["roadmap"]}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        rewrite_resp = self.client.post(reverse("analysis:rewrite", args=[analysis.pk]))
        self.assertEqual(rewrite_resp.status_code, 302)
        analysis.refresh_from_db()
        self.assertIn("ai_resume_rewrite", analysis.report)

        detail_resp = self.client.get(analysis.get_absolute_url())
        self.assertContains(detail_resp, "Original resume")
        self.assertContains(detail_resp, "AI rewritten resume")
        self.assertContains(detail_resp, "PDF Download")
        self.assertContains(detail_resp, "Word Download (.docx)")
        html_lower = detail_resp.content.decode("utf-8").lower()
        self.assertNotIn("groq", html_lower)
        self.assertNotIn("gpt-oss", html_lower)
        self.assertNotIn("openai/", html_lower)

        pdf_resp = self.client.get(reverse("analysis:rewrite_download", args=[analysis.pk]) + "?format=pdf")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.content.startswith(b"%PDF"))

        docx_resp = self.client.get(reverse("analysis:rewrite_download", args=[analysis.pk]) + "?format=docx")
        self.assertEqual(docx_resp.status_code, 200)
        self.assertTrue(docx_resp.content.startswith(b"PK"))

        txt_resp = self.client.get(reverse("analysis:rewrite_download", args=[analysis.pk]) + "?format=txt")
        self.assertEqual(txt_resp.status_code, 200)
        self.assertIn(b"Jordan Lee", txt_resp.content)
