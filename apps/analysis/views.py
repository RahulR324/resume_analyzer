import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.cache import cache
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from django.views.generic import DetailView, FormView, ListView, View

from apps.core.export import build_resume_docx
from apps.core.extract import parse_job
from apps.core.layout import (
    apply_rewrites_to_docx,
    apply_rewrites_to_pdf,
    assemble_plain_text,
    docx_bytes_to_pdf,
    extract_docx_slots,
    extract_pdf_slots,
    pdf_slots_to_docx,
    serialize_slots,
    text_to_pdf_bytes,
    validate_generated_outputs,
)
from apps.core.llm import GroqError, rewrite_full_resume, rewrite_layout_slots
from apps.core.pipeline import run_analysis
from apps.jobs.models import JobTarget

from .forms import AnalysisForm
from .models import Analysis


logger = logging.getLogger("apps.analysis")


class AnalysisListView(LoginRequiredMixin, ListView):
    template_name = "analysis/list.html"
    context_object_name = "analyses"

    def get_queryset(self):
        return Analysis.objects.filter(user=self.request.user).select_related("resume", "job")


class AnalysisCreateView(LoginRequiredMixin, FormView):
    template_name = "analysis/form.html"
    form_class = AnalysisForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        resume_id = self.request.GET.get("resume")
        job_id = self.request.GET.get("job")
        if resume_id:
            initial["resume"] = resume_id
        if job_id:
            initial["job"] = job_id
        elif not resume_id:
            primary = self.request.user.resumes.filter(is_primary=True).first()
            if primary:
                initial["resume"] = primary.pk
        return initial

    def form_valid(self, form):
        if not _allow_analysis(self.request.user.id):
            messages.error(self.request, "Hourly analysis limit reached. Try again later.")
            return self.form_invalid(form)

        data = form.cleaned_data
        resume = data["resume"]
        job = data.get("job")
        title = data["job_title"]
        company = data.get("job_company") or ""
        description = data["job_description"]

        if not job and data.get("save_job"):
            job = JobTarget.objects.create(
                user=self.request.user,
                title=title,
                company=company,
                description=description,
                parsed_data=parse_job(description, title),
            )

        payload = run_analysis(resume.extracted_text, description, title)
        analysis = Analysis.objects.create(
            user=self.request.user,
            resume=resume,
            job=job,
            job_title=title,
            job_company=company or (job.company if job else ""),
            job_description=description,
            overall_score=payload["overall_score"],
            ats_score=payload["ats_score"],
            keyword_score=payload["keyword_score"],
            semantic_score=payload["semantic_score"],
            structure_score=payload["structure_score"],
            impact_score=payload["impact_score"],
            label=payload["label"],
            report=payload,
        )
        messages.success(self.request, "Match complete. Review gaps before you apply.")
        return redirect(analysis)


class AnalysisDetailView(LoginRequiredMixin, DetailView):
    template_name = "analysis/detail.html"
    context_object_name = "analysis"

    def get_queryset(self):
        return Analysis.objects.filter(user=self.request.user).select_related("resume", "job")


class AnalysisReportView(LoginRequiredMixin, DetailView):
    template_name = "analysis/report.html"
    context_object_name = "analysis"

    def get_queryset(self):
        return Analysis.objects.filter(user=self.request.user).select_related("resume", "job")


class AnalysisRerunView(LoginRequiredMixin, View):
    def post(self, request, pk):
        original = get_object_or_404(Analysis, pk=pk, user=request.user)
        if not _allow_analysis(request.user.id):
            messages.error(request, "Hourly analysis limit reached.")
            return redirect(original)
        payload = run_analysis(original.resume.extracted_text, original.job_description, original.job_title)
        original.overall_score = payload["overall_score"]
        original.ats_score = payload["ats_score"]
        original.keyword_score = payload["keyword_score"]
        original.semantic_score = payload["semantic_score"]
        original.structure_score = payload["structure_score"]
        original.impact_score = payload["impact_score"]
        original.label = payload["label"]
        original.report = payload
        original.save()
        messages.success(request, "Scores refreshed from the latest resume text.")
        return redirect(original)


class AnalysisRewriteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        analysis = get_object_or_404(Analysis, pk=pk, user=request.user)
        if not _allow_analysis(request.user.id):
            messages.error(request, "Hourly analysis limit reached. Try again later.")
            return redirect(analysis)

        formatting_mode = (request.POST.get("formatting_mode") or "preserve").strip()
        if formatting_mode not in {"preserve", "ats_clean"}:
            formatting_mode = "preserve"

        report = dict(analysis.report or {})
        file_type = (analysis.resume.file_type or "").lower()
        orig_bytes = _read_resume_bytes(analysis.resume)

        try:
            rewrite_result = _run_layout_aware_rewrite(
                analysis=analysis,
                report=report,
                file_type=file_type,
                orig_bytes=orig_bytes,
                formatting_mode=formatting_mode,
            )
        except GroqError as exc:
            messages.error(request, str(exc))
            return redirect(analysis)
        except Exception:
            logger.exception("Unexpected error during resume rewrite for analysis %s", analysis.pk)
            messages.error(request, "Resume processing failed. Please try again.")
            return redirect(analysis)

        report["ai_resume_rewrite"] = rewrite_result
        analysis.report = report
        analysis.save(update_fields=["report"])

        warnings = (rewrite_result.get("validation") or {}).get("warnings") or []
        if warnings:
            messages.warning(request, " ".join(warnings))
        messages.success(request, "AI-Enhanced Resume is ready. You can preview and download it in PDF or Word format.")
        return redirect(analysis)


