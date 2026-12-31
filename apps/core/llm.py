from __future__ import annotations

import json
import logging
import re

import httpx
from django.conf import settings

logger = logging.getLogger("apps.llm")


class GroqError(Exception):
    """Raised when a Groq API call fails or is misconfigured."""


def _groq_config() -> tuple[str, str, str]:
    api_key = (getattr(settings, "GROQ_API_KEY", "") or "").strip()
    model = (getattr(settings, "GROQ_MODEL", "openai/gpt-oss-120b") or "openai/gpt-oss-120b").strip()
    base_url = (getattr(settings, "GROQ_BASE_URL", "https://api.groq.com/openai/v1") or "https://api.groq.com/openai/v1").strip()
    return api_key, model, base_url


def _groq_chat(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.3,
    timeout: float = 45.0,
    max_tokens: int | None = None,
    json_mode: bool = False,
) -> tuple[str, str]:
    api_key, model, base_url = _groq_config()
    if not api_key:
        logger.error("GROQ_API_KEY is not configured in the environment.")
        raise GroqError("AI Resume Assistant is temporarily unavailable. Please try again later.")

    payload: dict = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        response = httpx.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
    except httpx.TimeoutException as exc:
        logger.warning("LLM request timed out: %s", exc)
        raise GroqError("Resume processing took too long. Please try again.") from exc
    except httpx.HTTPError as exc:
        logger.error("Network error contacting LLM API: %s", exc)
        raise GroqError("Resume processing failed due to a temporary connection issue. Please try again.") from exc

    if response.status_code == 429:
        logger.warning("LLM API rate limit reached (429).")
        raise GroqError("The AI Resume Assistant is currently busy. Please wait a moment and try again.")
    if response.status_code in (401, 403):
        logger.error("LLM API authentication failed (%s).", response.status_code)
        raise GroqError("AI Resume Assistant is temporarily unavailable. Please try again later.")
    if response.status_code >= 400:
        detail = ""
        try:
            detail = response.json().get("error", {}).get("message", "")
        except Exception:
            detail = response.text[:200]
        logger.error("LLM API error (%s): %s", response.status_code, detail)
        raise GroqError("Resume processing failed. Please try again.")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.error("Unexpected LLM response format: %s", exc)
        raise GroqError("Resume processing failed. Please try again.") from exc

    if not isinstance(content, str) or not content.strip():
        logger.error("LLM API returned an empty response.")
        raise GroqError("Resume processing failed. Please try again.")

    return content.strip(), model


