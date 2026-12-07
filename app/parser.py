from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.db import IntelDB, make_fingerprint, utc_now_iso

logger = logging.getLogger("shuimu.parser")

BJ_TZ = timezone(timedelta(hours=8))

LANG_COLORS = {
    "TypeScript": "#3178C6",
    "JavaScript": "#F1E05A",
    "Python": "#3572A5",
    "Rust": "#DEA584",
    "Go": "#00ADD8",
    "C++": "#F34B7D",
    "C": "#555555",
    "Java": "#B07219",
    "Swift": "#F05138",
    "Shell": "#89E051",
    "Jupyter Notebook": "#DA5B0B",
    "Multi": "#4285F4",
}

URL_RE = re.compile(r"https?://[^\s\)\]>\"'；;，,。]+")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\)]+)\)")
X_STATUS_RE = re.compile(r"https?://(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)")
GH_REPO_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{2,30})")


def _clean_md_inline(text: str) -> str:
    """Convert markdown links/bold to clean readable plain text without rewriting meaning."""
    if not text:
        return ""
    s = MD_LINK_RE.sub(r"\1", text)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_urls(text: str) -> list[str]:
    found = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;:!?。；，、)")
        if u not in found:
            found.append(u)
    return found


def _parse_frontmatter(raw_text: str) -> tuple[dict[str, str], str]:
    text = raw_text.lstrip("\ufeff").strip()
    meta: dict[str, str] = {}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            for line in parts[1].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip().lower()] = v.strip()
            body = parts[2].strip()
            return meta, body
    return meta, text


def _iso_from_generated_at(val: str) -> str:
    if not val:
        return utc_now_iso()
    try:
        dt = datetime.fromisoformat(val)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return utc_now_iso()


def _split_sections(body: str) -> list[tuple[str, str]]:
    """Split markdown body by ### or ## headings."""
    lines = body.splitlines()
    sections: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    for line in lines:
        if re.match(r"^#{2,3}\s+", line):
            if cur_title or cur_lines:
                sections.append((cur_title, "\n".join(cur_lines).strip()))
            cur_title = re.sub(r"^#{2,3}\s+", "", line).strip()
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_title or cur_lines:
        sections.append((cur_title, "\n".join(cur_lines).strip()))
    return sections


def _split_numbered_blocks(section_text: str) -> list[tuple[str, str]]:
    """Split blocks starting with **1. Title**, **① Title**, or 1. **Title**..."""
    lines = section_text.splitlines()
    blocks: list[tuple[str, str]] = []
    cur_title = ""
    cur_lines: list[str] = []
    pat_bold_num = re.compile(r"^\*\*(\d+[\.\、]|[①②③④⑤⑥⑦⑧⑨⑩])\s*(.+?)\*\*(.*)$")
    pat_list_bold = re.compile(r"^(\d+)[\.\、]\s*\*\*(.+?)\*\*(.*)$")
    for line in lines:
        s = line.strip()
        m = pat_bold_num.match(s) or pat_list_bold.match(s)
        if m:
            if cur_title:
                blocks.append((cur_title, "\n".join(cur_lines).strip()))
            cur_title = m.group(2).strip().rstrip("：:。")
            rest = m.group(3).strip().lstrip("：:，, ")
            cur_lines = [rest] if rest else []
        else:
            if cur_title:
                cur_lines.append(line)
    if cur_title:
        blocks.append((cur_title, "\n".join(cur_lines).strip()))
    return blocks


def _extract_bracket_field(block: str, label: str) -> str:
    pat = re.compile(rf"【{re.escape(label)}】([\s\S]*?)(?=【[^】]+】|$)")
    m = pat.search(block)
    return m.group(1).strip() if m else ""


def _infer_x_cat(title: str, body: str, default_cat: str = "宏观美股") -> str:
    t = (title + " " + body).lower()
    if any(k in t for k in ("btc", "eth", "sol", "链上", "加密", "比特币", "以太坊", "质押", "hyperliquid", "whale", "鲸鱼", "币安", "etf")):
        if default_cat != "AI 极客":
            return "加密链上"
    if any(k in t for k in ("claude", "openai", "gpt", "gemini", "antigravity", "mcp", "github", "agent", "llm", "开源", "模型", "grok")):
        if default_cat == "AI 极客":
            return "AI 极客"
    return default_cat


def _map_kol_track(section_title: str, track_text: str) -> str:
    if "第三类" in section_title or "风向标" in track_text or "情绪" in track_text:
        return "情绪标杆"
    t = track_text.lower()
    if any(k in t for k in ("加密", "比特币", "btc", "eth", "链上", "crypto", "密码学", "web3", "defi", "solana")):
        return "加密链上"
    if any(k in t for k in ("宏观", "美股", "经济", "利率", "美联储", "制造业", "债", "外汇", "金融", "macro")):
        return "宏观美股"
    return "AI 极客"


