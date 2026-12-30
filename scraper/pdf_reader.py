"""Multimodal Gemini PDF reader for Bangladesh government job circulars.

CRITICAL: Never relies on PyPDF2 or pdfplumber text extraction because government
circular PDFs frequently contain broken/garbled Bijoy OCR text layers and complex
multi-page tables. Sends the actual PDF bytes/file directly to Gemini vision.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Literal, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.5-flash"
INLINE_PDF_MAX_BYTES = 18 * 1024 * 1024  # Safe threshold below 20MB inline request cap


class EligibleUnit(BaseModel):
    unit_name: str = Field(description="Exact unit/office name for this table row")
    vacancies: str = Field(description="Vacancy count for this specific unit/office row")
    scope: Literal["all_districts", "specific_districts", "conditional_upazila"] = Field(
        description="Scope of district/upazila eligibility for this row"
    )
    eligible_districts_raw: str = Field(
        description="Exact Bengali/English text of eligible districts/upazilas (preserve ব্যতীত and জেলাধীন ... উপজেলা)"
    )
    user_eligibility: Literal["eligible", "conditional", "not_eligible", "unknown"] = Field(
        description="Eligibility for configured home_district/home_upazila"
    )
    eligibility_note: str = Field(
        description="Short Bengali/English reason (e.g. 'সকল জেলা প্রযোজ্য' or 'সুনামগঞ্জ জেলার শুধু মধ্যনগর ও ধর্মপাশা উপজেলা')"
    )


class ShortlistedPost(BaseModel):
    serial_no: str = Field(description="ক্রমিক নং (e.g. ১)")
    post_title: str = Field(description="Exact post title in Bengali/English")
    grade_and_scale: str = Field(description="Grade and salary scale string")
    total_vacancies: str = Field(description="Summed vacancy count across all units for this serial no")
    education_exact_text: str = Field(description="Exact Bengali education text read from the PDF image")
    other_conditions: str = Field(description="Minor conditions like সুস্বাস্থ্যের অধিকারী হতে হবে, or None")
    experience_required: bool = Field(description="Whether prior work experience is required")
    eligible_districts_summary: str = Field(description="Concise list of eligible districts/offices")
    eligible_units: list[EligibleUnit] = Field(
        default_factory=list,
        description="Per unit/office row district and upazila eligibility details across all pages",
    )
    matched_rule: str = Field(description="Short reason why this post was shortlisted")


class SkippedNearMatch(BaseModel):
    serial_no: str = Field(description="ক্রমিক নং")
    post_title: str = Field(description="Post title")
    skip_reason: str = Field(description="Why skipped, e.g. SSC matched but requires 3 years experience")


class CircularExtraction(BaseModel):
    organization: str = Field(description="Exact organization name from circular header")
    apply_url: Optional[str] = Field(default=None, description="Online application URL inside PDF or null")
    application_start: Optional[str] = Field(default=None, description="Start date & time string or null")
    application_end: Optional[str] = Field(default=None, description="Deadline date & time string or null")
    circular_has_match: bool = Field(description="True if shortlisted_posts is non-empty")
    shortlisted_posts: list[ShortlistedPost] = Field(default_factory=list)
    skipped_near_matches: list[SkippedNearMatch] = Field(default_factory=list)


def build_prompt(requirements: dict[str, Any]) -> str:
    """Build strict multimodal extraction prompt from config/requirements.json."""
    phrases = requirements.get("education_match_phrases") or []
    exclude_exp = bool(requirements.get("exclude_if_experience_required", True))
    allow_health = bool(requirements.get("allow_physical_health_condition", True))
    home_district = str(
        requirements.get("home_district")
        or requirements.get("optional_district_filter")
        or ""
    ).strip()
    home_upazila = str(requirements.get("home_upazila") or "").strip()
    post_keywords = requirements.get("optional_post_keywords") or []

    phrases_block = "\n".join(f'  - "{p}"' for p in phrases)
    keywords_block = (
        ", ".join(f'"{k}"' for k in post_keywords)
        if post_keywords
        else "(none — consider ALL posts in the circular)"
    )

    if home_district:
        upazila_clause = (
            f' and home_upazila = "{home_upazila}"'
            if home_upazila
            else " (home_upazila is NOT set)"
        )
        district_rule = f"""- **Area Eligibility Evaluation (Per Unit/Office Row)**:
  Configured user area: `home_district = "{home_district}"`{upazila_clause}.
  Do NOT silently exclude any SSC-matching post because of district rules — ALWAYS keep it in `shortlisted_posts` and populate `eligible_units` for EVERY unit/office row so the user can verify!
  For EACH unit/office row in `eligible_units`, classify:
  - `scope`:
    - `"all_districts"` if the row explicitly applies to all districts in Bangladesh (e.g. "সকল জেলার প্রার্থীরা আবেদন করতে পারবেন")
    - `"conditional_upazila"` if the row contains ANY upazila-level condition or exclusion phrase such as `"ব্যতীত"` (e.g. city corporation exclusion) or `"জেলাধীন ... উপজেলা"` (only specific upazilas allowed)
    - `"specific_districts"` if the row lists specific districts without upazila-level exceptions
  - `eligible_districts_raw`: copy the EXACT Bengali/English district & upazila text from the PDF image (never drop `"ব্যতীত"`, `"সিটি কর্পোরেশনভুক্ত এলাকা"`, or `"জেলাধীন ... উপজেলা"`!).
  - `user_eligibility`:
    - `"eligible"` ONLY if the row clearly accepts `"{home_district}"` (and `"{home_upazila}"` if set) with NO unresolved restriction.
    - `"conditional"` if the row mentions `"{home_district}"` WITH a `"ব্যতীত"` / city corporation exclusion or `"জেলাধীন ... উপজেলা"` restriction where `home_upazila` is missing or ambiguous, OR if the text is partially cut off/unclear. **Never discard a conditional row!**
    - `"not_eligible"` if the row clearly excludes `"{home_district}"` (e.g. lists only other districts/upazilas) or explicitly excludes `"{home_upazila}"`.
    - `"unknown"` if the PDF row does not specify eligible districts clearly."""
    else:
        district_rule = """- **Area Eligibility Evaluation (Per Unit/Office Row)**:
  `home_district` is currently NOT configured (empty).
  ALWAYS populate `eligible_units` for EVERY unit/office row of every shortlisted post!
  - `scope`: `"all_districts"` if open to all districts, `"conditional_upazila"` if any `"ব্যতীত"` or `"জেলাধীন ... উপজেলা"` wording appears, otherwise `"specific_districts"`.
  - `eligible_districts_raw`: copy the EXACT Bengali/English district & upazila text from the PDF image (never drop `"ব্যতীত"` or `"জেলাধীন ... উপজেলা"`!).
  - `user_eligibility`: `"eligible"` if `scope` is `"all_districts"`, otherwise `"unknown"` (since `home_district` is not set yet).
  - `eligibility_note`: concise Bengali note (e.g. `'সকল জেলা প্রযোজ্য'` or `'সুনামগঞ্জ জেলার শুধু মধ্যনগর ও ধর্মপাশা উপজেলা'`)."""

    exp_rule = (
        '- **Exclude prior experience**: If a post requires ANY prior work experience '
        '(e.g., "সংশ্লিষ্ট কাজে ৩ (তিন) বৎসরের বাস্তব অভিজ্ঞতা থাকতে হবে", "বাস্তব অভিজ্ঞতা", '
        '"অভিজ্ঞতা সম্পন্ন", Stamp Vendor / অভিজ্ঞতাসম্পন্ন পদ, etc.), do NOT put it in `shortlisted_posts`; '
        "put it in `skipped_near_matches` with `skip_reason` explaining the exact experience required."
        if exclude_exp
        else "- **Experience rule**: Experience-required posts ARE allowed — include them and set `experience_required: true`."
    )

    health_rule = (
        '- **Physical health condition**: ALLOW minor non-experience requirements such as '
        '"সুস্বাস্থ্যের অধিকারী হতে হবে" or standard physical fitness/height conditions (record them in `other_conditions`).'
        if allow_health
        else "- **Physical health condition**: Exclude posts requiring special physical health/fitness conditions (put in `skipped_near_matches`)."
    )

    return f"""You are a careful, exact analyst reading a multi-page Bangladesh Government Job Circular PDF VISUALLY (image/page vision).

