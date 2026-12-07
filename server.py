from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.collectors import collect_all_public, collect_github_trending
from app.config import ADMIN_PASSWORD, APP_HOST, APP_PORT, BASE_DIR, SITE_DOMAIN, SITE_TITLE, WEBHOOK_TOKEN
from app.db import IntelDB, utc_now_iso
from app.parser import (
    LANG_COLORS,
    generate_daily_top5_rule,
    ingest_public_batch_lossless,
    ingest_raw_report_lossless,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("shuimu.server")

db = IntelDB()
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title=f"{SITE_TITLE} API", version="2.3.0", docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        f"https://{SITE_DOMAIN}",
        f"https://{SITE_DOMAIN.removeprefix('www.')}",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/sm-static", StaticFiles(directory=str(STATIC_DIR)), name="sm-static")

CAT_LABELS = {
    "macro": "宏观与交易",
    "ai_dev": "AI 与开源",
    "deep_report": "中长线框架",
    "deals": "算力羊毛",
}

AVATAR_PALETTE = ["#1D9BF0", "#EA4335", "#FBBC05", "#34A853", "#4285F4", "#8B5CF6", "#F38020", "#1A73E8"]
YT_GRADIENTS = [
    ("linear-gradient(135deg, #1a3a8a 0%, #4285f4 55%, #34a853 100%)", '<circle cx="260" cy="40" r="80" fill="#ffffff" /><circle cx="52" cy="154" r="64" fill="#fbbc05" />'),
    ("linear-gradient(135deg, #8b1d1d 0%, #ea4335 52%, #fbbc05 100%)", '<rect x="200" y="18" width="110" height="110" rx="28" fill="#ffffff" transform="rotate(18 255 73)" /><circle cx="64" cy="48" r="46" fill="#4285f4" />'),
    ("linear-gradient(135deg, #0d5c36 0%, #34a853 54%, #4285f4 100%)", '<circle cx="70" cy="140" r="76" fill="#ffffff" /><circle cx="258" cy="52" r="54" fill="#fbbc05" />'),
    ("linear-gradient(135deg, #8c5a00 0%, #fbbc05 55%, #ea4335 100%)", '<rect x="34" y="28" width="96" height="96" rx="22" fill="#ffffff" /><circle cx="242" cy="126" r="62" fill="#ffffff" />'),
]


def _human_time(iso: str) -> str:
    if not iso:
        return "刚刚"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        diff = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
        if diff < 1:
            return "刚刚"
        if diff < 60:
            return f"{diff} 分钟前"
        if diff < 1440:
            return f"{diff // 60} 小时前"
        days = diff // 1440
        return f"{days} 天前" if days <= 30 else iso[:10]
    except Exception:
        return iso[:10]


def _short_time(iso: str) -> str:
    if not iso:
        return "刚刚"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        diff = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
        if diff < 60:
            return f"{max(1, diff)}m"
        if diff < 1440:
            return f"{diff // 60}h"
        return f"{diff // 1440}d"
    except Exception:
        return iso[:10]


def _initials(name: str) -> str:
    clean = re.sub(r"^@", "", (name or "").strip())
    if not clean:
        return "GH"
    parts = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]", clean)
    if len(parts) >= 2 and parts[0].isascii() and parts[1].isascii():
        return (parts[0][0] + parts[1][0]).upper()
    if clean[0].isascii():
        return clean[:2].upper()
    return clean[:2]


def _pick_color(seed: str) -> str:
    return AVATAR_PALETTE[sum(ord(c) for c in (seed or "a")) % len(AVATAR_PALETTE)]


def _fmt_stars(n: Any) -> str:
    try:
        v = int(n or 0)
    except Exception:
        return "—"
    if v >= 1000:
        return f"{v / 1000:.1f}k"
    return str(v) if v > 0 else "New"


