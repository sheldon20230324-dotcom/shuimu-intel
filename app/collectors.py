from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx

logger = logging.getLogger("shuimu.collectors")

HEADERS = {
    "User-Agent": "ShuimuIntelBot/2.0 (+https://www.shuimuai.work)",
    "Accept": "application/json, application/xml, text/xml, */*",
}

RSS_FEEDS: list[dict[str, str]] = [
    # AI Official Blogs
    {"name": "OpenAI Official", "url": "https://openai.com/news/rss.xml", "category": "ai_dev", "origin": "rss_official", "badge": "官方一手实锤"},
    {"name": "Cloudflare Blog", "url": "https://blog.cloudflare.com/rss/", "category": "ai_dev", "origin": "rss_official", "badge": "官方一手实锤"},
    {"name": "Hugging Face Blog", "url": "https://huggingface.co/blog/feed.xml", "category": "ai_dev", "origin": "rss_official", "badge": "官方一手实锤"},
    {"name": "Google DeepMind", "url": "https://deepmind.google/blog/rss.xml", "category": "ai_dev", "origin": "rss_official", "badge": "官方一手实锤"},
    {"name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/", "category": "ai_dev", "origin": "rss_official", "badge": "社区实测反馈"},
    # Macro & Crypto Authoritative Feeds
    {"name": "Federal Reserve", "url": "https://www.federalreserve.gov/feeds/press_all.xml", "category": "macro", "origin": "rss_macro", "badge": "官方一手实锤"},
    {"name": "CNBC Markets", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664", "category": "macro", "origin": "rss_macro", "badge": "多源交叉印证"},
    {"name": "CoinDesk", "url": "https://www.coindesk.com/arc/outboundfeeds/rss/", "category": "macro", "origin": "rss_macro", "badge": "多源交叉印证"},
    {"name": "Cointelegraph", "url": "https://cointelegraph.com/rss", "category": "macro", "origin": "rss_macro", "badge": "多源交叉印证"},
    # Curated YouTube Channels (free native RSS)
    {"name": "YT · Matthew Berman", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCawZsQWqfGSbCI5yjkdVkTA", "category": "ai_dev", "origin": "youtube", "badge": "大V个人推演"},
    {"name": "YT · Fireship", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCsBjURrPoezykLs9EqgamOA", "category": "ai_dev", "origin": "youtube", "badge": "社区实测反馈"},
    {"name": "YT · Benjamin Cowen", "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCRvqjQPSeaWn-uEx-w0XOIg", "category": "macro", "origin": "youtube", "badge": "大V个人推演"},
]


def _strip_html(text: str) -> str:
    clean = re.sub(r"<[^>]+>", " ", text or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:600]


async def collect_github_trending(client: httpx.AsyncClient, limit: int = 8) -> list[dict[str, Any]]:
    since = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    q = f"(ai OR llm OR agent OR mcp) created:>{since}"
    url = "https://api.github.com/search/repositories"
    params = {"q": q, "sort": "stars", "order": "desc", "per_page": limit}
    items: list[dict[str, Any]] = []
    try:
        r = await client.get(url, params=params, headers={**HEADERS, "Accept": "application/vnd.github+json"})
        r.raise_for_status()
        for repo in r.json().get("items", []):
            lic = (repo.get("license") or {}).get("spdx_id") or "Unknown"
            stars = repo.get("stargazers_count", 0)
            lang = repo.get("language") or "Multi"
            desc = repo.get("description") or "无官方简介"
            items.append(
                {
                    "raw_title": f"[GitHub] {repo['full_name']} ({stars}★) - {desc[:120]}",
                    "raw_body": (
                        f"Repo: {repo['full_name']}\nStars: {stars}\nForks: {repo.get('forks_count', 0)}\n"
                        f"Language: {lang}\nLicense: {lic}\nCreated: {repo.get('created_at', '')}\n"
                        f"Topics: {', '.join(repo.get('topics') or [])}\nDescription: {desc}"
                    ),
                    "source_url": repo.get("html_url", ""),
                    "source_origin": "github",
                    "source_name": "GitHub Search",
                    "category_hint": "ai_dev",
                    "badge_hint": "社区实测反馈",
                    "published_at": repo.get("pushed_at") or repo.get("created_at") or "",
                    "metrics": {"stars": stars, "language": lang, "license": lic, "repo": repo["full_name"]},
                }
            )
    except Exception as exc:
        logger.warning("GitHub collection failed: %s", exc)
    return items


async def collect_hackernews(client: httpx.AsyncClient, limit: int = 8) -> list[dict[str, Any]]:
    since_ts = int((datetime.now(timezone.utc) - timedelta(hours=36)).timestamp())
    url = "https://hn.algolia.com/api/v1/search"
    params = {
        "tags": "story",
        "numericFilters": f"created_at_i>{since_ts},points>80",
        "hitsPerPage": limit,
    }
    items: list[dict[str, Any]] = []
    try:
        r = await client.get(url, params=params, headers=HEADERS)
        r.raise_for_status()
        for hit in r.json().get("hits", []):
            title = hit.get("title") or ""
            hn_url = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
            link = hit.get("url") or hn_url
            pts = hit.get("points", 0)
            cmts = hit.get("num_comments", 0)
            items.append(
                {
                    "raw_title": f"[HN {pts}pts/{cmts}c] {title}",
                    "raw_body": f"Title: {title}\nPoints: {pts}, Comments: {cmts}\nAuthor: {hit.get('author', '')}\nHN Discussion: {hn_url}\nTarget URL: {link}",
                    "source_url": link,
                    "source_origin": "hn",
                    "source_name": "Hacker News",
                    "category_hint": "ai_dev",
                    "badge_hint": "社区实测反馈",
                    "published_at": hit.get("created_at", ""),
                    "metrics": {"points": pts, "comments": cmts, "hn_url": hn_url},
                }
            )
    except Exception as exc:
        logger.warning("HN collection failed: %s", exc)
    return items


async def collect_rss_feeds(client: httpx.AsyncClient, max_per_feed: int = 2) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cutoff = datetime.now(timezone.utc) - timedelta(days=5)
    for feed_cfg in RSS_FEEDS:
        try:
            r = await client.get(feed_cfg["url"], headers=HEADERS, follow_redirects=True)
            if r.status_code >= 400:
                logger.warning("RSS %s HTTP %s", feed_cfg["name"], r.status_code)
                continue
            parsed = feedparser.parse(r.text)
            count = 0
            for entry in parsed.entries:
                if count >= max_per_feed:
                    break
                pub_dt = None
                if getattr(entry, "published_parsed", None):
                    pub_dt = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc)
                elif getattr(entry, "updated_parsed", None):
                    pub_dt = datetime(*entry.updated_parsed[:6], tzinfo=timezone.utc)
                if pub_dt and pub_dt < cutoff:
                    continue
                title = (entry.get("title") or "").strip()
                link = (entry.get("link") or "").strip()
                if not title or not link:
                    continue
                summary = _strip_html(entry.get("summary") or entry.get("description") or "")
                items.append(
                    {
                        "raw_title": title,
                        "raw_body": f"Source: {feed_cfg['name']}\nTitle: {title}\nSummary: {summary}\nLink: {link}",
                        "source_url": link,
                        "source_origin": feed_cfg["origin"],
                        "source_name": feed_cfg["name"],
                        "category_hint": feed_cfg["category"],
                        "badge_hint": feed_cfg["badge"],
                        "published_at": pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if pub_dt else "",
                        "metrics": {},
                    }
                )
                count += 1
        except Exception as exc:
            logger.warning("RSS %s failed: %s", feed_cfg["name"], exc)
    return items


async def collect_market_pulse(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    pulse: list[dict[str, Any]] = []

    # 1. CoinGecko BTC / ETH / SOL spot + 24h change
    try:
        r = await client.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={
                "ids": "bitcoin,ethereum,solana",
                "vs_currencies": "usd",
                "include_24hr_change": "true",
            },
            headers=HEADERS,
        )
        if r.status_code == 200:
            data = r.json()
            for idx, (cid, sym) in enumerate([("bitcoin", "BTC/USD"), ("ethereum", "ETH/USD"), ("solana", "SOL/USD")], 1):
                if cid in data:
                    price = data[cid].get("usd", 0)
                    chg = data[cid].get("usd_24h_change", 0.0) or 0.0
                    pulse.append(
                        {
                            "key": f"spot_{cid}",
                            "label": sym,
                            "value": f"${price:,.0f}" if price >= 100 else f"${price:,.2f}",
                            "change": f"{chg:+.2f}%",
                            "direction": "up" if chg > 0.1 else ("down" if chg < -0.1 else "neutral"),
                            "source": "CoinGecko",
                            "url": f"https://www.coingecko.com/en/coins/{cid}",
                            "sort_order": idx,
                        }
                    )
    except Exception as exc:
        logger.warning("CoinGecko pulse failed: %s", exc)

    # 2. Alternative.me Crypto Fear & Greed Index
    try:
        r = await client.get("https://api.alternative.me/fng/?limit=1", headers=HEADERS)
        if r.status_code == 200:
            d = (r.json().get("data") or [{}])[0]
            val = int(d.get("value", 50))
            cls = d.get("value_classification", "Neutral")
            pulse.append(
                {
                    "key": "crypto_fng",
                    "label": "加密恐慌贪婪",
                    "value": f"{val} / 100",
                    "change": cls,
                    "direction": "up" if val >= 60 else ("down" if val <= 40 else "neutral"),
                    "source": "Alternative.me",
                    "url": "https://alternative.me/crypto/fear-and-greed-index/",
                    "sort_order": 4,
                }
            )
    except Exception as exc:
        logger.warning("FNG pulse failed: %s", exc)

    # 3. Polymarket top active prediction markets
    try:
        r = await client.get(
            "https://gamma-api.polymarket.com/events",
            params={"active": "true", "closed": "false", "order": "volume24hr", "ascending": "false", "limit": 5},
            headers=HEADERS,
        )
        if r.status_code == 200:
            events = r.json()
            for idx, ev in enumerate(events[:3], 10):
                title = (ev.get("title") or "").strip()
                slug = ev.get("slug") or ""
                vol = float(ev.get("volume24hr") or 0)
                if title:
                    pulse.append(
                        {
                            "key": f"poly_{idx}",
                            "label": f"Polymarket #{idx-9}",
                            "value": title[:46] + ("…" if len(title) > 46 else ""),
                            "change": f"24h ${vol/1e6:.1f}M" if vol >= 1e6 else f"24h ${vol/1e3:.0f}K",
                            "direction": "neutral",
                            "source": "Polymarket",
                            "url": f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com",
                            "sort_order": idx,
                        }
                    )
    except Exception as exc:
        logger.warning("Polymarket pulse failed: %s", exc)

    return pulse


NOISE_KEYWORDS = (
    "sponsored",
    "partner content",
    "press release:",
    "hiring",
    "who is hiring",
    "podcast episode",
    "giveaway",
    "airdrop claim",
    "price prediction",
)


def _passes_stage1_filter(title: str, origin: str) -> bool:
    t = (title or "").lower()
    if not t or len(t) < 8:
        return False
    # Official sources bypass noise keyword filtering
    if origin == "rss_official":
        return True
    return not any(bad in t for bad in NOISE_KEYWORDS)


async def collect_all_public() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    timeout = httpx.Timeout(20.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        gh = await collect_github_trending(client, limit=8)
        hn = await collect_hackernews(client, limit=8)
        rss = await collect_rss_feeds(client, max_per_feed=2)
        pulse = await collect_market_pulse(client)
    combined = [x for x in (gh + hn + rss) if _passes_stage1_filter(x.get("raw_title", ""), x.get("source_origin", ""))]
    return combined, pulse
