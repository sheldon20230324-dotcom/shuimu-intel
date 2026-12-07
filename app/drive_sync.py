from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

from app.db import IntelDB
from app.parser import ingest_raw_report_lossless

logger = logging.getLogger("shuimu.drive_sync")

DRIVE_SYNC_DIR = Path("/opt/data/shuimu-intel/drive_sync")
PROCESSED_STATE_FILE = Path("/opt/data/shuimu-intel/drive_processed.json")
RCLONE_REMOTE = "shuimu_gdrive:"


def _load_processed() -> set[str]:
    if not PROCESSED_STATE_FILE.exists():
        return set()
    try:
        return set(json.loads(PROCESSED_STATE_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_processed(done: set[str]) -> None:
    PROCESSED_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROCESSED_STATE_FILE.write_text(
        json.dumps(sorted(done), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def pull_from_gdrive() -> int:
    """Run rclone copy from shuimu_gdrive: into local VPS sync folder (auto-exporting Google Docs as .md)."""
    DRIVE_SYNC_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        "rclone",
        "copy",
        RCLONE_REMOTE,
        str(DRIVE_SYNC_DIR),
        "--drive-export-formats",
        "md,txt",
        "--include",
        "*.md",
        "--include",
        "*.txt",
        "--include",
        "*.json",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        logger.error("rclone copy failed (rc=%d): %s", res.returncode, res.stderr[:400])
        raise RuntimeError(f"rclone copy failed: {res.stderr[:200]}")
    files = sorted(list(DRIVE_SYNC_DIR.rglob("*.md")) + list(DRIVE_SYNC_DIR.rglob("*.txt")))
    logger.info("rclone sync complete: %d markdown/text files on disk", len(files))
    return len(files)


def _infer_origin_and_label(path: Path) -> tuple[str, str]:
    parent = path.parent.name
    is_gemini = "gemini" in parent.lower() or "gemini" in path.name.lower()
    origin = "gemini" if is_gemini else "grok"
    prefix = "Gemini" if is_gemini else "GrokBot"
    if "宏观" in parent or "macro" in path.name.lower():
        return origin, f"{prefix} · {parent or '宏观与信号'}"
    if "AI" in parent or "ai" in path.name.lower() or "羊毛" in parent:
        return origin, f"{prefix} · {parent or 'AI动态与羊毛'}"
    if "KOL" in parent or "kol" in path.name.lower():
        return origin, f"{prefix} · {parent or 'KOL猎头'}"
    return origin, f"{prefix} · {parent}"


async def sync_and_clean_drive_reports(db: IntelDB, max_files: int = 30) -> dict[str, Any]:
    total_on_disk = pull_from_gdrive()
    processed = _load_processed()

    # Sort chronologically by filename so newest reports update sentiment last
    all_files = sorted(
        list(DRIVE_SYNC_DIR.rglob("*.md")) + list(DRIVE_SYNC_DIR.rglob("*.txt")),
        key=lambda p: p.name,
    )
    pending = [p for p in all_files if str(p.relative_to(DRIVE_SYNC_DIR)) not in processed]
    if max_files > 0:
        pending = pending[:max_files]

    logger.info("Drive reports: total=%d, already_processed=%d, pending=%d", total_on_disk, len(processed), len(pending))

    files_ok = 0
    files_err = 0
    total_items = 0
    total_kols = 0

    for idx, fpath in enumerate(pending, 1):
        rel = str(fpath.relative_to(DRIVE_SYNC_DIR))
        origin, label = _infer_origin_and_label(fpath)
        try:
            text = fpath.read_text(encoding="utf-8").strip()
            if len(text) < 30:
                processed.add(rel)
                _save_processed(processed)
                continue
            res = ingest_raw_report_lossless(
                raw_text=text,
                source_origin=origin,
                source_label=label,
                db=db,
            )
            processed.add(rel)
            _save_processed(processed)
            files_ok += 1
            total_items += int(res.get("items_created", 0))
            total_kols += int(res.get("kols_created", 0))
            logger.info(
                "[Drive %d/%d] Cleaned %s -> +%d items, +%d kols",
                idx, len(pending), rel, res.get("items_created", 0), res.get("kols_created", 0),
            )
        except Exception as exc:
            files_err += 1
            logger.error("[Drive %d/%d] Failed %s: %r", idx, len(pending), rel, exc)

    return {
        "total_on_disk": total_on_disk,
        "pending_found": len(pending),
        "files_ok": files_ok,
        "files_err": files_err,
        "items_created": total_items,
        "kols_created": total_kols,
    }
