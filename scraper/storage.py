"""Persistent JSON storage, 3-layer PDF caching, expiry refresh, and Telegram alerts."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "requirements.json"
DATA_DIR = ROOT_DIR / "data"
JOBS_PATH = DATA_DIR / "jobs.json"
SEEN_PDFS_PATH = DATA_DIR / "seen_pdfs.json"
LAST_RUN_PATH = DATA_DIR / "last_run.json"

BST = timezone(timedelta(hours=6), name="BST")


def now_bst_iso() -> str:
    return datetime.now(BST).isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read %s (%s); using default.", path, exc)
        return default


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def load_requirements(path: Path = CONFIG_PATH) -> dict[str, Any]:
    req = load_json(path, {})
    if not isinstance(req, dict) or not req.get("education_match_phrases"):
        raise ValueError(f"Invalid or missing requirements config at {path}")
    return req


def load_jobs() -> list[dict[str, Any]]:
    data = load_json(JOBS_PATH, [])
    return data if isinstance(data, list) else []


def save_jobs(jobs: list[dict[str, Any]]) -> None:
    save_json_atomic(JOBS_PATH, jobs)


def load_seen_pdfs() -> dict[str, Any]:
    default = {"urls": {}, "org_adv_keys": {}, "hashes": {}}
    data = load_json(SEEN_PDFS_PATH, default)
    if not isinstance(data, dict):
        return default
    data.setdefault("urls", {})
    data.setdefault("org_adv_keys", {})
    data.setdefault("hashes", {})
    return data


def save_seen_pdfs(seen: dict[str, Any]) -> None:
    save_json_atomic(SEEN_PDFS_PATH, seen)


def save_last_run(summary: dict[str, Any]) -> None:
    save_json_atomic(LAST_RUN_PATH, summary)


def make_org_adv_key(org_id: int, advertisement_no: str, content_length: Optional[int]) -> Optional[str]:
    """Fingerprint same-circular re-uploads (different timestamp filenames, identical adv_no + size)."""
    adv_clean = re.sub(r"\s+", "", (advertisement_no or "").strip().lower())
    if not org_id or not adv_clean or content_length is None:
        return None
    return f"{org_id}|{adv_clean}|{content_length}"


def check_seen_before_download(
    seen: dict[str, Any],
    pdf_url: str,
    org_id: int,
    advertisement_no: str,
    content_length: Optional[int],
) -> Optional[str]:
    """Return reason string if this PDF was already scanned (without downloading it)."""
    if pdf_url in seen["urls"]:
        return "exact_url_cached"
    key = make_org_adv_key(org_id, advertisement_no, content_length)
    if key and key in seen["org_adv_keys"]:
        return "org_adv_size_cached"
    return None


def check_seen_by_hash(seen: dict[str, Any], sha256_hex: str) -> bool:
    return sha256_hex in seen["hashes"]


def mark_pdf_seen(
    seen: dict[str, Any],
    *,
    pdf_url: str,
    sha256_hex: str,
    org_id: int,
    advertisement_no: str,
    content_length: Optional[int],
    circular_has_match: bool,
) -> None:
    checked_at = now_bst_iso()
    seen["urls"][pdf_url] = {
        "sha256": sha256_hex,
        "org_id": org_id,
        "adv_no": advertisement_no,
        "content_length": content_length,
        "checked_at": checked_at,
        "circular_has_match": circular_has_match,
    }
    key = make_org_adv_key(org_id, advertisement_no, content_length)
    if key:
        seen["org_adv_keys"][key] = {
            "sha256": sha256_hex,
            "primary_pdf_url": pdf_url,
            "checked_at": checked_at,
            "circular_has_match": circular_has_match,
        }
    if sha256_hex not in seen["hashes"]:
        seen["hashes"][sha256_hex] = {
            "primary_pdf_url": pdf_url,
            "org_id": org_id,
            "adv_no": advertisement_no,
            "content_length": content_length,
            "checked_at": checked_at,
            "circular_has_match": circular_has_match,
        }


def parse_deadline_dt(deadline_iso: Optional[str]) -> Optional[datetime]:
    if not deadline_iso or not isinstance(deadline_iso, str):
        return None
    cleaned = deadline_iso.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BST)
        return dt.astimezone(BST)
    except ValueError:
        return None


def compute_status(deadline_iso: Optional[str], now_dt: Optional[datetime] = None) -> str:
    dt = parse_deadline_dt(deadline_iso)
    if dt is None:
        return "active"
    ref = now_dt or datetime.now(BST)
    return "expired" if dt < ref else "active"


def refresh_job_statuses(jobs: list[dict[str, Any]]) -> int:
    """Update `active`/`expired` status on all saved circulars based on current BST time."""
    now_dt = datetime.now(BST)
    changed = 0
    for entry in jobs:
        new_status = compute_status(entry.get("deadline_iso"), now_dt)
        if entry.get("status") != new_status:
            entry["status"] = new_status
            changed += 1
    return changed


def count_active_posts(jobs: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (active_circulars_with_matches, total_active_shortlisted_posts)."""
    active_circs = 0
    active_posts = 0
    for entry in jobs:
        if entry.get("status") == "active" and entry.get("shortlisted_posts"):
            active_circs += 1
            active_posts += len(entry["shortlisted_posts"])
    return active_circs, active_posts


def send_telegram_alert(new_entries: list[dict[str, Any]]) -> bool:
    """Send optional Telegram alert for newly shortlisted circulars if env vars are configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or not new_entries:
        return False

    lines: list[str] = ["🔔 New BD Govt Job Circular Match(es):"]
    for entry in new_entries:
        posts = entry.get("shortlisted_posts") or []
        if not posts:
            continue
        org = entry.get("organization") or "Unknown Organization"
        deadline = entry.get("application_end") or entry.get("deadline_iso") or "Check PDF"
        lines.append(f"\n🏢 {org}")
        lines.append(f"⏳ Deadline: {deadline}")
        for p in posts:
            lines.append(
                f"  • [{p.get('serial_no', '?')}] {p.get('post_title', '')} "
                f"(Vacancy: {p.get('total_vacancies', '?')})"
            )
        if entry.get("pdf_url"):
            lines.append(f"📄 PDF: {entry['pdf_url']}")
        if entry.get("apply_url"):
            lines.append(f"🌐 Apply: {entry['apply_url']}")

    message = "\n".join(lines)
    # Telegram message limit is 4096 characters; chunk cleanly
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = [message[i : i + 3900] for i in range(0, len(message), 3900)]
    ok = True
    for chunk in chunks:
        try:
            resp = requests.post(
                api_url,
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
            resp.raise_for_status()
        except Exception as exc:
            logger.error("Telegram alert failed: %s", exc)
            ok = False
    return ok
