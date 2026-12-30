"""Fetch live/today government jobs and PDF circulars from alljobs.teletalk.com.bd."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urljoin

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://alljobs.teletalk.com.bd"
MEDIA_BASE_URL = f"{BASE_URL}/media"
SEARCH_API_URL = f"{BASE_URL}/api/v1/published-jobs/search"
DETAIL_API_URL = f"{BASE_URL}/api/v1/govt-jobs/public-details"

API_PAGE_LIMIT = 20  # Backend silently caps limit at 20 per page
DEFAULT_TIMEOUT = 30
DEFAULT_DELAY = 2.0
MAX_RETRIES = 3

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": f"{BASE_URL}/jobs?keyword=&orgid=1",
}


@dataclass
class JobListingSummary:
    job_primary_id: int
    job_id: str
    job_title: str
    job_title_bn: str
    organization_id: int
    organization_name: str
    organization_name_bn: str
    organization_short_name: str
    published_date: Optional[str]
    deadline_date: Optional[str]
    application_site_url: Optional[str]
    job_page_url: str


@dataclass
class JobDetail:
    job_primary_id: int
    job_id: str
    job_title: str
    job_title_bn: str
    organization_id: int
    organization_name: str
    organization_name_bn: str
    organization_short_name: str
    advertisement_no: str
    published_date: Optional[str]
    deadline_date: Optional[str]
    apply_url: Optional[str]
    job_page_url: str
    pdf_url: Optional[str]


def normalize_http_url(raw: Optional[str]) -> Optional[str]:
    """Return a clean http(s) URL, or None if the field holds junk (e.g. an adv number)."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return cleaned
    return None


def build_pdf_url(advertisement_file: Optional[str]) -> Optional[str]:
    """Build absolute PDF URL from the API's relative `advertisement_file` path."""
    if not advertisement_file or not isinstance(advertisement_file, str):
        return None
    path = advertisement_file.strip()
    if not path:
        return None
    if path.lower().startswith("http://") or path.lower().startswith("https://"):
        return path
    return urljoin(f"{MEDIA_BASE_URL}/", path.lstrip("/"))


def build_job_page_url(organization_id: int, job_primary_id: int) -> str:
    """Build the verified SPA job detail page URL."""
    return f"{BASE_URL}/jobs/government/{organization_id}?jobId={job_primary_id}"