class AnalysisRewriteDownloadView(LoginRequiredMixin, View):
    def get(self, request, pk):
        analysis = get_object_or_404(Analysis, pk=pk, user=request.user)
        rewrite = (analysis.report or {}).get("ai_resume_rewrite") or {}
        rewritten_text = (rewrite.get("rewritten_text") or "").strip()
        if not rewritten_text:
            messages.warning(request, "Generate an AI resume rewrite before downloading.")
            return redirect(analysis)

        fmt = (request.GET.get("format") or "docx").lower()
        base_name = slugify(f"{analysis.resume.title}-{analysis.job_title}")[:60] or "rewritten-resume"

        if fmt == "txt":
            response = HttpResponse(rewritten_text, content_type="text/plain; charset=utf-8")
            response["Content-Disposition"] = f'attachment; filename="{base_name}-rewritten.txt"'
            return response

        try:
            pdf_bytes, docx_bytes, _ = _build_export_pair(analysis, rewrite)
        except Exception:
            logger.exception("Resume export failed for analysis %s", analysis.pk)
            messages.error(request, "Could not generate the downloadable resume file. Please try again.")
            return redirect(analysis)

        if fmt == "pdf":
            response = HttpResponse(pdf_bytes, content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="{base_name}-rewritten.pdf"'
            return response

        response = HttpResponse(
            docx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        response["Content-Disposition"] = f'attachment; filename="{base_name}-rewritten.docx"'
        return response


def _read_resume_bytes(resume) -> bytes:
    if not resume.file:
        return b""
    try:
        with resume.file.open("rb") as fh:
            return fh.read()
    except Exception:
        return b""


def _run_layout_aware_rewrite(analysis, report: dict, file_type: str, orig_bytes: bytes, formatting_mode: str) -> dict:
    missing_kw = report.get("missing_keywords") or []
    missing_sk = report.get("missing_skills") or []

    if formatting_mode == "preserve" and orig_bytes and file_type in {".docx", ".pdf"}:
        if file_type == ".docx":
            slots, meta = extract_docx_slots(orig_bytes)
        else:
            slots, meta = extract_pdf_slots(orig_bytes)

        if not meta.get("scanned_pdf") and any(s.editable for s in slots):
            groq_res = rewrite_layout_slots(
                slots=serialize_slots(slots),
                job_text=analysis.job_description,
                job_title=analysis.job_title,
                missing_keywords=missing_kw,
                missing_skills=missing_sk,
                preserve_length=(file_type == ".pdf"),
            )
            rewritten_text = assemble_plain_text(slots, groq_res["slot_map"])
            rewrite_payload = {
                "formatting_mode": "preserve",
                "source_format": file_type.lstrip("."),
                "slot_map": groq_res["slot_map"],
                "rewritten_text": rewritten_text,
                "summary_of_changes": groq_res["summary_of_changes"],
                "ats_keywords_added": groq_res["ats_keywords_added"],
                "layout_meta": meta,
            }
            pdf_bytes, docx_bytes, overflow_count = _build_export_pair(analysis, rewrite_payload)
            validation = validate_generated_outputs(pdf_bytes, docx_bytes, overflow_count=overflow_count)
            validation["warnings"] = list(meta.get("warnings") or []) + list(validation.get("warnings") or [])
            rewrite_payload["validation"] = validation
            return rewrite_payload

    # ATS clean reformat or TXT/scanned fallback
    fallback_warnings: list[str] = []
    if formatting_mode == "preserve" and file_type == ".pdf" and orig_bytes:
        fallback_warnings.append(
            "Exact PDF layout preservation was not possible for this file (e.g. scanned/image-only PDF); generated clean ATS format instead."
        )
    groq_res = rewrite_full_resume(
        resume_text=analysis.resume.extracted_text,
        job_text=analysis.job_description,
        job_title=analysis.job_title,
        missing_keywords=missing_kw,
        missing_skills=missing_sk,
    )
    rewrite_payload = {
        "formatting_mode": "ats_clean",
        "source_format": file_type.lstrip(".") or "txt",
        "slot_map": {},
        "rewritten_text": groq_res["rewritten_text"],
        "summary_of_changes": groq_res["summary_of_changes"],
        "ats_keywords_added": groq_res["ats_keywords_added"],
        "layout_meta": {"warnings": fallback_warnings},
    }
    pdf_bytes, docx_bytes, overflow_count = _build_export_pair(analysis, rewrite_payload)
    validation = validate_generated_outputs(pdf_bytes, docx_bytes, overflow_count=overflow_count)
    validation["warnings"] = fallback_warnings + list(validation.get("warnings") or [])
    rewrite_payload["validation"] = validation
    return rewrite_payload


def _build_export_pair(analysis, rewrite: dict) -> tuple[bytes, bytes, int]:
    mode = rewrite.get("formatting_mode") or "ats_clean"
    slot_map = rewrite.get("slot_map") or {}
    rewritten_text = rewrite.get("rewritten_text") or ""
    file_type = (analysis.resume.file_type or "").lower()
    orig_bytes = _read_resume_bytes(analysis.resume)

    if mode == "preserve" and slot_map and orig_bytes:
        if file_type == ".docx":
            slots, _ = extract_docx_slots(orig_bytes)
            docx_bytes = apply_rewrites_to_docx(orig_bytes, slots, slot_map)
            pdf_bytes = docx_bytes_to_pdf(docx_bytes)
            return pdf_bytes, docx_bytes, 0
        if file_type == ".pdf":
            slots, _ = extract_pdf_slots(orig_bytes)
            pdf_bytes, overflow_count = apply_rewrites_to_pdf(orig_bytes, slots, slot_map)
            docx_bytes = pdf_slots_to_docx(orig_bytes, slots, slot_map)
            return pdf_bytes, docx_bytes, overflow_count

    docx_bytes = build_resume_docx(rewritten_text, title=analysis.resume.title)
    pdf_bytes = text_to_pdf_bytes(rewritten_text)
    return pdf_bytes, docx_bytes, 0


def healthz(request):
    return render(request, "healthz.txt", content_type="text/plain")


def _allow_analysis(user_id: int) -> bool:
    key = f"analysis-limit:{user_id}"
    used = cache.get(key, 0)
    limit = getattr(settings, "ANALYSIS_HOURLY_LIMIT", 30)
    if used >= limit:
        return False
    cache.set(key, used + 1, timeout=3600)
    return True