CRITICAL WARNINGS:
1. Read EVERY page visually from the rendered PDF pages. IGNORE any broken/garbled Bijoy OCR embedded text layers.
2. Bangladesh government circulars frequently have **multi-page tables** where a single post's `ক্রমিক নং` (serial number) starts on one page and continues on the next page (e.g., page 1 -> page 2 -> page 3) with additional unit/office/district rows.
   - ALWAYS merge ALL continuation rows belonging to the same `ক্রমিক নং` into ONE entry!
   - SUM the vacancy counts across every unit/row belonging to that `ক্রমিক নং` (double-check Bengali digits ০=0, ১=1, ২=2, ৩=3, ৪=4, ৫=5, ৬=6, ৭=7, ৮=8, ৯=9).
   - Combine ALL eligible districts/offices across all pages for that `ক্রমিক নং` in `eligible_districts_summary`.
   - Do NOT confuse a continuation row (blank `ক্রমিক নং` or repeated unit list) with a different post!
3. Read the exact organization header, online application URL (e.g., `https://pmgcc.teletalk.com.bd`), and application start/end dates & times from the circular (usually on pages 1 and/or the last few instruction pages).
4. **Do NOT guess years, numbers, or salary scales from memory!**
   - Read every Bengali digit directly from the page image: especially distinguish `০`/`৯`/`১`/`২`/`৬`/`৭` carefully (e.g. do NOT turn `২০২৬` into `২০২৩`, `২০২৭` into `২০২৪`, `৯` into `১`, or `২০` into `১০`).
   - Copy the EXACT salary scale printed in the circular image (for example, Bangladesh may use the 2026 payscale such as `২১,৮০০-৫১,৯০০/-` or `২০,৫০০-৪৯,৬০০/-` — never substitute an older 2015 payscale from memory).