class AllJobsFetcher:
    """Rate-limited REST client for alljobs.teletalk.com.bd."""

    def __init__(
        self,
        delay_seconds: float = DEFAULT_DELAY,
        timeout_seconds: int = DEFAULT_TIMEOUT,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self._last_request_ts = 0.0

    def _sleep_if_needed(self) -> None:
        if self.delay_seconds <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if self._last_request_ts > 0 and elapsed < self.delay_seconds:
            time.sleep(self.delay_seconds - elapsed)

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        stream: bool = False,
        accept: Optional[str] = None,
    ) -> requests.Response:
        headers = {"Accept": accept} if accept else None
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._sleep_if_needed()
            try:
                resp = self.session.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout_seconds,
                    stream=stream,
                )
                self._last_request_ts = time.monotonic()
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    wait = min(30.0, (2 ** attempt) * 1.5)
                    logger.warning(
                        "HTTP %s for %s (attempt %d/%d); retrying in %.1fs",
                        resp.status_code,
                        url,
                        attempt,
                        self.max_retries,
                        wait,
                    )
                    resp.close()
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                self._last_request_ts = time.monotonic()
                last_exc = exc
                if attempt < self.max_retries:
                    wait = min(30.0, (2 ** attempt) * 1.5)
                    logger.warning(
                        "Request error for %s (attempt %d/%d): %s; retrying in %.1fs",
                        url,
                        attempt,
                        self.max_retries,
                        exc,
                        wait,
                    )
                    time.sleep(wait)
                else:
                    raise
        raise RuntimeError(f"Failed request to {url}: {last_exc}")

    def fetch_listings(
        self,
        mode: str = "daily",
        max_jobs: Optional[int] = None,
    ) -> list[JobListingSummary]:
        """Fetch job listings for `daily` (Posted Today) or `backfill` (all Live Jobs)."""
        if mode not in {"daily", "backfill"}:
            raise ValueError(f"Unsupported mode: {mode!r} (expected 'daily' or 'backfill')")

        results: list[JobListingSummary] = []
        seen_ids: set[int] = set()
        page = 1
        total_reported: Optional[int] = None

        while True:
            params: dict[str, Any] = {
                "page": page,
                "limit": API_PAGE_LIMIT,
                "org": 1,
            }
            if mode == "daily":
                params["posted"] = "YES"

            logger.info("Fetching %s listing page %d...", mode, page)
            resp = self._request_with_retry("GET", SEARCH_API_URL, params=params)
            payload = resp.json()

            if total_reported is None:
                total_reported = int(payload.get("count") or 0)
                logger.info("API reported %d total %s government job(s).", total_reported, mode)

            rows = payload.get("govtJobs") or []
            if not rows:
                break

            for row in rows:
                primary_id = int(row["job_primary_id"])
                if primary_id in seen_ids:
                    continue
                seen_ids.add(primary_id)
                org_id = int(row.get("organization_id") or 0)
                results.append(
                    JobListingSummary(
                        job_primary_id=primary_id,
                        job_id=str(row.get("job_id") or f"GJOB{primary_id}"),
                        job_title=str(row.get("job_title") or "").strip(),
                        job_title_bn=str(row.get("job_title_bn") or "").strip(),
                        organization_id=org_id,
                        organization_name=str(row.get("org_name") or "").strip(),
                        organization_name_bn=str(row.get("org_name_bn") or "").strip(),
                        organization_short_name=str(row.get("short_name") or "").strip(),
                        published_date=row.get("published_date"),
                        deadline_date=row.get("deadline_date"),
                        application_site_url=normalize_http_url(row.get("application_site_url")),
                        job_page_url=build_job_page_url(org_id, primary_id),
                    )
                )
                if max_jobs and len(results) >= max_jobs:
                    logger.info("Reached --max-jobs=%d limit.", max_jobs)
                    return results

            if len(rows) < API_PAGE_LIMIT:
                break
            if total_reported is not None and page * API_PAGE_LIMIT >= total_reported:
                break
            page += 1

        logger.info("Collected %d unique %s job listing(s).", len(results), mode)
        return results

    def fetch_job_detail(self, summary: JobListingSummary) -> JobDetail:
        """Fetch full detail record for a single government job."""
        resp = self._request_with_retry(
            "GET",
            DETAIL_API_URL,
            params={"id": summary.job_primary_id},
        )
        payload = resp.json()
        details = payload.get("details") or {}
        org = details.get("job_utilities_govtorganization") or {}

        org_id = int(org.get("id") or summary.organization_id or 0)
        org_name = str(org.get("name") or summary.organization_name or "").strip()
        org_name_bn = str(org.get("name_bn") or summary.organization_name_bn or "").strip()
        org_short = str(org.get("short_name") or summary.organization_short_name or "").strip()

        apply_url = (
            normalize_http_url(details.get("application_site"))
            or normalize_http_url(details.get("job_source"))
            or summary.application_site_url
        )
        pdf_url = build_pdf_url(details.get("advertisement_file"))
        adv_no = str(details.get("advertisement_no") or "").strip()

        return JobDetail(
            job_primary_id=summary.job_primary_id,
            job_id=str(details.get("job_id") or summary.job_id),
            job_title=str(details.get("job_title") or summary.job_title).strip(),
            job_title_bn=str(details.get("job_title_bn") or summary.job_title_bn).strip(),
            organization_id=org_id,
            organization_name=org_name,
            organization_name_bn=org_name_bn,
            organization_short_name=org_short,
            advertisement_no=adv_no,
            published_date=details.get("published_date") or summary.published_date,
            deadline_date=details.get("deadline_date") or summary.deadline_date,
            apply_url=apply_url,
            job_page_url=build_job_page_url(org_id, summary.job_primary_id),
            pdf_url=pdf_url,
        )

    def head_pdf_metadata(self, pdf_url: str) -> tuple[Optional[int], Optional[str]]:
        """Return (content_length_bytes, etag) via HEAD without downloading the PDF."""
        try:
            resp = self._request_with_retry("HEAD", pdf_url, accept="application/pdf,*/*")
            raw_len = resp.headers.get("Content-Length")
            content_length = int(raw_len) if raw_len and raw_len.isdigit() else None
            etag = resp.headers.get("ETag")
            return content_length, etag
        except Exception as exc:
            logger.warning("HEAD metadata check failed for %s: %s", pdf_url, exc)
            return None, None

    def download_pdf_temp(self, pdf_url: str, max_bytes: int = 50 * 1024 * 1024) -> tuple[str, str, int]:
        """Download PDF to a temporary file; caller must delete the returned path.

        Returns (temp_file_path, sha256_hex, size_bytes).
        """
        resp = self._request_with_retry(
            "GET",
            pdf_url,
            stream=True,
            accept="application/pdf,*/*",
        )
        hasher = hashlib.sha256()
        total = 0
        tmp_path = ""
        first_chunk = True
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="bdjob_circular_", suffix=".pdf")
            with os.fdopen(fd, "wb") as out_f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    if first_chunk:
                        first_chunk = False
                        if not chunk.lstrip().startswith(b"%PDF"):
                            raise ValueError(f"Downloaded file from {pdf_url} is not a valid PDF header.")
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"PDF exceeds max allowed size ({max_bytes} bytes): {pdf_url}")
                    hasher.update(chunk)
                    out_f.write(chunk)
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
        finally:
            resp.close()

        return tmp_path, hasher.hexdigest(), total