def _extract_yt_vid(url: str) -> str:
    if not url:
        return ""
    try:
        u = urlparse(url)
        if "youtu.be" in u.netloc:
            return u.path.strip("/").split("/")[0]
        qs = parse_qs(u.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
    except Exception:
        pass
    return ""


def _normalize_kol_cat(track: str) -> str:
    t = (track or "").strip()
    if t in ("宏观美股", "加密链上", "AI 极客", "情绪标杆"):
        return t
    low = t.lower()
    if "情绪" in t or "风向" in t:
        return "情绪标杆"
    if any(k in low for k in ("加密", "链上", "btc", "eth", "crypto", "密码")):
        return "加密链上"
    if any(k in low for k in ("宏观", "美股", "经济", "金融", "macro")):
        return "宏观美股"
    return "AI 极客"


def _verify_secret(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    token = provided.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return secrets.compare_digest(token, expected)


def require_admin(
    authorization: str | None = Header(default=None),
    x_admin_password: str | None = Header(default=None),
) -> None:
    if _verify_secret(authorization, ADMIN_PASSWORD) or _verify_secret(x_admin_password, ADMIN_PASSWORD):
        return
    raise HTTPException(status_code=401, detail="管理密码错误或未登录")


def require_webhook(
    authorization: str | None = Header(default=None),
    x_webhook_token: str | None = Header(default=None),
) -> None:
    if _verify_secret(authorization, WEBHOOK_TOKEN) or _verify_secret(x_webhook_token, WEBHOOK_TOKEN):
        return
    raise HTTPException(status_code=401, detail="Invalid webhook token")


# ---------- Frontend & Health ----------

@app.get("/", include_in_schema=False)
async def home_page():
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return JSONResponse({"ok": True, "message": "static/index.html not deployed yet"})


@app.get("/sm-admin", include_in_schema=False)
@app.get("/admin", include_in_schema=False)
async def admin_page():
    return FileResponse(STATIC_DIR / "admin.html")


@app.get("/sm-api/health")
@app.get("/api/health")
async def health():
    return {"ok": True, "service": "shuimu-intel", "domain": SITE_DOMAIN, "time": utc_now_iso()}


# ---------- Unified Frontend API: GET /api/home ----------

@app.get("/api/home")
@app.get("/sm-api/home")
async def api_home():
    """Unified payload strictly matching HANDOFF.md schema for GoogleHydrogen精选."""
    settings = db.get_settings()
    stats = db.get_stats()

    # 1. TOP_NEWS (Daily Top 5)
    top5_data = db.get_daily_top5()
    if not top5_data.get("items"):
        generate_daily_top5_rule(db)
        top5_data = db.get_daily_top5()

    cat_map = {
        "macro": ("宏观与交易", "#EA4335"),
        "ai_dev": ("AI 与开源", "#4285F4"),
        "deep_report": ("中长线框架", "#34A853"),
        "deals": ("算力羊毛", "#FBBC05"),
    }
    top_news = []
    for idx, it in enumerate(top5_data.get("items", [])[:5], 1):
        tag_label, accent = cat_map.get(it.get("category", "ai_dev"), ("前沿情报", "#4285F4"))
        if it.get("category") == "macro" and any(k in (it.get("title", "") + it.get("summary", "")).upper() for k in ("BTC", "ETH", "链上", "ETF")):
            tag_label, accent = "加密链上", "#FBBC05"
        score_txt = (
            f"有效期 {it.get('validity_window') or '2W~3M'}"
            if it.get("category") == "deep_report"
            else (it.get("credibility_badge") or "今日精选")
        )
        top_news.append({
            "rank": f"{idx:02d}",
            "title": it.get("title", ""),
            "tag": tag_label,
            "accent": accent,
            "score": score_txt,
            "time": _human_time(it.get("published_at") or it.get("created_at") or ""),
            "url": it.get("source_url") or "",
        })

    all_published = db.list_intel(status="published", limit=180)
    kols_raw = db.list_kols(limit=60)

    # 2. PROMO_ITEMS (算力羊毛)
    promo_items = []
    for it in all_published:
        if it.get("category") != "deals":
            continue
        m = it.get("metrics") or {}
        ptag = m.get("promo_tag") or "Free Credits"
        acc = m.get("accent") or ("#34A853" if ptag == "Grants" else ("#4285F4" if "API" in ptag else "#EA4335"))
        promo_items.append({
            "id": f"pr-{it['id']}",
            "tag": ptag,
            "accent": acc,
            "title": it.get("title", ""),
            "summary": it.get("summary", ""),
            "time": _human_time(it.get("published_at") or it.get("created_at") or ""),
            "url": it.get("source_url") or "",
        })

    # 3. X_POSTS (Strictly pure GrokBot non-deal source; sorted by actual published_at DESC)
    x_posts_raw = []
    seen_x_urls: set[str] = set()
    for it in sorted(all_published, key=lambda r: r.get("published_at") or r.get("created_at") or "", reverse=True):
        if it.get("source_origin") != "grok" or it.get("category") == "deals":
            continue
        m = it.get("metrics") or {}
        url = (it.get("source_url") or "").strip()
        is_x = bool(m.get("is_x_post")) or ("x.com/" in url and "/status/" in url)
        if not is_x:
            continue
        if url and url in seen_x_urls:
            continue
        if url:
            seen_x_urls.add(url)
        handle = m.get("x_handle") or ""
        if not handle and "x.com/" in url:
            hm = re.search(r"x\.com/([A-Za-z0-9_]+)", url)
            handle = f"@{hm.group(1)}" if hm else "@XSignal"
        handle = handle or "@XSignal"
        author = m.get("x_author") or handle.lstrip("@")
        x_cat = m.get("x_cat") or ("AI 极客" if it.get("category") == "ai_dev" else "宏观美股")
        raw_text = m.get("x_text") or it.get("summary") or it.get("title") or ""
        ai_note = m.get("ai_note") or ""
        x_posts_raw.append({
            "id": f"xp-{it['id']}",
            "cat": x_cat,
            "author": author,
            "handle": handle,
            "time": _short_time(it.get("published_at") or it.get("created_at") or ""),
            "avatar": _initials(author),
            "color": _pick_color(handle),
            "text": raw_text,
            "aiNote": ai_note,
            "url": url or f"https://x.com/{handle.lstrip('@')}",
        })

    # Put 1 latest post from each of the 3 tracks first so the 3-card home row covers all 3 domains
    x_posts = []
    picked_x_ids: set[str] = set()
    for target_cat in ("宏观美股", "加密链上", "AI 极客"):
        for p in x_posts_raw:
            if p["cat"] == target_cat and p["id"] not in picked_x_ids:
                x_posts.append(p)
                picked_x_ids.add(p["id"])
                break
    for p in x_posts_raw:
        if p["id"] not in picked_x_ids:
            x_posts.append(p)

    # 4. X_USERS (Strictly X platform KOLs for #x-feed subpage roster)
    x_users = []
    for k in kols_raw:
        if (k.get("platform") or "X").upper() != "X":
            continue
        if len(x_users) >= 15:
            break
        handle = k.get("handle") or ""
        name = k.get("name") or handle.lstrip("@")
        tag = _normalize_kol_cat(k.get("track") or "")
        bio = k.get("quality_note") or k.get("highlight_reason") or ""
        x_users.append({
            "id": f"xu-{k['id']}",
            "name": name,
            "handle": handle if handle.startswith("@") else f"@{handle}",
            "avatar": _initials(name),
            "color": _pick_color(handle or name),
            "tag": tag,
            "bio": bio[:140],
            "url": k.get("profile_url") or f"https://x.com/{handle.lstrip('@')}",
        })

    # 5. YOUTUBE_VIDEOS
    youtube_videos = []
    yt_idx = 0
    for it in all_published:
        if it.get("source_origin") != "youtube":
            continue
        m = it.get("metrics") or {}
        url = it.get("source_url") or ""
        vid = m.get("video_id") or _extract_yt_vid(url)
        thumb = m.get("thumbnail_url") or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "")
        channel = m.get("channel") or (it.get("source_name") or "YouTube").replace("YT · ", "")
        yt_cat = m.get("yt_category") or ("宏观财经" if it.get("category") == "macro" else "前沿 AI")
        grad, decor = YT_GRADIENTS[yt_idx % len(YT_GRADIENTS)]
        yt_idx += 1

        # Prefer Gemini-extracted timeline if present; otherwise split summary deterministically
        summary_txt = it.get("summary") or it.get("title") or ""
        if m.get("timeline"):
            timeline = m["timeline"][:6]
        else:
            raw_parts = [p.strip() for p in re.split(r"[。！？\.!?]\s+", summary_txt) if len(p.strip()) > 12]
            if not raw_parts:
                raw_parts = [summary_txt or it.get("title", "")]
            timeline = [{"ts": f"要点 {i+1}", "text": p[:160]} for i, p in enumerate(raw_parts[:4])]

        youtube_videos.append({
            "id": f"yt-{it['id']}",
            "category": yt_cat,
            "badge": "宏观深析" if yt_cat == "宏观财经" else "前沿 AI",
            "duration": m.get("duration") or "视频",
            "title": it.get("title", ""),
            "channel": channel,
            "avatarText": _initials(channel),
            "avatarColor": _pick_color(channel),
            "views": m.get("views") or ("Gemini 深度脱水" if m.get("timeline") else "YouTube 订阅源"),
            "published": _human_time(it.get("published_at") or it.get("created_at") or ""),
            "url": url,
            "thumbnailUrl": thumb,
            "gradient": grad,
            "decorSvg": decor,
            "readTime": m.get("read_time") or "原文简介",
            "summary": summary_txt[:220],
            "fullTimeline": timeline,
            "tags": [yt_cat, channel],
        })

    # 6. INTEL_ITEMS (Bottom-left 4-tab workbench: all / macro / ai / long)
    intel_items = []
    for it in all_published:
        if it.get("source_origin") == "youtube":
            continue
        cat = it.get("category", "ai_dev")
        if cat == "deals":
            continue
        if cat == "macro":
            fe_cat, fe_name, accent = "macro", "宏观与交易", "#EA4335"
        elif cat == "deep_report":
            fe_cat, fe_name, accent = "long", "中长线框架 (2W~3M)", "#FBBC05"
        else:
            fe_cat, fe_name, accent = "ai", "AI 与开源", "#34A853"
        m = it.get("metrics") or {}
        intel_items.append({
            "id": f"in-{it['id']}",
            "cat": fe_cat,
            "catName": fe_name,
            "accent": accent,
            "pinned": bool(it.get("pinned")),
            "score": f"{float(it.get('score') or 8.0):.1f}",
            "title": it.get("title", ""),
            "desc": it.get("summary", ""),
            "verify": m.get("verify") or "",
            "source": it.get("source_name") or it.get("source_origin") or "",
            "time": _human_time(it.get("published_at") or it.get("created_at") or ""),
            "url": it.get("source_url") or "",
        })

    # 7. GITHUB_REPOS (Strictly GrokBot & Gemini curated AI repos with Chinese descriptions)
    github_repos = []
    seen_repos: set[str] = set()
    for it in sorted(all_published, key=lambda r: r.get("published_at") or r.get("created_at") or "", reverse=True):
        if it.get("source_origin") != "github":
            continue
        src_name = it.get("source_name") or ""
        if "GrokBot" not in src_name and "Gemini" not in src_name:
            continue
        m = it.get("metrics") or {}
        repo = (m.get("repo") or "").strip()
        url = (it.get("source_url") or "").strip()
        if not repo and "github.com/" in url:
            rm = re.search(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url)
            repo = rm.group(1) if rm else ""
        if not repo or "/" not in repo or repo.lower() in seen_repos:
            continue
        seen_repos.add(repo.lower())
        lang = m.get("language") or "AI"
        raw_title = it.get("title") or ""
        raw_desc = (it.get("summary") or "").strip()
        # Extract punchy Chinese one-liner from title if present (e.g. "owner/repo：一句话说明")
        title_zh = ""
        if "：" in raw_title:
            title_zh = raw_title.split("：", 1)[1].strip()
        elif ":" in raw_title:
            title_zh = raw_title.split(":", 1)[1].strip()
        if title_zh and (not raw_desc or raw_desc.startswith(("详见", "仓库创建于", "npm "))):
            desc = f"{title_zh}。{raw_desc}" if raw_desc else title_zh
        else:
            desc = raw_desc or title_zh or raw_title
        github_repos.append({
            "name": repo,
            "stars": _fmt_stars(m.get("stars")),
            "delta": m.get("delta") or "AI 精选",
            "lang": lang,
            "langColor": LANG_COLORS.get(lang, "#4285F4"),
            "license": m.get("license") or "OSS",
            "desc": desc[:160],
            "url": url or f"https://github.com/{repo}",
        })

    # 8. KOL_LIST
    kol_list = []
    for k in kols_raw:
        handle = k.get("handle") or ""
        name = k.get("name") or handle.lstrip("@")
        display_name = f"{name} · {handle}" if handle and handle.lstrip("@").lower() != name.lower() else (name or handle)
        cat = _normalize_kol_cat(k.get("track") or "")
        note = k.get("highlight_reason") or k.get("quality_note") or ""
        if k.get("followers"):
            note = f"[{k['followers']}] {note}" if note else k["followers"]
        kol_list.append({
            "name": display_name,
            "category": cat,
            "platform": k.get("platform") or "X",
            "avatar": _initials(name or handle),
            "color": _pick_color(handle or name),
            "note": note[:180],
            "url": k.get("profile_url") or k.get("featured_url") or f"https://x.com/{handle.lstrip('@')}",
        })

    return {
        "topNews": top_news,
        "promoItems": promo_items,
        "xPosts": x_posts,
        "xUsers": x_users,
        "youtubeVideos": youtube_videos,
        "intelItems": intel_items,
        "githubRepos": github_repos,
        "kolList": kol_list,
        "meta": {
            "siteTitle": SITE_TITLE,
            "siteDomain": SITE_DOMAIN,
            "pickDate": top5_data.get("pick_date", ""),
            "lastAutoRun": _human_time(settings.get("last_auto_run", "")),
            "sentimentLabel": settings.get("macro_sentiment_label", "理性分歧"),
            "sentimentNote": settings.get("macro_sentiment_note", ""),
            "counts": {
                "published": stats["total_published"],
                "kols": stats["kol_count"],
                "xPosts": len(x_posts),
                "youtube": len(youtube_videos),
                "github": len(github_repos),
                "promo": len(promo_items),
            },
        },
        "serverTime": utc_now_iso(),
    }


@app.get("/sm-api/workspace")
async def workspace_snapshot(
    category: str = Query(default="all"),
    source_origin: str = Query(default="all"),
    q: str = Query(default=""),
    limit: int = Query(default=60, ge=1, le=120),
):
    settings = db.get_settings()
    stats = db.get_stats()
    items = db.list_intel(
        status="published",
        category=category,
        source_origin=source_origin,
        q=q or None,
        limit=limit,
    )
    pulse = db.list_pulse()
    kols = db.list_kols(limit=30)
    daily_top5 = db.get_daily_top5()
    return {
        "meta": {
            "site_title": SITE_TITLE,
            "site_domain": SITE_DOMAIN,
            "sentiment_score": int(settings.get("macro_sentiment_score", "52")),
            "sentiment_label": settings.get("macro_sentiment_label", "理性分歧"),
            "sentiment_note": settings.get("macro_sentiment_note", ""),
            "last_auto_run": settings.get("last_auto_run", ""),
        },
        "stats": stats,
        "daily_top5": daily_top5,
        "pulse": pulse,
        "items": items,
        "kols": kols,
        "server_time": utc_now_iso(),
    }


@app.get("/sm-api/top5")
async def get_top5_api(date: str | None = Query(default=None)):
    res = db.get_daily_top5(pick_date=date)
    res["available_dates"] = db.list_top5_dates(limit=14)
    return res


@app.post("/sm-api/admin/top5/refresh", dependencies=[Depends(require_admin)])
async def admin_refresh_top5(date: str | None = Query(default=None)):
    res = generate_daily_top5_rule(db, pick_date=date)
    return {**res, "data": db.get_daily_top5(pick_date=res.get("pick_date"))}


# ---------- Admin & Ingest APIs ----------

class PasteIngestRequest(BaseModel):
    source_origin: str = Field(default="grok")
    source_label: str = Field(default="")
    raw_text: str = Field(..., min_length=20)
    force_status: str | None = Field(default=None)


class WebhookIngestRequest(BaseModel):
    source: str = Field(default="grok")
    subject: str = Field(default="")
    text: str = Field(..., min_length=20)


class IntelPatchRequest(BaseModel):
    title: str | None = None
    summary: str | None = None
    body_md: str | None = None
    category: str | None = None
    credibility_badge: str | None = None
    score: float | None = None
    status: str | None = None
    pinned: int | None = None
    validity_window: str | None = None


class SettingsUpdateRequest(BaseModel):
    auto_publish: bool | None = None
    min_publish_score: float | None = None
    macro_sentiment_score: int | None = None
    macro_sentiment_label: str | None = None
    macro_sentiment_note: str | None = None


class KolCreateRequest(BaseModel):
    handle: str
    name: str = ""
    platform: str = "X"
    track: str = "AI 极客"
    followers: str = ""
    quality_note: str = ""
    highlight_reason: str = ""
    profile_url: str = ""
    featured_url: str = ""
    score: float = 8.5


@app.post("/sm-api/admin/verify", dependencies=[Depends(require_admin)])
async def admin_verify():
    return {"ok": True}


@app.get("/sm-api/admin/overview", dependencies=[Depends(require_admin)])
async def admin_overview():
    return {
        "stats": db.get_stats(),
        "settings": db.get_settings(),
        "drafts": db.list_intel(status="draft", limit=50),
        "published": db.list_intel(status="published", limit=50),
        "kols": db.list_kols(limit=50),
        "ingests": db.list_ingests(limit=20),
    }


@app.post("/sm-api/admin/ingest/paste", dependencies=[Depends(require_admin)])
async def admin_ingest_paste(req: PasteIngestRequest):
    try:
        res = ingest_raw_report_lossless(
            raw_text=req.raw_text,
            source_origin=req.source_origin,
            source_label=req.source_label,
            db=db,
        )
        generate_daily_top5_rule(db)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Paste ingest failed")
        raise HTTPException(status_code=500, detail=f"无损解析失败: {exc}")


@app.post("/sm-api/admin/collect/run", dependencies=[Depends(require_admin)])
async def admin_collect_run():
    raw_items, pulse = await collect_all_public()
    if pulse:
        db.upsert_pulse(pulse)
    ingest_res = ingest_public_batch_lossless(raw_items, db)
    generate_daily_top5_rule(db)
    db.set_setting("last_auto_run", utc_now_iso())
    db.log_ingest(
        source_origin="public_auto",
        source_label="免费公开源无损采集(GitHub/HN/RSS/YouTube/行情)",
        raw_preview=f"抓取原始 {len(raw_items)} 条，行情脉搏 {len(pulse)} 项",
        items_created=ingest_res["created"],
        kols_created=0,
        status="ok" if ingest_res["errors"] == 0 else "partial",
    )
    return {
        "ok": True,
        "raw_collected": len(raw_items),
        "pulse_updated": len(pulse),
        **ingest_res,
    }


@app.patch("/sm-api/admin/intel/{item_id}", dependencies=[Depends(require_admin)])
async def admin_patch_intel(item_id: int, req: IntelPatchRequest):
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    if not db.update_intel(item_id, updates):
        raise HTTPException(status_code=404, detail="情报不存在或无有效修改")
    return {"ok": True, "item": db.get_intel(item_id)}


@app.delete("/sm-api/admin/intel/{item_id}", dependencies=[Depends(require_admin)])
async def admin_delete_intel(item_id: int):
    if not db.delete_intel(item_id):
        raise HTTPException(status_code=404, detail="情报不存在")
    return {"ok": True}


@app.post("/sm-api/admin/kols", dependencies=[Depends(require_admin)])
async def admin_add_kol(req: KolCreateRequest):
    db.upsert_kol(req.model_dump())
    return {"ok": True}


@app.delete("/sm-api/admin/kols/{kol_id}", dependencies=[Depends(require_admin)])
async def admin_del_kol(kol_id: int):
    if not db.delete_kol(kol_id):
        raise HTTPException(status_code=404, detail="KOL 不存在")
    return {"ok": True}


@app.post("/sm-api/admin/settings", dependencies=[Depends(require_admin)])
async def admin_update_settings(req: SettingsUpdateRequest):
    data = req.model_dump()
    if data["auto_publish"] is not None:
        db.set_setting("auto_publish", "true" if data["auto_publish"] else "false")
    if data["min_publish_score"] is not None:
        db.set_setting("min_publish_score", str(data["min_publish_score"]))
    if data["macro_sentiment_score"] is not None:
        db.set_setting("macro_sentiment_score", str(max(0, min(100, data["macro_sentiment_score"]))))
    if data["macro_sentiment_label"] is not None:
        db.set_setting("macro_sentiment_label", data["macro_sentiment_label"].strip())
    if data["macro_sentiment_note"] is not None:
        db.set_setting("macro_sentiment_note", data["macro_sentiment_note"].strip())
    return {"ok": True, "settings": db.get_settings()}


@app.post("/sm-api/ingest/webhook", dependencies=[Depends(require_webhook)])
async def webhook_ingest(req: WebhookIngestRequest):
    import json as _json
    from pathlib import Path as _Path

    source = req.source.lower().strip()
    origin = "grok" if "grok" in source else ("gemini" if "gemini" in source else "manual")
    label = req.subject.strip() or ("GrokBot 自动推送" if origin == "grok" else "Gemini 自动推送")

    inbox_dir = _Path("/opt/data/shuimu-intel/inbox")
    inbox_dir.mkdir(parents=True, exist_ok=True)
    ts = utc_now_iso().replace(":", "").replace("-", "")
    saved_path = inbox_dir / f"{ts}_{origin}_{secrets.token_hex(3)}.json"
    saved_path.write_text(
        _json.dumps(
            {"source": origin, "subject": label, "text": req.text, "received_at": utc_now_iso()},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    try:
        res = ingest_raw_report_lossless(
            raw_text=req.text,
            source_origin=origin,
            source_label=label,
            db=db,
        )
        generate_daily_top5_rule(db)
        return JSONResponse(status_code=200, content={**res, "saved_file": saved_path.name})
    except Exception as exc:
        logger.warning("Webhook saved raw report (%s), parse failed: %s", saved_path.name, exc)
        return JSONResponse(
            status_code=200,
            content={"ok": True, "saved_file": saved_path.name, "parse_error": str(exc)[:220]},
        )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=APP_HOST, port=APP_PORT)
