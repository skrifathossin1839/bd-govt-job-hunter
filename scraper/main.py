"""CLI entry point for the Bangladesh Government Job Circular Hunter.

Usage:
  python scraper/main.py --mode daily
  python scraper/main.py --mode backfill
  python scraper/main.py --mode daily --dry-run
  python scraper/main.py --test-pdf-url "https://alljobs.teletalk.com.bd/media/..."
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

# Ensure repo root is on sys.path whether invoked as `python scraper/main.py` or `python -m scraper.main`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scraper.fetcher import AllJobsFetcher, DEFAULT_DELAY, normalize_http_url
from scraper.pdf_reader import analyze_circular_pdf
from scraper.storage import (
    check_seen_before_download,
    check_seen_by_hash,
    compute_status,
    count_active_posts,
    load_jobs,
    load_requirements,
    load_seen_pdfs,
    mark_pdf_seen,
    now_bst_iso,
    refresh_job_statuses,
    save_jobs,
    save_last_run,
    save_seen_pdfs,
    send_telegram_alert,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bdjob_hunter")


def build_saved_entry(
    *,
    extraction: dict[str, Any],
    entry_id: str,
    pdf_url: str,
    job_page_url: Optional[str],
    fallback_org: str = "",
    fallback_apply_url: Optional[str] = None,
    deadline_iso: Optional[str] = None,
    advertisement_no: str = "",
    sha256_hex: str = "",
) -> dict[str, Any]:
    """Combine Gemini strict extraction dict with tracking metadata for data/jobs.json."""
    org = (extraction.get("organization") or "").strip() or fallback_org
    apply_url = normalize_http_url(extraction.get("apply_url")) or normalize_http_url(fallback_apply_url)
    return {
        "id": entry_id,
        "organization": org,
        "apply_url": apply_url,
        "application_start": extraction.get("application_start"),
        "application_end": extraction.get("application_end"),
        "deadline_iso": deadline_iso,
        "advertisement_no": advertisement_no,
        "circular_has_match": bool(extraction.get("shortlisted_posts")),
        "shortlisted_posts": extraction.get("shortlisted_posts") or [],
        "skipped_near_matches": extraction.get("skipped_near_matches") or [],
        "pdf_url": pdf_url,
        "job_page_url": job_page_url,
        "pdf_sha256": sha256_hex,
        "discovered_at": now_bst_iso(),
        "status": compute_status(deadline_iso),
    }


def upsert_job_entry(jobs: list[dict[str, Any]], new_entry: dict[str, Any]) -> None:
    """Replace an existing circular entry by id or pdf_sha256, otherwise append."""
    for idx, existing in enumerate(jobs):
        same_id = existing.get("id") == new_entry.get("id")
        same_hash = (
            bool(new_entry.get("pdf_sha256"))
            and existing.get("pdf_sha256") == new_entry.get("pdf_sha256")
        )
        if same_id or same_hash:
            new_entry["discovered_at"] = existing.get("discovered_at") or new_entry["discovered_at"]
            jobs[idx] = new_entry
            return
    jobs.append(new_entry)


def run_test_pdf(args: argparse.Namespace) -> int:
    requirements = load_requirements()
    fetcher = AllJobsFetcher(delay_seconds=args.delay)
    pdf_url = args.test_pdf_url.strip()
    errors: list[str] = []

    logger.info("Downloading test PDF: %s", pdf_url)
    tmp_path = ""
    try:
        tmp_path, sha256_hex, size_bytes = fetcher.download_pdf_temp(pdf_url)
        logger.info("Downloaded %.2f MB (sha256=%s...)", size_bytes / (1024 * 1024), sha256_hex[:12])
        extraction = analyze_circular_pdf(tmp_path, requirements)
    except Exception as exc:
        logger.error("Test PDF failed: %s", exc)
        return 1
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
                logger.info("Deleted temporary test PDF.")
            except OSError:
                pass

    entry = build_saved_entry(
        extraction=extraction,
        entry_id=args.test_id or f"test-{sha256_hex[:10]}",
        pdf_url=pdf_url,
        job_page_url=args.test_job_page_url,
        fallback_org=args.test_org or "",
        fallback_apply_url=args.test_apply_url,
        deadline_iso=args.test_deadline_iso,
        advertisement_no=args.test_adv_no or "",
        sha256_hex=sha256_hex,
    )

    import json
    print(json.dumps(entry, ensure_ascii=False, indent=2))

    if args.save_to_jobs:
        jobs = load_jobs()
        seen = load_seen_pdfs()
        refresh_job_statuses(jobs)
        upsert_job_entry(jobs, entry)
        mark_pdf_seen(
            seen,
            pdf_url=pdf_url,
            sha256_hex=sha256_hex,
            org_id=args.test_org_id or 0,
            advertisement_no=args.test_adv_no or "",
            content_length=size_bytes,
            circular_has_match=entry["circular_has_match"],
        )
        save_jobs(jobs)
        save_seen_pdfs(seen)
        active_circs, active_posts = count_active_posts(jobs)
        save_last_run(
            {
                "last_checked": now_bst_iso(),
                "mode": "test-pdf",
                "status": "success",
                "jobs_listed": 1,
                "detail_pages_checked": 1,
                "unique_new_pdfs_scanned": 1,
                "pdfs_skipped_cached": 0,
                "new_matches_found": len(entry["shortlisted_posts"]),
                "total_active_circulars": active_circs,
                "total_active_posts": active_posts,
                "errors": errors,
            }
        )
        logger.info("Saved test PDF result to data/jobs.json and updated data/last_run.json.")

    return 0


def run_scan(args: argparse.Namespace) -> int:
    mode = args.mode
    dry_run = bool(args.dry_run)
    max_new_pdfs: Optional[int] = args.max_new_pdfs
    max_jobs: Optional[int] = args.max_jobs

    requirements = load_requirements()
    fetcher = AllJobsFetcher(delay_seconds=args.delay)
    jobs = load_jobs()
    seen = load_seen_pdfs()
    errors: list[str] = []

    if not dry_run:
        refresh_job_statuses(jobs)

    # Track org+adv keys seen *within this single run* too (for dry-run visibility!)
    run_seen_urls: set[str] = set()
    run_seen_org_adv: set[str] = set()

    detail_pages_checked = 0
    unique_new_pdfs_scanned = 0
    pdfs_skipped_cached = 0
    new_matched_entries: list[dict[str, Any]] = []
    new_posts_count = 0

    try:
        listings = fetcher.fetch_listings(mode=mode, max_jobs=max_jobs)
    except Exception as exc:
        msg = f"Listing fetch failed ({mode}): {exc}"
        logger.error(msg)
        errors.append(msg)
        if not dry_run:
            active_circs, active_posts = count_active_posts(jobs)
            save_last_run(
                {
                    "last_checked": now_bst_iso(),
                    "mode": mode,
                    "status": "error",
                    "jobs_listed": 0,
                    "detail_pages_checked": 0,
                    "unique_new_pdfs_scanned": 0,
                    "pdfs_skipped_cached": 0,
                    "new_matches_found": 0,
                    "total_active_circulars": active_circs,
                    "total_active_posts": active_posts,
                    "errors": errors,
                }
            )
        return 1

    # Local quick cache of (org_id, adv_no) -> already fetched/skipped?
    # Note: we still check HEAD content_length once per (org_id, adv_no) in case an org
    # reused an adv_no with a different revised PDF!
    for idx, summary in enumerate(listings, start=1):
        if max_new_pdfs is not None and unique_new_pdfs_scanned >= max_new_pdfs:
            logger.info("Reached --max-new-pdfs=%d limit; stopping scan.", max_new_pdfs)
            break

        try:
            detail = fetcher.fetch_job_detail(summary)
            detail_pages_checked += 1
        except Exception as exc:
            msg = f"Detail fetch failed for {summary.job_id} ({summary.job_primary_id}): {exc}"
            logger.error(msg)
            errors.append(msg)
            continue

        if not detail.pdf_url:
            logger.info("[%d/%d] %s — no PDF attached, skipping.", idx, len(listings), detail.job_id)
            continue

        # Layer 1: exact URL cache
        if detail.pdf_url in seen["urls"] or detail.pdf_url in run_seen_urls:
            pdfs_skipped_cached += 1
            logger.info("[%d/%d] %s — PDF URL already cached, skipping.", idx, len(listings), detail.job_id)
            continue

        # Layer 2: HEAD metadata check for re-uploaded copies of the same circular
        content_length, _etag = fetcher.head_pdf_metadata(detail.pdf_url)
        adv_key = (
            f"{detail.organization_id}|{detail.advertisement_no.strip().lower().replace(' ', '')}|{content_length}"
            if detail.organization_id and detail.advertisement_no and content_length is not None
            else None
        )
        cache_reason = check_seen_before_download(
            seen,
            detail.pdf_url,
            detail.organization_id,
            detail.advertisement_no,
            content_length,
        )
        if cache_reason or (adv_key and adv_key in run_seen_org_adv):
            pdfs_skipped_cached += 1
            run_seen_urls.add(detail.pdf_url)
            logger.info(
                "[%d/%d] %s (%s) — same circular already seen (%s, %s bytes), skipping download.",
                idx,
                len(listings),
                detail.job_id,
                detail.organization_short_name or detail.organization_name,
                cache_reason or "seen_this_run",
                content_length,
            )
            continue

        if dry_run:
            unique_new_pdfs_scanned += 1
            run_seen_urls.add(detail.pdf_url)
            if adv_key:
                run_seen_org_adv.add(adv_key)
            logger.info(
                "[DRY RUN] [%d/%d] NEW UNIQUE PDF: %s | %s | adv=%s | size=%s | %s",
                idx,
                len(listings),
                detail.job_id,
                detail.organization_name,
                detail.advertisement_no or "N/A",
                content_length,
                detail.pdf_url,
            )
            continue

        # Download temporarily -> Layer 3 SHA-256 check -> Gemini multimodal scan -> ALWAYS delete temp PDF
        tmp_path = ""
        try:
            logger.info(
                "[%d/%d] Downloading NEW PDF for %s (%s)...",
                idx,
                len(listings),
                detail.job_id,
                detail.organization_short_name or detail.organization_name,
            )
            tmp_path, sha256_hex, actual_size = fetcher.download_pdf_temp(detail.pdf_url)

            if check_seen_by_hash(seen, sha256_hex):
                pdfs_skipped_cached += 1
                logger.info(
                    "[%d/%d] %s — duplicate PDF bytes (sha256=%s...), caching URL & skipping Gemini.",
                    idx,
                    len(listings),
                    detail.job_id,
                    sha256_hex[:12],
                )
                existing_meta = seen["hashes"].get(sha256_hex, {})
                mark_pdf_seen(
                    seen,
                    pdf_url=detail.pdf_url,
                    sha256_hex=sha256_hex,
                    org_id=detail.organization_id,
                    advertisement_no=detail.advertisement_no,
                    content_length=actual_size,
                    circular_has_match=bool(existing_meta.get("circular_has_match", False)),
                )
                save_seen_pdfs(seen)
                continue

            extraction = analyze_circular_pdf(tmp_path, requirements)
            unique_new_pdfs_scanned += 1
            run_seen_urls.add(detail.pdf_url)
            if adv_key:
                run_seen_org_adv.add(adv_key)

            has_match = bool(extraction.get("shortlisted_posts"))
            has_near = bool(extraction.get("skipped_near_matches"))

            mark_pdf_seen(
                seen,
                pdf_url=detail.pdf_url,
                sha256_hex=sha256_hex,
                org_id=detail.organization_id,
                advertisement_no=detail.advertisement_no,
                content_length=actual_size,
                circular_has_match=has_match,
            )
            save_seen_pdfs(seen)

            # Save circular if it has shortlisted posts OR skipped near-matches so user never misses a near-match
            if has_match or has_near:
                entry = build_saved_entry(
                    extraction=extraction,
                    entry_id=f"{detail.job_id}-{sha256_hex[:8]}",
                    pdf_url=detail.pdf_url,
                    job_page_url=detail.job_page_url,
                    fallback_org=detail.organization_name,
                    fallback_apply_url=detail.apply_url,
                    deadline_iso=detail.deadline_date,
                    advertisement_no=detail.advertisement_no,
                    sha256_hex=sha256_hex,
                )
                upsert_job_entry(jobs, entry)
                save_jobs(jobs)
                if has_match:
                    new_matched_entries.append(entry)
                    new_posts_count += len(entry["shortlisted_posts"])
                logger.info(
                    "Saved %s: %d shortlisted, %d skipped near-match(es).",
                    entry["organization"],
                    len(entry["shortlisted_posts"]),
                    len(entry["skipped_near_matches"]),
                )
            else:
                logger.info(
                    "No SSC match in %s (%s); cached as seen.",
                    detail.job_id,
                    detail.organization_name,
                )
        except Exception as exc:
            msg = f"Processing failed for {detail.job_id} ({detail.pdf_url}): {exc}"
            logger.error(msg)
            errors.append(msg)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    if not dry_run:
        save_jobs(jobs)
        save_seen_pdfs(seen)
        active_circs, active_posts = count_active_posts(jobs)
        status = "success" if not errors else ("partial" if unique_new_pdfs_scanned > 0 or pdfs_skipped_cached > 0 else "error")
        save_last_run(
            {
                "last_checked": now_bst_iso(),
                "mode": mode,
                "status": status,
                "jobs_listed": len(listings),
                "detail_pages_checked": detail_pages_checked,
                "unique_new_pdfs_scanned": unique_new_pdfs_scanned,
                "pdfs_skipped_cached": pdfs_skipped_cached,
                "new_matches_found": new_posts_count,
                "total_active_circulars": active_circs,
                "total_active_posts": active_posts,
                "errors": errors,
            }
        )
        if new_matched_entries:
            send_telegram_alert(new_matched_entries)
    else:
        logger.info(
            "[DRY RUN SUMMARY] listed=%d, detail_checked=%d, unique_new_pdfs=%d, skipped_cached=%d, errors=%d",
            len(listings),
            detail_pages_checked,
            unique_new_pdfs_scanned,
            pdfs_skipped_cached,
            len(errors),
        )

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bangladesh Government Job Circular Hunter")
    parser.add_argument(
        "--mode",
        choices=["daily", "backfill"],
        default="daily",
        help="Scan Posted Today ('daily', default) or all Live Jobs ('backfill').",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="Seconds to sleep between HTTP requests (default: 2.0).",
    )
    parser.add_argument("--max-jobs", type=int, default=None, help="Optional cap on jobs fetched.")
    parser.add_argument("--max-new-pdfs", type=int, default=None, help="Optional cap on unique new PDFs scanned.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch & deduplicate without calling Gemini or saving.")
    parser.add_argument("--test-pdf-url", type=str, default=None, help="Directly analyze a single circular PDF URL.")
    parser.add_argument("--test-job-page-url", type=str, default=None)
    parser.add_argument("--test-org", type=str, default=None)
    parser.add_argument("--test-org-id", type=int, default=0)
    parser.add_argument("--test-apply-url", type=str, default=None)
    parser.add_argument("--test-deadline-iso", type=str, default=None)
    parser.add_argument("--test-adv-no", type=str, default=None)
    parser.add_argument("--test-id", type=str, default=None)
    parser.add_argument("--save-to-jobs", action="store_true", help="Save --test-pdf-url result into data/jobs.json.")
    return parser.parse_args()


def main() -> int:
    load_dotenv(REPO_ROOT / ".env")
    args = parse_args()
    if args.test_pdf_url:
        return run_test_pdf(args)
    return run_scan(args)


if __name__ == "__main__":
    raise SystemExit(main())