def _parse_macro_report(body: str, pub_iso: str, source_label: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    items: list[dict[str, Any]] = []
    kols: list[dict[str, Any]] = []
    sentiment: dict[str, str] = {}

    for sec_title, sec_body in _split_sections(body):
        # Section 1: 即时盘面异动与硬核信号
        if sec_title.startswith("一、") or "即时盘面" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                core = _extract_bracket_field(blk, "核心事件/异动")
                evidence = _extract_bracket_field(blk, "一手数据证据")
                debate = _extract_bracket_field(blk, "多空分歧点")
                links_txt = _extract_bracket_field(blk, "原推链接")
                urls = _extract_urls(links_txt) or _extract_urls(blk)
                x_matches = X_STATUS_RE.findall(blk)
                primary_url = urls[0] if urls else ""
                primary_handle = f"@{x_matches[0][0]}" if x_matches else ""
                if not primary_handle:
                    hm = HANDLE_RE.search(blk)
                    primary_handle = f"@{hm.group(1)}" if hm else "@GrokMacro"

                # Preserve exact verbatim/literal text without AI rewriting
                first_ev = ""
                for ln in evidence.splitlines():
                    ln = ln.strip().lstrip("-• ").strip()
                    if ln:
                        first_ev = ln
                        break
                summary = _clean_md_inline(core)
                if first_ev and len(summary) < 160:
                    summary = f"{summary} {first_ev}" if summary else first_ev
                x_text = _clean_md_inline(core or first_ev or title)
                ai_note = _clean_md_inline(debate)[:260] if debate else ""
                x_cat = _infer_x_cat(title, blk, default_cat="宏观美股")

                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary[:360] or _clean_md_inline(title),
                    "body_md": blk,
                    "category": "macro",
                    "source_origin": "grok",
                    "source_name": f"{source_label} · {primary_handle}",
                    "source_url": primary_url,
                    "credibility_badge": "多源交叉印证",
                    "score": round(max(8.2, 9.4 - (idx - 1) * 0.18), 1),
                    "sentiment": "neutral",
                    "validity_window": "24h",
                    "tags": [x_cat, "一手信号"],
                    "metrics": {
                        "is_x_post": bool(x_matches),
                        "x_handle": primary_handle,
                        "x_author": primary_handle.lstrip("@"),
                        "x_cat": x_cat,
                        "x_text": x_text,
                        "ai_note": ai_note,
                        "x_urls": [f"https://x.com/{h}/status/{sid}" for h, sid in x_matches],
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 1 if idx == 1 else 0,
                })

        # Section 2: 中长线高参考价值深度长文 / 研报框架
        elif sec_title.startswith("二、") or "中长线" in sec_title or "深度长文" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                framework = _extract_bracket_field(blk, "文章主题与核心框架")
                verify = _extract_bracket_field(blk, "关键观测指标")
                period = _extract_bracket_field(blk, "有效参考周期") or "2W~3M"
                author_blk = _extract_bracket_field(blk, "作者与原推")
                urls = _extract_urls(author_blk) or _extract_urls(blk)
                x_matches = X_STATUS_RE.findall(author_blk or blk)
                primary_url = urls[0] if urls else ""
                primary_handle = f"@{x_matches[0][0]}" if x_matches else ""
                if not primary_handle:
                    hm = HANDLE_RE.search(title + " " + author_blk)
                    primary_handle = f"@{hm.group(1)}" if hm else ""

                fw_lines = [ln.strip().lstrip("-• ").strip() for ln in framework.splitlines() if ln.strip()]
                summary = _clean_md_inline(" ".join(fw_lines[:2]))[:360] if fw_lines else _clean_md_inline(title)
                x_cat = _infer_x_cat(title, blk, default_cat="宏观美股")

                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary,
                    "body_md": blk,
                    "category": "deep_report",
                    "source_origin": "grok",
                    "source_name": f"{primary_handle or '深度研报'} · 有效期 {_clean_md_inline(period)[:24]}",
                    "source_url": primary_url,
                    "credibility_badge": "大V个人推演",
                    "score": round(max(8.5, 9.5 - (idx - 1) * 0.2), 1),
                    "sentiment": "neutral",
                    "validity_window": _clean_md_inline(period)[:40],
                    "tags": ["中长线框架", x_cat],
                    "metrics": {
                        "verify": _clean_md_inline(verify)[:260],
                        "is_x_post": bool(x_matches),
                        "x_handle": primary_handle,
                        "x_author": primary_handle.lstrip("@") or "深度专栏",
                        "x_cat": x_cat,
                        "x_text": summary[:300],
                        "ai_note": f"关键观测指标：{_clean_md_inline(verify)[:200]}" if verify else "",
                        "x_urls": [f"https://x.com/{h}/status/{sid}" for h, sid in x_matches],
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 1 if idx == 1 else 0,
                })

        # Section: YouTube 财经深度脱水 (Gemini Macro)
        elif "youtube" in sec_title.lower() or "油管" in sec_title or "视频脱水" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                urls = _extract_urls(blk)
                yt_url = next((u for u in urls if "youtube.com" in u or "youtu.be" in u), urls[0] if urls else "")
                vid = _extract_yt_video_id(yt_url)
                ch_m = re.search(r"(?:频道|博主|作者)[：:]\s*([^\n|·]+)", blk)
                channel = _clean_md_inline(ch_m.group(1))[:40] if ch_m else "YouTube 财经"
                tl_items = []
                for ln in blk.splitlines():
                    tm = re.match(r"^\s*[-•*]?\s*\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*[-—:：]?\s*(.+)$", ln)
                    if tm:
                        tl_items.append({"ts": tm.group(1), "text": _clean_md_inline(tm.group(2))[:180]})
                summary = _clean_md_inline(
                    _extract_bracket_field(blk, "核心结论")
                    or _extract_bracket_field(blk, "一句话总结")
                    or " ".join(ln.strip().lstrip("-• ") for ln in blk.splitlines()[:3] if ln.strip() and "http" not in ln)
                )[:280]
                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary or _clean_md_inline(title),
                    "body_md": blk,
                    "category": "macro",
                    "source_origin": "youtube",
                    "source_name": f"Gemini 脱水 · {channel}",
                    "source_url": yt_url,
                    "credibility_badge": "多源交叉印证",
                    "score": round(max(8.6, 9.2 - (idx - 1) * 0.15), 1),
                    "sentiment": "neutral",
                    "validity_window": "7d",
                    "tags": ["宏观财经", channel, "Gemini 脱水"],
                    "metrics": {
                        "video_id": vid,
                        "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "",
                        "channel": channel,
                        "yt_category": "宏观财经",
                        "timeline": tl_items,
                        "read_time": f"速读 {max(25, len(summary)//6)} 秒",
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 0,
                })

        # Section 3: 市场情绪冷热与预期差扫描
        elif sec_title.startswith("三、") or "市场情绪" in sec_title:
            m = re.search(r"整体判断[：:]\s*(.+)", sec_body)
            if m:
                note = _clean_md_inline(m.group(1))
                sentiment["macro_sentiment_note"] = note[:260]
                if "恐慌" in note:
                    sentiment["macro_sentiment_label"] = "恐慌分歧"
                    sentiment["macro_sentiment_score"] = "34"
                elif "狂热" in note or "贪婪" in note:
                    sentiment["macro_sentiment_label"] = "情绪偏热"
                    sentiment["macro_sentiment_score"] = "74"
                else:
                    sentiment["macro_sentiment_label"] = "理性分歧"
                    sentiment["macro_sentiment_score"] = "52"

        # Section 4: 本轮首发先手 KOL 记录
        elif sec_title.startswith("四、") or "先手 KOL" in sec_title:
            for line in sec_body.splitlines():
                m = re.match(r"^\d+\.\s*\*\*(@[A-Za-z0-9_]+)\*\*（([^）]*)）[：:]\s*(.+)$", line.strip())
                if m:
                    handle, followers, desc = m.group(1), m.group(2), m.group(3)
                    track = _map_kol_track("", desc)
                    kols.append({
                        "handle": handle,
                        "name": handle.lstrip("@"),
                        "platform": "X",
                        "track": track,
                        "followers": followers[:36],
                        "quality_note": _clean_md_inline(desc)[:300],
                        "highlight_reason": "GrokBot 宏观首发先手信号",
                        "profile_url": f"https://x.com/{handle.lstrip('@')}",
                        "featured_url": "",
                        "score": 8.8,
                    })

    return items, kols, sentiment