def enhance_rewrites(resume_excerpt: str, job_excerpt: str, current_rewrites: list[dict]) -> list[dict]:
    """Upgrade rule-based bullet rewrites using Groq, falling back safely on errors."""
    if not current_rewrites:
        return current_rewrites
    if getattr(settings, "TESTING", False) and not getattr(settings, "ALLOW_LLM_IN_TESTS", False):
        return current_rewrites
    api_key, _, _ = _groq_config()
    if not api_key:
        return current_rewrites

    bullets = "\n".join(f"- {item['original']}" for item in current_rewrites)
    prompt = (
        "Rewrite these resume bullets for ATS and a recruiter. "
        "Keep truthfulness and preserve all factual details. Start with a strong verb, "
        "add a metric placeholder in [brackets] only if no metric exists, "
        "and naturally include relevant job keywords.\n\n"
        f"JOB:\n{job_excerpt[:2500]}\n\nRESUME EXCERPT:\n{resume_excerpt[:2500]}\n\nBULLETS:\n{bullets}\n\n"
        "Return one improved bullet per line, no numbering."
    )
    try:
        content, _ = _groq_chat(
            [
                {
                    "role": "system",
                    "content": "You are a precise resume editor. Never invent employers, dates, or tools.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.35,
            timeout=25.0,
        )
    except GroqError as exc:
        logger.warning("Groq bullet rewrite skipped; using rule-based suggestions: %s", exc)
        return current_rewrites

    lines = [line.lstrip("-• ").strip() for line in content.splitlines() if line.strip()]
    upgraded = []
    for index, item in enumerate(current_rewrites):
        improved = lines[index] if index < len(lines) else item["improved"]
        upgraded.append({**item, "improved": improved, "source": "ai"})
    return upgraded


def rewrite_full_resume(
    resume_text: str,
    job_text: str = "",
    job_title: str = "",
    missing_keywords: list[str] | None = None,
    missing_skills: list[str] | None = None,
) -> dict:
    """Rewrite an entire resume for ATS optimization, grammar, readability, and job alignment."""
    keywords_hint = ", ".join((missing_keywords or [])[:12]) or "None specified"
    skills_hint = ", ".join((missing_skills or [])[:10]) or "None specified"
    target_role = job_title.strip() or "the target role"

    user_prompt = (
        f"TARGET ROLE: {target_role}\n\n"
        f"JOB DESCRIPTION:\n{job_text[:4500] if job_text else 'General professional ATS optimization.'}\n\n"
        f"MISSING JOB KEYWORDS (use ONLY if truthful to the candidate's experience): {keywords_hint}\n"
        f"MISSING JOB SKILLS (use ONLY if truthful to the candidate's experience): {skills_hint}\n\n"
        f"ORIGINAL RESUME:\n{resume_text[:12000]}\n\n"
        "Instructions:\n"
        "1. Rewrite the full resume professionally with improved grammar, clarity, impact, and ATS-friendly plain-text structure.\n"
        "2. Use standard ATS section headings in uppercase (e.g., SUMMARY, EXPERIENCE, SKILLS, EDUCATION, PROJECTS, CERTIFICATIONS) and '- ' for bullet points.\n"
        "3. Strictly preserve ALL factual information: candidate name, contact details, employers, job titles, employment dates, degrees, schools, and real metrics. Never fabricate employers, skills, or numbers.\n"
        "4. Tailor the summary and bullet phrasing to the target role and job description.\n\n"
        "Return a valid JSON object with exact keys:\n"
        '- "rewritten_text": string containing the complete rewritten resume in clean plain text.\n'
        '- "summary_of_changes": array of 3 to 5 short strings explaining key improvements made.\n'
        '- "ats_keywords_added": array of keywords/phrases naturally aligned to the target role.'
    )

    content, model = _groq_chat(
        [
            {
                "role": "system",
                "content": (
                    "You are an expert ATS resume writer and career editor. "
                    "Preserve factual accuracy strictly. Output valid JSON only."
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.3,
        timeout=50.0,
        max_tokens=3200,
        json_mode=True,
    )

    parsed = _parse_rewrite_json(content)
    return {
        "rewritten_text": parsed["rewritten_text"],
        "summary_of_changes": parsed["summary_of_changes"],
        "ats_keywords_added": parsed["ats_keywords_added"],
        "model": model,
    }


def rewrite_layout_slots(
    slots: list[dict],
    job_text: str = "",
    job_title: str = "",
    missing_keywords: list[str] | None = None,
    missing_skills: list[str] | None = None,
    preserve_length: bool = True,
) -> dict:
    """Rewrite editable document layout slots via Groq while preserving document structure & facts."""
    editable = [s for s in slots if s.get("editable")]
    if not editable:
        raise GroqError("No editable content blocks were found in the uploaded resume.")

    keywords_hint = ", ".join((missing_keywords or [])[:12]) or "None specified"
    skills_hint = ", ".join((missing_skills or [])[:10]) or "None specified"
    target_role = job_title.strip() or "the target role"
    slots_payload = {s["id"]: s["text"] for s in editable[:45]}

    length_rule = (
        "Keep each rewritten block within 90% to 112% of its original character length so it fits the original layout cleanly without overflowing."
        if preserve_length
        else "Keep each block concise and ATS-friendly."
    )

    user_prompt = (
        f"TARGET ROLE: {target_role}\n\n"
        f"JOB DESCRIPTION:\n{job_text[:4000] if job_text else 'General professional ATS optimization.'}\n\n"
        f"MISSING KEYWORDS (use ONLY if truthful): {keywords_hint}\n"
        f"MISSING SKILLS (use ONLY if truthful): {skills_hint}\n\n"
        f"RESUME CONTENT BLOCKS (JSON id -> text):\n{json.dumps(slots_payload, ensure_ascii=False)}\n\n"
        "Instructions:\n"
        "1. Improve grammar, impact, clarity, and ATS alignment for each block.\n"
        "2. Preserve bullet prefixes (e.g. '- ' or '• ') if the original block starts with one.\n"
        f"3. {length_rule}\n"
        "4. Strictly preserve ALL factual details (employers, titles, dates, degrees, real metrics). Never invent facts.\n"
        "5. Return a valid JSON object with exact keys:\n"
        '   - "rewrites": object mapping each original block id to its improved text string.\n'
        '   - "summary_of_changes": array of 3 to 5 short strings explaining improvements.\n'
        '   - "ats_keywords_added": array of keywords/phrases naturally aligned to the role.'
    )

    content, model = _groq_chat(
        [
            {
                "role": "system",
                "content": (
                    "You are an expert ATS resume editor. Preserve document structure, factual accuracy, "
                    "and block keys strictly. Output valid JSON only."
                ),
            },
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.25,
        timeout=50.0,
        max_tokens=3400,
        json_mode=True,
    )

    cleaned = content.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)

    try:
        data = json.loads(cleaned)
    except (ValueError, TypeError) as exc:
        logger.error("Invalid JSON from LLM layout rewrite: %s", exc)
        raise GroqError("Resume processing failed. Please try again.") from exc

    raw_rewrites = data.get("rewrites") if isinstance(data, dict) else None
    if not isinstance(raw_rewrites, dict):
        logger.error("LLM layout rewrite response missing 'rewrites' mapping.")
        raise GroqError("Resume processing failed. Please try again.")

    slot_map: dict[str, str] = {}
    for s in editable:
        sid = s["id"]
        val = raw_rewrites.get(sid)
        slot_map[sid] = val.strip() if isinstance(val, str) and val.strip() else s["text"]

    return {
        "slot_map": slot_map,
        "summary_of_changes": [str(x).strip() for x in (data.get("summary_of_changes") or []) if str(x).strip()][:6],
        "ats_keywords_added": [str(x).strip() for x in (data.get("ats_keywords_added") or []) if str(x).strip()][:15],
        "model": model,
    }


def _parse_rewrite_json(raw: str) -> dict:
    cleaned = raw.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)

    try:
        data = json.loads(cleaned)
        if isinstance(data, dict) and isinstance(data.get("rewritten_text"), str) and data["rewritten_text"].strip():
            changes = data.get("summary_of_changes") or []
            keywords = data.get("ats_keywords_added") or []
            return {
                "rewritten_text": data["rewritten_text"].strip(),
                "summary_of_changes": [str(x).strip() for x in changes if str(x).strip()][:6],
                "ats_keywords_added": [str(x).strip() for x in keywords if str(x).strip()][:15],
            }
    except (ValueError, TypeError):
        pass

    # Fallback if model returned plain text instead of JSON
    return {
        "rewritten_text": raw.strip(),
        "summary_of_changes": ["Improved grammar, ATS structure, and role alignment."],
        "ats_keywords_added": [],
    }
