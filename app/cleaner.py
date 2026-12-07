from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

import httpx

from app.config import (
    GEMINI_API_KEY,
    GEMINI_BASE_URL,
    GEMINI_FALLBACK_MODEL,
    GEMINI_MODEL,
    LLM_PROVIDER,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OPENAI_MODEL,
)
from app.db import IntelDB, make_fingerprint, utc_now_iso

logger = logging.getLogger("shuimu.cleaner")

VALID_CATEGORIES = {"macro", "ai_dev", "deep_report", "deals"}
VALID_BADGES = {"官方一手实锤", "多源交叉印证", "社区实测反馈", "大V个人推演"}
VALID_SENTIMENTS = {"bullish", "bearish", "neutral", "divergent"}


def _extract_json(text: str) -> Any:
    text = (text or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


async def _call_gemini_json(prompt: str, system_instruction: str) -> Any:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    models = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models.append(GEMINI_FALLBACK_MODEL)

    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    last_err: Exception | None = None
    timeout = httpx.Timeout(90.0, connect=15.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in models:
            url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
            for attempt in range(2):
                try:
                    resp = await client.post(
                        url,
                        json=payload,
                        headers={
                            "Content-Type": "application/json",
                            "x-goog-api-key": GEMINI_API_KEY,
                        },
                    )
                    if resp.status_code == 429:
                        logger.warning("Gemini %s hit 429 on attempt %d", model, attempt + 1)
                        await asyncio.sleep(2.5 * (attempt + 1))
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                    data = resp.json()
                    parts = data["candidates"][0]["content"]["parts"]
                    raw_text = "\n".join(p.get("text", "") for p in parts if "text" in p)
                    return _extract_json(raw_text)
                except Exception as exc:
                    last_err = exc
                    logger.warning("Gemini call failed (%s attempt %d): %s", model, attempt + 1, exc)
                    await asyncio.sleep(1.5)
    raise RuntimeError(f"All Gemini models failed: {last_err}")


async def _call_openai_json(prompt: str, system_instruction: str) -> Any:
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    url = f"{OPENAI_BASE_URL}/chat/completions"
    payload = {
        "model": OPENAI_MODEL,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt},
        ],
    }

    last_err: Exception | None = None
    timeout = httpx.Timeout(90.0, connect=15.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(2):
            try:
                resp = await client.post(
                    url,
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {OPENAI_API_KEY}",
                    },
                )
                if resp.status_code == 429:
                    await asyncio.sleep(2.5 * (attempt + 1))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                data = resp.json()
                raw_text = data["choices"][0]["message"]["content"]
                return _extract_json(raw_text)
            except Exception as exc:
                last_err = exc
                logger.warning("OpenAI-compat call failed (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(1.5)
    raise RuntimeError(f"OpenAI-compat LLM failed: {last_err}")


async def call_llm_json(prompt: str, system_instruction: str) -> Any:
    if LLM_PROVIDER == "openai":
        return await _call_openai_json(prompt, system_instruction)
    return await _call_gemini_json(prompt, system_instruction)


PUBLIC_BATCH_SYSTEM = """你是「水木情报局」资深主编与信息清洗引擎。你的任务是对来自 GitHub、Hacker News、科技大厂官网、宏观财经与 YouTube 的原始英文/中文条目进行严格筛选、去噪、打分和独立中文改写。

【铁律】
1. 忠实于原始素材给出的事实、数据和链接，严禁编造素材中未出现的数据、价格或网址。
2. 剔除低价值水贴、营销软文、招聘、无实质干货的条目（keep=false）。
3. 语言风格：克制、客观、专业、高信噪比，用流畅独立的「水木情报局」中文重构改写，严禁具体买卖点位喊单。
4. 硬指标打分（1.0~10.0）：
   - 一手开源仓库/官方公告/央行权威硬数据：7.5+
   - 具备强实操价值、架构争议或宏观周期拐点意义：+1.0~1.5
   - 普通日常动态或信息量薄：5.5~6.8
5. 严格按指定 JSON 结构输出。"""


async def clean_public_batch(raw_items: list[dict[str, Any]], db: IntelDB) -> dict[str, Any]:
    settings = db.get_settings()
    auto_publish = settings.get("auto_publish", "true").lower() == "true"
    min_score = float(settings.get("min_publish_score", "6.5"))

    fresh: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for it in raw_items:
        fp = make_fingerprint(it.get("source_url", ""), it.get("raw_title", ""))
        if fp in seen_fps or db.has_fingerprint(fp):
            continue
        seen_fps.add(fp)
        it["_fp"] = fp
        fresh.append(it)

    if not fresh:
        return {"fresh_input": 0, "created": 0, "skipped_low_score": 0, "errors": 0}

    created = 0
    skipped = 0
    errors = 0
    total = len(fresh)

    for idx, src in enumerate(fresh, 1):
        single_payload = {
            "source_name": src["source_name"],
            "source_origin": src["source_origin"],
            "category_hint": src["category_hint"],
            "badge_hint": src["badge_hint"],
            "url": src["source_url"],
            "published_at": src.get("published_at", ""),
            "raw_title": src["raw_title"],
            "raw_body": src["raw_body"][:1200],
        }

        prompt = (
            "请对下面这一条原始情报进行清洗、价值评估并独立改写成「水木情报局」中文情报卡。"
            "若属于水贴、无关八卦、营销软文或无实质干货，将 keep 设为 false。\n\n"
            "必须只返回一个 JSON 对象（不要额外文字）：\n"
            "{\n"
            '  "keep": true,\n'
            '  "title": "14~32字精炼中文标题（直击核心信号）",\n'
            '  "summary": "60~120字核心结论（Executive Summary）",\n'
            '  "body_md": "结构化Markdown详情，包含：\\n### 核心事实与一手数据\\n- ...\\n\\n### 深度价值与影响\\n- ...",\n'
            '  "bull_view": "看多/积极视角一句话（非交易类填技术优势）",\n'
            '  "bear_view": "谨慎/风险视角一句话（非交易类填局限或坑点）",\n'
            '  "watch_items": ["后续跟踪指标或验证点1", "后续跟踪指标或验证点2"],\n'
            '  "category": "macro | ai_dev | deep_report | deals",\n'
            '  "credibility_badge": "官方一手实锤 | 多源交叉印证 | 社区实测反馈 | 大V个人推演",\n'
            '  "score": 8.2,\n'
            '  "sentiment": "bullish | bearish | neutral | divergent",\n'
            '  "validity_window": "24h | 2周~1个月 | 1~3个月 | 限时有效",\n'
            '  "tags": ["标签1", "标签2", "标签3"]\n'
            "}\n\n"
            f"原始条目 JSON：\n{json.dumps(single_payload, ensure_ascii=False)}"
        )

        try:
            parsed = await call_llm_json(prompt, PUBLIC_BATCH_SYSTEM)
            if not isinstance(parsed, dict):
                errors += 1
                continue
            if not parsed.get("keep", True):
                skipped += 1
                logger.info("[%d/%d] Skipped (noise): %s", idx, total, src["raw_title"][:60])
                continue

            score = max(1.0, min(10.0, round(float(parsed.get("score") or 7.0), 1)))
            cat = parsed.get("category") if parsed.get("category") in VALID_CATEGORIES else src["category_hint"]
            badge = parsed.get("credibility_badge") if parsed.get("credibility_badge") in VALID_BADGES else src["badge_hint"]
            sent = parsed.get("sentiment") if parsed.get("sentiment") in VALID_SENTIMENTS else "neutral"

            status = "published" if (auto_publish and score >= min_score) else ("draft" if score >= 5.5 else "archived")
            if status == "archived":
                skipped += 1
                logger.info("[%d/%d] Archived (score %.1f): %s", idx, total, score, src["raw_title"][:60])
                continue

            metrics = dict(src.get("metrics") or {})
            if parsed.get("bull_view"):
                metrics["bull_view"] = str(parsed["bull_view"])[:260]
            if parsed.get("bear_view"):
                metrics["bear_view"] = str(parsed["bear_view"])[:260]
            if parsed.get("watch_items"):
                metrics["watch_items"] = [str(w)[:160] for w in (parsed["watch_items"] or [])[:3]]

            title = str(parsed.get("title") or src["raw_title"]).strip()
            _, inserted = db.upsert_intel_item(
                {
                    "fingerprint": src["_fp"],
                    "title": title,
                    "summary": parsed.get("summary") or title,
                    "body_md": parsed.get("body_md") or parsed.get("summary") or src["raw_body"],
                    "category": cat,
                    "source_origin": src["source_origin"],
                    "source_name": src["source_name"],
                    "source_url": src["source_url"],
                    "credibility_badge": badge,
                    "score": score,
                    "sentiment": sent,
                    "validity_window": parsed.get("validity_window") or ("2周~1个月" if cat == "deep_report" else "24h"),
                    "tags": (parsed.get("tags") or [])[:4],
                    "metrics": metrics,
                    "status": status,
                    "published_at": src.get("published_at") or utc_now_iso(),
                }
            )
            if inserted:
                created += 1
                logger.info("[%d/%d] Saved [%.1f | %s]: %s", idx, total, score, cat, title[:50])
        except Exception as exc:
            logger.error("[%d/%d] Item cleaning failed (%s): %r", idx, total, src["raw_title"][:50], exc)
            errors += 1

    return {
        "fresh_input": len(fresh),
        "created": created,
        "skipped_low_score": skipped,
        "errors": errors,
    }


REPORT_PARSE_SYSTEM = """你是「水木情报局」高级编辑与结构化数据清洗引擎。
用户会把来自 GrokBot（X 平台实时挖掘）或 Google Gemini（全网/油管/研报轮询）的长篇原始报告交给你。
你的任务是：
1. 将报告精准拆解为多条独立、干净、去重、无废话的结构化「情报卡（items）」，以及高价值「宝藏 KOL 背调卡（kols）」。
2. 【忠实原则】严格保留原文中真实出现的数据、指标和原始链接（URL）。若原文某条没有链接，source_url 留空字符串 ""，绝对禁止编造假链接！
3. 【合规与独立改写】用专业、克制、客观的「水木情报局」中文重新润色改写，剔除纯情绪喊单、广告或具体买卖指令，整理为：核心结论、核心事实、多空/正反对比、后续跟踪验证指标。
4. 若报告包含宏观/加密市场情绪扫描，顺手输出 `macro_sentiment`（0~100分，50为中性，>65偏贪婪，<35偏恐慌，及一句话共识与分歧摘要）。
5. 严格按 JSON 格式输出。"""


async def ingest_raw_report(
    *,
    raw_text: str,
    source_origin: str,
    source_label: str,
    db: IntelDB,
    force_status: str | None = None,
) -> dict[str, Any]:
    raw_text = (raw_text or "").strip()
    if len(raw_text) < 30:
        raise ValueError("输入文本太短，请粘贴完整的 GrokBot 或 Gemini 报告内容")

    settings = db.get_settings()
    auto_publish = settings.get("auto_publish", "true").lower() == "true"
    min_score = float(settings.get("min_publish_score", "6.5"))

    origin = source_origin if source_origin in {"grok", "gemini", "manual"} else "grok"
    default_source_name = source_label or ("GrokBot · X雷达" if origin == "grok" else "Gemini · 全网深度")

    prompt = (
        f"报告来源：{default_source_name}（origin={origin}）\n\n"
        "请清洗、筛选并结构化改写下方原始报告，严格输出以下 JSON：\n"
        "{\n"
        '  "items": [\n'
        "    {\n"
        '      "title": "14~34字精炼中文标题",\n'
        '      "summary": "60~130字核心结论（Executive Summary）",\n'
        '      "body_md": "结构化Markdown详情，包含：\\n### 核心事实与一手数据\\n- ...\\n\\n### 深度拆解\\n- ...",\n'
        '      "bull_view": "看多逻辑或核心优势",\n'
        '      "bear_view": "谨慎风险或潜在痛点",\n'
        '      "watch_items": ["后续跟踪验证指标1", "后续跟踪验证指标2"],\n'
        '      "category": "macro | ai_dev | deep_report | deals",\n'
        '      "credibility_badge": "官方一手实锤 | 多源交叉印证 | 社区实测反馈 | 大V个人推演",\n'
        '      "score": 8.5,\n'
        '      "sentiment": "bullish | bearish | neutral | divergent",\n'
        '      "validity_window": "24h | 2周~1个月 | 1~3个月 | 限时有效",\n'
        '      "source_url": "原文中对应的真实URL，没有则留空",\n'
        '      "tags": ["标签1", "标签2", "标签3"]\n'
        "    }\n"
        "  ],\n"
        '  "kols": [\n'
        "    {\n"
        '      "handle": "@账号或频道标识",\n'
        '      "name": "展示名称",\n'
        '      "platform": "X | YouTube | GitHub | Substack",\n'
        '      "track": "宏观美股 | 加密链上 | AI极客 | 情绪风向标",\n'
        '      "followers": "粉丝或Star量级，未知留空",\n'
        '      "quality_note": "主页含金量与擅长方向点评",\n'
        '      "highlight_reason": "本轮入选硬理由或代表作亮点",\n'
        '      "profile_url": "主页链接，未知留空",\n'
        '      "featured_url": "代表作链接，未知留空",\n'
        '      "score": 8.5\n'
        "    }\n"
        "  ],\n"
        '  "macro_sentiment": {\n'
        '    "present": false,\n'
        '    "score": 50,\n'
        '    "label": "理性分歧",\n'
        '    "note": "一句话总结当前多空共识与背离信号"\n'
        "  }\n"
        "}\n\n"
        f"--- 原始报告开始 ---\n{raw_text[:28000]}\n--- 原始报告结束 ---"
    )

    try:
        parsed = await call_llm_json(prompt, REPORT_PARSE_SYSTEM)
    except Exception as exc:
        db.log_ingest(
            source_origin=origin,
            source_label=default_source_name,
            raw_preview=raw_text,
            items_created=0,
            kols_created=0,
            status="error",
            error=str(exc),
        )
        raise

    items_created = 0
    items_deduped = 0
    for it in parsed.get("items") or []:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        score = max(1.0, min(10.0, round(float(it.get("score") or 7.8), 1)))
        cat = it.get("category") if it.get("category") in VALID_CATEGORIES else "macro"
        badge = it.get("credibility_badge") if it.get("credibility_badge") in VALID_BADGES else "大V个人推演"
        sent = it.get("sentiment") if it.get("sentiment") in VALID_SENTIMENTS else "neutral"

        if force_status in {"published", "draft"}:
            status = force_status
        else:
            status = "published" if (auto_publish and score >= min_score) else "draft"

        metrics: dict[str, Any] = {}
        if it.get("bull_view"):
            metrics["bull_view"] = str(it["bull_view"])[:260]
        if it.get("bear_view"):
            metrics["bear_view"] = str(it["bear_view"])[:260]
        if it.get("watch_items"):
            metrics["watch_items"] = [str(w)[:160] for w in (it["watch_items"] or [])[:3]]

        _, inserted = db.upsert_intel_item(
            {
                "title": title,
                "summary": str(it.get("summary") or title).strip(),
                "body_md": str(it.get("body_md") or it.get("summary") or title).strip(),
                "category": cat,
                "source_origin": origin,
                "source_name": default_source_name,
                "source_url": str(it.get("source_url") or "").strip(),
                "credibility_badge": badge,
                "score": score,
                "sentiment": sent,
                "validity_window": str(it.get("validity_window") or ("2周~1个月" if cat == "deep_report" else "24h")),
                "tags": (it.get("tags") or [])[:4],
                "metrics": metrics,
                "status": status,
                "published_at": utc_now_iso(),
            }
        )
        if inserted:
            items_created += 1
        else:
            items_deduped += 1

    kols_created = 0
    for k in parsed.get("kols") or []:
        if db.upsert_kol(k):
            kols_created += 1

    ms = parsed.get("macro_sentiment") or {}
    if ms.get("present"):
        try:
            s_val = max(0, min(100, int(ms.get("score", 50))))
            db.set_setting("macro_sentiment_score", str(s_val))
            if ms.get("label"):
                db.set_setting("macro_sentiment_label", str(ms["label"])[:30])
            if ms.get("note"):
                db.set_setting("macro_sentiment_note", str(ms["note"])[:200])
        except Exception:
            pass

    db.log_ingest(
        source_origin=origin,
        source_label=default_source_name,
        raw_preview=raw_text,
        items_created=items_created,
        kols_created=kols_created,
        status="ok",
    )

    return {
        "ok": True,
        "items_created": items_created,
        "items_deduped": items_deduped,
        "kols_created": kols_created,
        "macro_sentiment_updated": bool(ms.get("present")),
    }


TOP5_EDITOR_SYSTEM = """你是「水木情报局」总编，负责每天从全站清洗好的候选情报中，严格甄选出【今日最值得精读的 Top 5 新闻】。

【选稿铁律】
1. 必须恰好选出 5 条（且 intel_id 必须严格来自候选列表，绝对禁止编造 ID）。
2. 严禁同质化重复：如果多条都在讲同一个事件（如两三条都在讲同一个协议或同一场暴跌），只选信息量最硬、证据最全的那 1 条！
3. 均衡视野：5 条中兼顾「全球宏观/美股/加密核心信号」（2~3 条）与「AI 大厂/开源黑马/实操工具或算力羊毛」（2~3 条）。
4. 每条必须给出一句锋利、干练的「主编推荐理由（editor_reason，25~50字）」，直接告诉读者“为什么今天必看这条”，拒绝空话套话；再配一个 4~8 字的「看点角标（headline_angle）」。
5. 严格只输出指定 JSON。"""


async def generate_daily_top5(db: IntelDB, pick_date: str | None = None) -> dict[str, Any]:
    from datetime import datetime, timedelta, timezone

    bj_now = datetime.now(timezone.utc) + timedelta(hours=8)
    target_date = pick_date or bj_now.strftime("%Y-%m-%d")

    candidates = db.list_intel(status="published", limit=35)
    if not candidates:
        return {"ok": False, "pick_date": target_date, "count": 0, "reason": "no published items"}

    valid_ids = {int(c["id"]) for c in candidates}
    compact_list = [
        {
            "id": c["id"],
            "category": c["category"],
            "score": c["score"],
            "source_name": c["source_name"],
            "credibility_badge": c["credibility_badge"],
            "title": c["title"],
            "summary": c["summary"][:160],
        }
        for c in candidates
    ]

    prompt = (
        f"今天是北京时间 {target_date}。请从以下 {len(compact_list)} 条候选情报中，"
        "挑选出最值得今天花时间精读的 5 条，按重要度从第 1 名排到第 5 名。\n\n"
        "严格只返回如下 JSON：\n"
        "{\n"
        '  "picks": [\n'
        "    {\n"
        '      "intel_id": 12,\n'
        '      "headline_angle": "4~8字看点标签，如：流动性拐点",\n'
        '      "editor_reason": "25~50字主编推荐理由，一针见血说明为什么今天必看"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"候选列表 JSON：\n{json.dumps(compact_list, ensure_ascii=False)}"
    )

    res = await call_llm_json(prompt, TOP5_EDITOR_SYSTEM)
    raw_picks = res.get("picks") if isinstance(res, dict) else []
    cleaned_picks: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    for p in raw_picks or []:
        try:
            iid = int(p.get("intel_id"))
        except Exception:
            continue
        if iid in valid_ids and iid not in used_ids:
            used_ids.add(iid)
            cleaned_picks.append(
                {
                    "intel_id": iid,
                    "headline_angle": str(p.get("headline_angle") or "今日精选")[:40],
                    "editor_reason": str(p.get("editor_reason") or "")[:240],
                }
            )
        if len(cleaned_picks) >= 5:
            break

    # Fallback fill if LLM returned fewer than 5 valid IDs
    if len(cleaned_picks) < 5:
        for c in candidates:
            if c["id"] not in used_ids:
                used_ids.add(c["id"])
                cleaned_picks.append(
                    {
                        "intel_id": c["id"],
                        "headline_angle": "高分精选",
                        "editor_reason": c["summary"][:60],
                    }
                )
            if len(cleaned_picks) >= 5:
                break

    db.save_daily_top5(target_date, cleaned_picks)
    return {"ok": True, "pick_date": target_date, "count": len(cleaned_picks)}
