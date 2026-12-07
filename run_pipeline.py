from __future__ import annotations

import asyncio
import logging

from app.collectors import collect_all_public
from app.db import IntelDB, utc_now_iso
from app.drive_sync import sync_and_clean_drive_reports
from app.parser import generate_daily_top5_rule, ingest_public_batch_lossless

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("shuimu.pipeline")


async def run_once() -> None:
    db = IntelDB()

    # 1. Sync & losslessly parse GrokBot reports from Google Drive (rclone, 0 LLM calls)
    try:
        drive_res = await sync_and_clean_drive_reports(db)
        logger.info("Drive lossless sync finished: %s", drive_res)
    except Exception as exc:
        logger.error("Drive sync skipped/failed: %r", exc)

    # 2. Collect & losslessly ingest free public API/RSS sources (0 LLM calls)
    logger.info("Starting scheduled public collection (lossless mode)...")
    raw_items, pulse = await collect_all_public()
    logger.info("Collected %d raw items, %d market pulse entries", len(raw_items), len(pulse))

    if pulse:
        db.upsert_pulse(pulse)

    ingest_res = ingest_public_batch_lossless(raw_items, db)
    db.set_setting("last_auto_run", utc_now_iso())
    db.log_ingest(
        source_origin="public_auto",
        source_label="定时免费公开源无损采集(GitHub/HN/RSS/YouTube/行情)",
        raw_preview=f"抓取原始 {len(raw_items)} 条，行情脉搏 {len(pulse)} 项",
        items_created=ingest_res["created"],
        kols_created=0,
        status="ok" if ingest_res["errors"] == 0 else "partial",
    )
    logger.info("Public lossless ingest finished: %s", ingest_res)

    # 3. Refresh Daily Top 5 using deterministic balanced rule engine (0 LLM calls)
    try:
        top5_res = generate_daily_top5_rule(db)
        logger.info("Daily Top 5 refreshed: %s", top5_res)
    except Exception as exc:
        logger.error("Daily Top 5 refresh failed: %r", exc)


if __name__ == "__main__":
    asyncio.run(run_once())