EDUCATION MATCH PHRASES (match exact OR equivalent Bengali spelling/punctuation variations such as `কোন`/`কোনো`, `পরীক্ষায়`/`পরীক্ষায়`, `দ্বিতীয় বিভাগ বা সমমানের সিজিপিএ`, spacing differences):
{phrases_block}

SHORTLISTING RULES:
- **Include** a post in `shortlisted_posts` if its education column matches ANY phrase above (or equivalent Bengali spelling/punctuation for SSC / Secondary School Certificate or equivalent).
- **Do NOT confuse HSC with SSC**: `"উচ্চ মাধ্যমিক সার্টিফিকেট"` (Higher Secondary / HSC / Class 12) is strictly HIGHER than `"মাধ্যমিক স্কুল সার্টিফিকেট"` (SSC / Class 10) — NEVER match HSC posts as SSC!
- **Exclude** posts requiring ONLY Class 8 / JSC (`অষ্টম শ্রেণি বা জুনিয়র স্কুল সার্টিফিকেট`) unless SSC is specifically accepted. (Do NOT include pure Class 8 posts in `shortlisted_posts`, and you may omit them or only note borderline cases in `skipped_near_matches`.)
- **Exclude** posts strictly requiring higher degrees (e.g. HSC / এইচএসসি / স্নাতক / ডিপ্লোমা / মাস্টার্স only) unless SSC is accepted as an alternative.
- **Post keywords filter**: {keywords_block}
{exp_rule}
{health_rule}
{district_rule}
- If a post mentions an SSC match BUT has a computer typing/driving license/trade certificate/other restrictive mandatory requirement, use judgment: pure computer/driving/experience prerequisites that disqualify a general SSC candidate should go in `skipped_near_matches` (with clear reason). Minor clauses like "সুস্বাস্থ্যের অধিকারী হতে হবে" stay in `shortlisted_posts`.
- Set `circular_has_match` to `true` if `shortlisted_posts` has at least 1 item, otherwise `false`.