def _parse_ai_report(body: str, pub_iso: str, source_label: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    kols: list[dict[str, Any]] = []

    for sec_title, sec_body in _split_sections(body):
        # Section 1: 大模型与科技大厂官方一手动态
        if sec_title.startswith("一、") or "大模型" in sec_title or "官方一手" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                urls = _extract_urls(blk)
                x_matches = X_STATUS_RE.findall(blk)
                gh_matches = GH_REPO_RE.findall(blk)
                primary_url = urls[0] if urls else ""
                primary_handle = f"@{x_matches[0][0]}" if x_matches else ""
                if not primary_handle:
                    hm = HANDLE_RE.search(blk)
                    primary_handle = f"@{hm.group(1)}" if hm else ""

                # Extract main narrative lines (skip pure link bullets for clean summary)
                narrative_lines = []
                useful_note = ""
                for ln in blk.splitlines():
                    s = ln.strip()
                    if not s:
                        continue
                    if s.startswith("- 对你有用") or s.startswith("- 注意"):
                        useful_note = _clean_md_inline(s.lstrip("- "))
                        continue
                    if re.match(r"^-\s*\[[^\]]+\]\(https?://", s):
                        continue
                    narrative_lines.append(_clean_md_inline(s.lstrip("- ")))

                summary = " ".join(narrative_lines)[:360] or _clean_md_inline(title)
                is_rumor = "传闻" in title or "未证实" in title
                badge = "大V个人推演" if is_rumor else "官方一手实锤"

                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary,
                    "body_md": blk,
                    "category": "ai_dev",
                    "source_origin": "grok",
                    "source_name": f"{source_label} · {primary_handle or 'AI动态'}",
                    "source_url": primary_url,
                    "credibility_badge": badge,
                    "score": round(max(7.6, (8.2 if is_rumor else 9.2) - (idx - 1) * 0.15), 1),
                    "sentiment": "neutral",
                    "validity_window": "72h",
                    "tags": ["AI 与开源", "一手动态"],
                    "metrics": {
                        "is_x_post": bool(x_matches) and not is_rumor,
                        "x_handle": primary_handle,
                        "x_author": primary_handle.lstrip("@") or "AI 前沿",
                        "x_cat": "AI 极客",
                        "x_text": summary[:300],
                        "ai_note": useful_note[:240],
                        "x_urls": [f"https://x.com/{h}/status/{sid}" for h, sid in x_matches],
                        "repo": gh_matches[0] if gh_matches else "",
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 1 if idx == 1 and not is_rumor else 0,
                })

            # Also check for verified developer program mention (e.g. Grok for Builders)
            dev_m = re.search(r"\*\*开发者计划[：:]\*\*(.+)", sec_body)
            if dev_m:
                dev_line = dev_m.group(1).strip()
                dev_urls = _extract_urls(dev_line)
                if dev_urls and "grok.com/builders" in dev_urls[0]:
                    items.append({
                        "fingerprint": make_fingerprint("deal:" + dev_urls[0], "deal:grok_for_builders"),
                        "title": "Grok for Builders 官方开发者计划（入选可免费获 Ultra 额度）",
                        "summary": _clean_md_inline(dev_line)[:300],
                        "body_md": dev_line,
                        "category": "deals",
                        "source_origin": "grok",
                        "source_name": "xAI 官方计划",
                        "source_url": dev_urls[0],
                        "credibility_badge": "官方一手实锤",
                        "score": 8.9,
                        "sentiment": "bullish",
                        "validity_window": "7d",
                        "tags": ["Grants", "算力羊毛"],
                        "metrics": {"promo_tag": "Grants", "accent": "#34A853"},
                        "published_at": pub_iso,
                        "status": "published",
                        "pinned": 0,
                    })

        # Section 2: 算力补贴、免费额度与限时促销福利
        elif sec_title.startswith("二、") or "算力补贴" in sec_title or "羊毛" in sec_title:
            deal_blocks = _split_numbered_blocks(sec_body)
            if not deal_blocks:
                continue
            for idx, (title, blk) in enumerate(deal_blocks, 1):
                if any(bad in title + blk for bad in ("不推荐", "第三方中转")):
                    continue
                urls = _extract_urls(blk)
                deal_url = urls[0] if urls else ""
                # Cross-reference URL from Section 1 items in the same report ONLY on exact handle or specific topic match
                if not deal_url:
                    hm = HANDLE_RE.search(title + " " + blk)
                    if hm:
                        target_h = hm.group(1).lower()
                        for prev in items:
                            for u in _extract_urls(prev.get("body_md", "")):
                                if f"x.com/{target_h}/status/" in u.lower():
                                    deal_url = u
                                    break
                            if deal_url:
                                break
                    if not deal_url:
                        specific_kws = ("黑客松", "pqc", "post-quantum", "配额重置", "grok for builders")
                        for kw in specific_kws:
                            if kw in (title + " " + blk).lower():
                                for prev in items:
                                    if kw in (prev.get("title", "")).lower() and prev.get("source_url"):
                                        deal_url = prev["source_url"]
                                        break
                                if deal_url:
                                    break
                clean_title = _clean_md_inline(title)
                clean_title = re.sub(
                    r"^(?:已核实[、，,]?\s*(?:窗口内的)?(?:官方动作|官方额度|官方福利)|有多方截图/deal\s*站讨论[、，,]?但不是全员官方活动)[：:]\s*",
                    "",
                    clean_title,
                ).strip()
                t_low = (clean_title + " " + blk).lower()
                if "grant" in t_low or "创业" in t_low or "builder" in t_low or "黑客松" in t_low or "奖池" in t_low:
                    ptag, acc = "Grants", "#34A853"
                elif "vps" in t_low or "服务器" in t_low or "主机" in t_low:
                    ptag, acc = "VPS 促销", "#FBBC05"
                elif "api" in t_low or "token" in t_low or "额度" in t_low or "配额" in t_low:
                    ptag, acc = "API 福利", "#4285F4"
                else:
                    ptag, acc = "Free Credits", "#EA4335"
                items.append({
                    "fingerprint": make_fingerprint("deal:" + deal_url if deal_url else "", "deal:" + clean_title),
                    "title": clean_title,
                    "summary": _clean_md_inline(blk)[:320] or clean_title,
                    "body_md": blk,
                    "category": "deals",
                    "source_origin": "grok",
                    "source_name": source_label,
                    "source_url": deal_url,
                    "credibility_badge": "官方一手实锤",
                    "score": round(max(8.4, 9.1 - (idx - 1) * 0.15), 1),
                    "sentiment": "bullish",
                    "validity_window": "7d",
                    "tags": [ptag, "算力羊毛"],
                    "metrics": {"promo_tag": ptag, "accent": acc},
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 0,
                })

        # Section 3: GitHub 新晋开源黑马与神级工作流
        elif sec_title.startswith("三、") or "GitHub" in sec_title or "开源黑马" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                gh_matches = GH_REPO_RE.findall(blk + " " + title)
                urls = _extract_urls(blk)
                repo_name = gh_matches[0].rstrip("/") if gh_matches else ""
                if not repo_name:
                    rm = re.search(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", title)
                    repo_name = rm.group(1) if rm else ""
                star_m = re.search(r"(\d[\d,]*)\s*★", blk)
                stars = int(star_m.group(1).replace(",", "")) if star_m else 0
                lang = "TypeScript" if "typescript" in (blk + title).lower() else (
                    "Rust" if "rust" in (blk + title).lower() else (
                        "Go" if "golang" in (blk + title).lower() else "Python"
                    )
                )
                lic_m = re.search(r"(Apache-2\.0|MIT|GPL-3\.0|BSD-3-Clause)", blk, re.I)
                lic = lic_m.group(1) if lic_m else "OSS"

                first_line = ""
                for ln in blk.splitlines():
                    s = ln.strip()
                    if s and not s.startswith("- ["):
                        first_line = _clean_md_inline(s)
                        break
                repo_url = f"https://github.com/{repo_name}" if repo_name else (urls[0] if urls else "")
                items.append({
                    "title": _clean_md_inline(title),
                    "summary": first_line[:320] or _clean_md_inline(title),
                    "body_md": blk,
                    "category": "ai_dev",
                    "source_origin": "github",
                    "source_name": "GrokBot · GitHub 黑马",
                    "source_url": repo_url,
                    "credibility_badge": "社区实测反馈",
                    "score": round(max(8.4, 9.1 - (idx - 1) * 0.15), 1),
                    "sentiment": "bullish",
                    "validity_window": "7d",
                    "tags": ["GitHub 黑马", lang],
                    "metrics": {
                        "repo": repo_name or _clean_md_inline(title)[:40],
                        "stars": stars,
                        "delta": "GrokBot 实测",
                        "language": lang,
                        "license": lic,
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 0,
                })

        # Section 4: 真实踩坑吐槽与平替迁移 OR 油管/YouTube 实测脱水
        elif "youtube" in sec_title.lower() or "油管" in sec_title or "视频脱水" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                urls = _extract_urls(blk)
                yt_url = next((u for u in urls if "youtube.com" in u or "youtu.be" in u), urls[0] if urls else "")
                vid = _extract_yt_video_id(yt_url)
                ch_m = re.search(r"(?:频道|博主|作者)[：:]\s*([^\n|·]+)", blk)
                channel = _clean_md_inline(ch_m.group(1))[:40] if ch_m else "YouTube 精选"
                tl_items = []
                for ln in blk.splitlines():
                    tm = re.match(r"^\s*[-•*]?\s*\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*[-—:：]?\s*(.+)$", ln)
                    if tm:
                        tl_items.append({"ts": tm.group(1), "text": _clean_md_inline(tm.group(2))[:180]})
                summary = _clean_md_inline(
                    _extract_bracket_field(blk, "核心结论")
                    or _extract_bracket_field(blk, "一句话总结")
                    or " ".join(ln.strip().lstrip("-• ") for ln in blk.splitlines()[:3] if ln.strip() and "http" not in ln)
                )[:280]
                yt_cat = "宏观财经" if ("宏观" in source_label or "财经" in sec_title) else "前沿 AI"
                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary or _clean_md_inline(title),
                    "body_md": blk,
                    "category": "macro" if yt_cat == "宏观财经" else "ai_dev",
                    "source_origin": "youtube",
                    "source_name": f"Gemini 脱水 · {channel}",
                    "source_url": yt_url,
                    "credibility_badge": "多源交叉印证",
                    "score": round(max(8.5, 9.1 - (idx - 1) * 0.15), 1),
                    "sentiment": "neutral",
                    "validity_window": "7d",
                    "tags": [yt_cat, channel, "Gemini 脱水"],
                    "metrics": {
                        "video_id": vid,
                        "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "",
                        "channel": channel,
                        "yt_category": yt_cat,
                        "timeline": tl_items,
                        "read_time": f"速读 {max(25, len(summary)//6)} 秒",
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 0,
                })

        elif sec_title.startswith("四、") or "踩坑" in sec_title or "平替" in sec_title:
            for idx, (title, blk) in enumerate(_split_numbered_blocks(sec_body), 1):
                urls = _extract_urls(blk)
                x_matches = X_STATUS_RE.findall(blk)
                primary_handle = f"@{x_matches[0][0]}" if x_matches else ""
                if not primary_handle:
                    hm = HANDLE_RE.search(blk)
                    primary_handle = f"@{hm.group(1)}" if hm else ""
                lines = [_clean_md_inline(ln.lstrip("- ")) for ln in blk.splitlines() if ln.strip() and not ln.strip().startswith("- [原帖]")]
                summary = " ".join(lines[:3])[:340] or _clean_md_inline(title)
                items.append({
                    "title": _clean_md_inline(title),
                    "summary": summary,
                    "body_md": blk,
                    "category": "ai_dev",
                    "source_origin": "grok",
                    "source_name": f"社区实测 · {primary_handle or '避坑指南'}",
                    "source_url": urls[0] if urls else "",
                    "credibility_badge": "社区实测反馈",
                    "score": round(max(8.3, 8.9 - (idx - 1) * 0.15), 1),
                    "sentiment": "neutral",
                    "validity_window": "7d",
                    "tags": ["AI 与开源", "避坑平替"],
                    "metrics": {
                        "is_x_post": bool(x_matches),
                        "x_handle": primary_handle,
                        "x_author": primary_handle.lstrip("@") or "开发者实测",
                        "x_cat": "AI 极客",
                        "x_text": summary[:300],
                        "ai_note": "",
                        "x_urls": [f"https://x.com/{h}/status/{sid}" for h, sid in x_matches],
                    },
                    "published_at": pub_iso,
                    "status": "published",
                    "pinned": 0,
                })

    # Bottom recommended geeks: - [@handle](https://x.com/handle)：desc
    for m in re.finditer(r"-\s*\[(@[A-Za-z0-9_]+)\]\((https?://x\.com/[^\)]+)\)[：:]\s*(.+)", body):
        handle, url, desc = m.group(1), m.group(2), m.group(3)
        kols.append({
            "handle": handle,
            "name": handle.lstrip("@"),
            "platform": "X",
            "track": "AI 极客",
            "followers": "",
            "quality_note": _clean_md_inline(desc)[:300],
            "highlight_reason": "GrokBot 每日一手极客推荐",
            "profile_url": url,
            "featured_url": "",
            "score": 8.7,
        })

    return items, kols


def _parse_kol_report(body: str) -> list[dict[str, Any]]:
    kols: list[dict[str, Any]] = []
    cur_class = ""
    sections = _split_sections(body)
    for sec_title, sec_body in sections:
        if any(k in sec_title for k in ("第一类", "第二类", "第三类")):
            cur_class = sec_title
            continue
        # Match ### 1. `@handle`（Name） OR ### 1. Name（Platform / @handle）
        m = re.match(r"^\d+[\.\、]\s*`?(@[A-Za-z0-9_.-]+)`?\s*(?:[（(]([^）)]+)[）)])?", sec_title)
        if m:
            handle = m.group(1)
            name = (m.group(2) or handle.lstrip("@")).strip()
        else:
            m2 = re.match(r"^\d+[\.\、]\s*(.+?)(?:\s*[（(]([^）)]+)[）)])?$", sec_title)
            if not m2:
                continue
            name = _clean_md_inline(m2.group(1))
            handle = name

        def _field(prefix: str) -> str:
            fm = re.search(rf"-\s*\*\*{prefix}[^\*]*\*\*[：:]\s*(.+)", sec_body)
            return fm.group(1).strip() if fm else ""

        profile = _field("主页") or _field("链接")
        track_raw = _field("赛道和粉丝") or _field("赛道")
        quality = _field("主页含金量体检") or _field("含金量")
        reason = _field("入选硬理由") or _field("推荐理由")
        works = _field("代表作")

        profile_urls = _extract_urls(profile) or _extract_urls(sec_body)
        work_urls = _extract_urls(works)
        p_url = profile_urls[0] if profile_urls else (f"https://x.com/{handle.lstrip('@')}" if handle.startswith("@") else "")
        p_low = (p_url + " " + sec_title + " " + track_raw).lower()
        platform = (
            "YouTube" if "youtube.com" in p_low or "youtu.be" in p_low else (
                "GitHub" if "github.com" in p_low else (
                    "Substack" if "substack.com" in p_low else "X"
                )
            )
        )
        foll_m = re.search(r"([\d,\.万千kKmM]+\s*(?:粉|订阅|star|stars))", track_raw, re.I)
        followers = foll_m.group(1) if foll_m else ""
        track = _map_kol_track(cur_class, track_raw)

        score = 9.2 if "第一类" in cur_class else (8.9 if "第二类" in cur_class else 8.7)
        note = _clean_md_inline(track_raw)
        if reason:
            note = f"{note}；{_clean_md_inline(reason)}" if note else _clean_md_inline(reason)

        kols.append({
            "handle": handle if handle.startswith("@") else f"{platform}:{handle[:40]}",
            "name": name,
            "platform": platform,
            "track": track,
            "followers": followers[:36],
            "quality_note": _clean_md_inline(quality)[:360] or note[:360],
            "highlight_reason": _clean_md_inline(reason)[:360] or note[:360],
            "profile_url": p_url,
            "featured_url": work_urls[0] if work_urls else "",
            "score": score,
        })
    return kols


def ingest_raw_report_lossless(
    *,
    raw_text: str,
    source_origin: str,
    source_label: str,
    db: IntelDB,
) -> dict[str, Any]:
    """Pure-Python lossless parser for GrokBot markdown reports. Zero LLM API calls."""
    if not raw_text or len(raw_text.strip()) < 30:
        raise ValueError("报告内容过短")

    meta, body = _parse_frontmatter(raw_text)
    pub_iso = _iso_from_generated_at(meta.get("generated_at", ""))
    task = (meta.get("task") or "").lower()
    bot = meta.get("bot") or source_label

    items: list[dict[str, Any]] = []
    kols: list[dict[str, Any]] = []
    sentiment: dict[str, str] = {}

    if task == "kol" or "KOL" in bot or "第一类：" in body:
        kols = _parse_kol_report(body)
    elif task == "macro" or "宏观" in bot or "即时盘面异动" in body:
        items, kols, sentiment = _parse_macro_report(body, pub_iso, bot or "GrokBot · 宏观与信号")
    elif task == "ai_dev" or "AI" in bot or "算力补贴" in body or "大模型与科技大厂" in body:
        items, kols = _parse_ai_report(body, pub_iso, bot or "GrokBot · AI动态与羊毛")
    else:
        # Fallback: try macro + ai parsers
        items, kols, sentiment = _parse_macro_report(body, pub_iso, bot or source_label)
        if not items:
            items, kols = _parse_ai_report(body, pub_iso, bot or source_label)

    items_created = 0
    for it in items:
        _, created = db.upsert_intel_item(it)
        if created:
            items_created += 1

    kols_created = 0
    for k in kols:
        if db.upsert_kol(k):
            kols_created += 1

    for sk, sv in sentiment.items():
        db.set_setting(sk, sv)

    db.log_ingest(
        source_origin=source_origin,
        source_label=source_label or bot,
        raw_preview=body[:400],
        items_created=items_created,
        kols_created=kols_created,
        status="ok",
    )
    return {
        "ok": True,
        "parsed_items": len(items),
        "items_created": items_created,
        "kols_created": kols_created,
        "mode": "lossless_python",
    }


def _extract_yt_video_id(url: str) -> str:
    if not url:
        return ""
    try:
        u = urlparse(url)
        if "youtu.be" in u.netloc:
            return u.path.strip("/").split("/")[0]
        qs = parse_qs(u.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        m = re.search(r"/shorts/([A-Za-z0-9_-]{6,})", u.path)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def ingest_public_batch_lossless(raw_items: list[dict[str, Any]], db: IntelDB) -> dict[str, int]:
    """Store public API/RSS items directly into SQLite with rule-based scoring. Zero LLM calls."""
    created = 0
    skipped = 0
    errors = 0

    for item in raw_items:
        url = (item.get("source_url") or "").strip()
        raw_title = (item.get("raw_title") or "").strip()
        if not raw_title:
            continue
        fp = make_fingerprint(url, raw_title)
        if db.has_fingerprint(fp):
            skipped += 1
            continue

        origin = item.get("source_origin", "rss_official")
        source_name = item.get("source_name", origin)
        cat = item.get("category_hint", "ai_dev")
        badge = item.get("badge_hint", "多源交叉印证")
        metrics = dict(item.get("metrics") or {})
        raw_body = item.get("raw_body") or ""
        pub_at = item.get("published_at") or utc_now_iso()

        # Clean display title & summary per origin
        title = raw_title
        summary = ""
        score = 8.0

        if origin == "github":
            repo = metrics.get("repo") or raw_title
            stars = int(metrics.get("stars") or 0)
            lang = metrics.get("language") or "Multi"
            m_desc = re.search(r"Description:\s*(.+)", raw_body)
            desc = m_desc.group(1).strip() if m_desc else raw_title.split(" - ", 1)[-1]
            title = f"{repo}：{desc[:90]}"
            summary = desc[:300]
            score = round(min(9.1, 8.0 + min(stars, 5000) / 5000.0 * 1.1), 1)
            metrics["delta"] = "近期飙升"
        elif origin == "hn":
            pts = int(metrics.get("points") or 0)
            cmts = int(metrics.get("comments") or 0)
            title = re.sub(r"^\[HN\s+[^\]]+\]\s*", "", raw_title).strip()
            summary = f"Hacker News 热议（{pts} 赞 / {cmts} 评论）· {title}"
            score = round(min(8.9, 7.8 + min(pts, 600) / 600.0 * 1.1), 1)
        elif origin == "youtube":
            vid = _extract_yt_video_id(url)
            ch = source_name.replace("YT · ", "").strip()
            m_sum = re.search(r"Summary:\s*(.+?)(?:\nLink:|$)", raw_body, re.S)
            desc = _clean_md_inline(m_sum.group(1)) if m_sum else ""
            summary = desc[:260] if desc else f"来自 {ch} 的最新一期深度视频，点击即可直达 YouTube 观看原片。"
            metrics.update({
                "video_id": vid,
                "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else "",
                "channel": ch,
                "yt_category": "宏观财经" if cat == "macro" else "前沿 AI",
            })
            score = 8.3
        else:
            m_sum = re.search(r"Summary:\s*(.+?)(?:\nLink:|$)", raw_body, re.S)
            summary = _clean_md_inline(m_sum.group(1))[:320] if m_sum else raw_title
            score = 8.6 if origin == "rss_official" else 8.1

        try:
            _, is_new = db.upsert_intel_item({
                "fingerprint": fp,
                "title": title,
                "summary": summary or title,
                "body_md": raw_body,
                "category": cat,
                "source_origin": origin,
                "source_name": source_name,
                "source_url": url,
                "credibility_badge": badge,
                "score": score,
                "sentiment": "neutral",
                "validity_window": "72h",
                "tags": [source_name],
                "metrics": metrics,
                "status": "published",
                "published_at": pub_at,
            })
            if is_new:
                created += 1
        except Exception as exc:
            errors += 1
            logger.warning("Failed inserting public item %s: %r", raw_title[:60], exc)

    return {"created": created, "skipped": skipped, "errors": errors}


def _age_hours(item: dict[str, Any]) -> float:
    ts = item.get("published_at") or item.get("created_at") or ""
    if not ts:
        return 72.0
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return 72.0


def _top5_bucket(item: dict[str, Any]) -> str:
    cat = item.get("category") or "ai_dev"
    if cat == "deep_report":
        return "deep_report"
    if cat == "macro":
        txt = ((item.get("title") or "") + " " + (item.get("summary") or "")).upper()
        if any(k in txt for k in ("BTC", "ETH", "SOL", "链上", "加密", "比特币", "以太坊", "质押", "HYPERLIQUID", "币安")):
            return "crypto"
        return "macro"
    return "ai_dev"


def _is_similar_title(t1: str, t2: str) -> bool:
    s1 = re.sub(r"[\s\W_]+", "", (t1 or "").lower())
    s2 = re.sub(r"[\s\W_]+", "", (t2 or "").lower())
    if not s1 or not s2:
        return False
    if s1 in s2 or s2 in s1:
        return True
    g1 = {s1[i:i + 4] for i in range(max(1, len(s1) - 3))}
    g2 = {s2[i:i + 4] for i in range(max(1, len(s2) - 3))}
    overlap = len(g1 & g2) / max(1, min(len(g1), len(g2)))
    return overlap >= 0.45


def generate_daily_top5_rule(db: IntelDB, pick_date: str | None = None) -> dict[str, Any]:
    """Deterministic Daily Top 5 selector with 24h freshness boost, dedup, and 5-slot balance. Zero LLM calls."""
    target_date = pick_date or datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    candidates = db.list_intel(status="published", limit=100)
    pool = [c for c in candidates if c.get("source_origin") != "youtube" and c.get("category") != "deals"]
    if not pool:
        return {"ok": False, "pick_date": target_date, "count": 0, "reason": "no_candidates"}

    def _rank_key(item: dict[str, Any]) -> tuple[float, str]:
        age_h = _age_hours(item)
        # Strong 24h freshness priority + smooth decay for older items
        if age_h <= 24:
            recency = 1.6
        elif age_h <= 48:
            recency = 0.6
        else:
            recency = max(-2.0, -0.35 * ((age_h - 48.0) / 24.0))

        bonus = 0.0
        if item.get("source_origin") == "grok":
            bonus += 0.6
        elif item.get("source_origin") == "rss_official":
            bonus += 0.3
        if item.get("pinned"):
            bonus += 0.25
        # Penalize unverified rumors slightly
        if "传闻" in (item.get("title") or "") or "未证实" in (item.get("title") or ""):
            bonus -= 1.0
        return (float(item.get("score") or 7.5) + bonus + recency, item.get("published_at") or item.get("created_at") or "")

    pool.sort(key=_rank_key, reverse=True)

    # Balanced 5 slots: 1 macro + 1 crypto + 2 ai_dev + 1 deep_report
    quotas = [("macro", 1), ("crypto", 1), ("ai_dev", 2), ("deep_report", 1)]
    picked: list[dict[str, Any]] = []
    used_ids: set[int] = set()

    def _can_pick(item: dict[str, Any]) -> bool:
        if item["id"] in used_ids:
            return False
        return not any(_is_similar_title(item.get("title", ""), p.get("title", "")) for p in picked)

    for bucket, limit_n in quotas:
        cnt = 0
        for item in pool:
            if cnt >= limit_n:
                break
            if _top5_bucket(item) == bucket and _can_pick(item):
                picked.append(item)
                used_ids.add(item["id"])
                cnt += 1

    # Fill any remaining slots up to 5 from highest ranked non-duplicate items
    for item in pool:
        if len(picked) >= 5:
            break
        if _can_pick(item):
            picked.append(item)
            used_ids.add(item["id"])

    picked.sort(key=_rank_key, reverse=True)
    rows = [
        {
            "intel_id": it["id"],
            "editor_reason": (it.get("summary") or "")[:180],
            "headline_angle": it.get("credibility_badge") or "今日精选",
        }
        for it in picked[:5]
    ]
    db.save_daily_top5(target_date, rows)
    return {"ok": True, "pick_date": target_date, "count": len(rows), "mode": "rule_based_24h"}