STRICT JSON OUTPUT ONLY (no markdown, no explanation):
Return a single valid JSON object matching this exact structure:
{{
  "organization": "exact organization name from circular header",
  "apply_url": "online application URL inside PDF (e.g. https://pmgcc.teletalk.com.bd) or null",
  "application_start": "start date & time string or null",
  "application_end": "deadline date & time string or null",
  "circular_has_match": true,
  "shortlisted_posts": [
    {{
      "serial_no": "ক্রমিক নং (e.g. ১)",
      "post_title": "exact post title in Bengali/English",
      "grade_and_scale": "e.g. গ্রেড-১৯, বেতনস্কেল: ২০,৫০০-৪৯,৬০০/-",
      "total_vacancies": "summed vacancy count across all units for this serial no",
      "education_exact_text": "exact Bengali education text read from the PDF image",
      "other_conditions": "e.g. সুস্বাস্থ্যের অধিকারী হতে হবে (or None)",
      "experience_required": false,
      "eligible_districts_summary": "concise list of eligible districts/offices",
      "eligible_units": [
        {{
          "unit_name": "unit/office name",
          "vacancies": "number",
          "scope": "all_districts | specific_districts | conditional_upazila",
          "eligible_districts_raw": "exact text of districts/upazilas from PDF",
          "user_eligibility": "eligible | conditional | not_eligible | unknown",
          "eligibility_note": "short reason (e.g. 'সকল জেলা প্রযোজ্য' or 'সুনামগঞ্জ জেলার শুধু মধ্যনগর ও ধর্মপাশা উপজেলা')"
        }}
      ],
      "matched_rule": "short reason why this post was shortlisted"
    }}
  ],
  "skipped_near_matches": [
    {{
      "serial_no": "ক্রমিক নং",
      "post_title": "post title",
      "skip_reason": "e.g. SSC matched but requires 3 years experience"
    }}
  ]
}}
"""


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def analyze_circular_pdf(
    pdf_path: str,
    requirements: dict[str, Any],
    *,
    model: Optional[str] = None,
    max_retries: int = 3,
) -> dict[str, Any]:
    """Send full PDF to Gemini multimodal API and return validated strict JSON dict."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is missing. Set it in .env (local) or GitHub Secrets (Actions)."
        )

    model_name = (model or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL).strip()
    file_size = os.path.getsize(pdf_path)
    prompt = build_prompt(requirements)

    client = genai.Client(api_key=api_key)
    uploaded_file = None

    try:
        if file_size <= INLINE_PDF_MAX_BYTES:
            with open(pdf_path, "rb") as f:
                pdf_bytes = f.read()
            pdf_part: Any = types.Part.from_bytes(
                data=pdf_bytes,
                mime_type="application/pdf",
            )
            logger.info(
                "Sending PDF inline (%.2f MB) to Gemini model '%s'...",
                file_size / (1024 * 1024),
                model_name,
            )
        else:
            logger.info(
                "Uploading large PDF (%.2f MB) via Gemini Files API for model '%s'...",
                file_size / (1024 * 1024),
                model_name,
            )
            uploaded_file = client.files.upload(
                file=pdf_path,
                config=types.UploadFileConfig(mime_type="application/pdf"),
            )
            pdf_part = uploaded_file

        config = types.GenerateContentConfig(
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=CircularExtraction,
        )

        last_exc: Optional[Exception] = None
        for attempt in range(1, max_retries + 1):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[pdf_part, prompt],
                    config=config,
                )
                raw_text = response.text or ""
                if not raw_text.strip():
                    raise ValueError("Gemini returned an empty response.")
                parsed_json = json.loads(_strip_code_fences(raw_text))
                validated = CircularExtraction.model_validate(parsed_json)
                result = validated.model_dump()
                # Enforce internal consistency of circular_has_match
                result["circular_has_match"] = len(result["shortlisted_posts"]) > 0
                return result
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                is_retryable = any(
                    tok in msg
                    for tok in ("429", "quota", "rate", "resource_exhausted", "503", "500", "timeout", "unavailable")
                )
                if attempt < max_retries and is_retryable:
                    wait = min(60.0, (2 ** attempt) * 4.0)
                    logger.warning(
                        "Gemini transient error (attempt %d/%d): %s; retrying in %.1fs",
                        attempt,
                        max_retries,
                        exc,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                if attempt < max_retries and isinstance(exc, (json.JSONDecodeError, ValueError)):
                    logger.warning(
                        "Gemini JSON parse/validation error (attempt %d/%d): %s; retrying...",
                        attempt,
                        max_retries,
                        exc,
                    )
                    time.sleep(2.0)
                    continue
                raise

        raise RuntimeError(f"Gemini PDF analysis failed after {max_retries} attempts: {last_exc}")
    finally:
        if uploaded_file is not None:
            try:
                client.files.delete(name=uploaded_file.name)
                logger.debug("Deleted temporary remote Gemini file %s", uploaded_file.name)
            except Exception as exc:
                logger.warning("Failed to delete remote Gemini file: %s", exc)
