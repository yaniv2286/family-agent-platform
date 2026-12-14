"""Collectors for publicly configured job sources."""
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from loguru import logger

from .classification import clean_text
from .config import csv_env

HTTP_TIMEOUT = httpx.Timeout(30.0)
HEADERS = {"User-Agent": "RelocateUSA-Agent/1.0"}


def _job(source: str, external_id: str, title: str, company: str,
         location: str = "", url: str = "", description: str = "",
         posted_at: Optional[datetime] = None, track: str = "external") -> dict:
    return {
        "source": source,
        "external_id": str(external_id or url or title)[:500],
        "track": track,
        "title": clean_text(title),
        "company": clean_text(company),
        "location": clean_text(location),
        "url": url,
        "description": clean_text(description),
        "posted_at": posted_at,
    }


async def _get_json(client: httpx.AsyncClient, url: str):
    resp = await client.get(url, headers=HEADERS)
    resp.raise_for_status()
    return resp.json()


async def collect_greenhouse(slugs: Optional[list[str]] = None) -> list[dict]:
    slugs = (csv_env("RELOC_GREENHOUSE_COMPANIES") or csv_env("RELOCATION_GREENHOUSE_COMPANIES")) if slugs is None else slugs
    out: list[dict] = []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        for slug in slugs:
            source = f"greenhouse:{slug}"
            url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
            try:
                data = await _get_json(client, url)
                for item in data.get("jobs") or []:
                    title = item.get("title") or ""
                    if not title:
                        continue
                    out.append(_job(
                        source=source,
                        external_id=str(item.get("id") or item.get("absolute_url") or title),
                        title=title,
                        company=item.get("company", {}).get("name") if isinstance(item.get("company"), dict) else slug,
                        location=(item.get("location") or {}).get("name") or "",
                        url=item.get("absolute_url") or "",
                        description=item.get("content") or item.get("description") or "",
                        posted_at=_parse_datetime(item.get("updated_at")),
                    ))
            except Exception:
                logger.exception("Greenhouse collection failed", source=source)
    return out


async def collect_lever(slugs: Optional[list[str]] = None) -> list[dict]:
    slugs = (csv_env("RELOC_LEVER_COMPANIES") or csv_env("RELOCATION_LEVER_COMPANIES")) if slugs is None else slugs
    out: list[dict] = []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True) as client:
        for slug in slugs:
            source = f"lever:{slug}"
            url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            try:
                rows = await _get_json(client, url)
                if not isinstance(rows, list):
                    continue
                for item in rows:
                    title = item.get("text") or item.get("title") or ""
                    if not title:
                        continue
                    categories = item.get("categories") or {}
                    description = "\n".join(str(v) for v in (
                        item.get("descriptionPlain"),
                        item.get("description"),
                        item.get("additionalPlain"),
                        item.get("additional"),
                        item.get("lists"),
                    ) if v)
                    out.append(_job(
                        source=source,
                        external_id=str(item.get("id") or item.get("hostedUrl") or title),
                        title=title,
                        company=slug,
                        location=categories.get("location") or "",
                        url=item.get("hostedUrl") or item.get("applyUrl") or "",
                        description=description,
                        posted_at=_parse_datetime(item.get("createdAt")),
                    ))
            except Exception:
                logger.exception("Lever collection failed", source=source)
    return out


async def collect_rss(feeds: Optional[list[str]] = None) -> list[dict]:
    feeds = (csv_env("RELOC_JOB_RSS_FEEDS") or csv_env("RELOCATION_JOB_RSS_FEEDS")) if feeds is None else feeds
    if not feeds:
        return []
    try:
        import feedparser
    except ImportError:
        logger.warning("feedparser is not installed; skipping relocation RSS sources")
        return []
    out: list[dict] = []
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True, headers=HEADERS) as client:
        for feed in feeds:
            source = f"rss:{feed}"
            try:
                resp = await client.get(feed)
                resp.raise_for_status()
                parsed = feedparser.parse(resp.content)
                feed_title = parsed.feed.get("title", "") if parsed.feed else ""
                for entry in parsed.entries[:80]:
                    title = entry.get("title") or ""
                    link = entry.get("link") or ""
                    if not (title or link):
                        continue
                    published = None
                    ts = entry.get("published_parsed") or entry.get("updated_parsed")
                    if ts:
                        published = datetime(*ts[:6])
                    summary = entry.get("summary") or entry.get("description") or title
                    company, sep, role = title.partition(" - ")
                    if sep:
                        company_name, title_text = company, role
                    else:
                        company_name, title_text = feed_title, title
                    out.append(_job(
                        source=source,
                        external_id=entry.get("id") or link or title,
                        title=title_text,
                        company=company_name or feed_title or "Unknown",
                        location=entry.get("location") or "",
                        url=link,
                        description=summary,
                        posted_at=published,
                    ))
            except Exception:
                logger.exception("Relocation RSS collection failed", source=source)
    return out


async def collect_seed(path: Optional[str] = None) -> list[dict]:
    configured = path if path is not None else (os.getenv("RELOC_SEED_FILE") or os.getenv("RELOCATION_JOB_SEED_FILE", ""))
    if not configured:
        return []
    p = Path(configured)
    if not p.exists():
        logger.warning("Relocation seed file not found", path=str(p))
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        rows = data.get("jobs", data) if isinstance(data, dict) else data
        out = []
        for i, item in enumerate(rows or []):
            out.append(_job(
                source=item.get("source") or f"seed:{p.name}",
                external_id=item.get("external_id") or item.get("url") or f"seed-{i}",
                track=item.get("track") or "external",
                title=item.get("title") or "",
                company=item.get("company") or "Unknown",
                location=item.get("location") or "",
                url=item.get("url") or "",
                description=item.get("description") or "",
                posted_at=_parse_datetime(item.get("posted_at")),
            ))
        return [j for j in out if j["title"] and j["company"]]
    except Exception:
        logger.exception("Relocation seed collection failed", path=str(p))
        return []


async def collect_kla_feed() -> list[dict]:
    url = os.getenv("RELOC_KLA_FEED_URL") or os.getenv("RELOCATION_KLA_FEED_URL", "")
    if not url:
        return []
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True, headers=HEADERS) as client:
            data = await _get_json(client, url)
        rows = data.get("jobs", data) if isinstance(data, dict) else data
        return [
            _job(
                source="kla:internal",
                external_id=item.get("id") or item.get("url") or item.get("title") or "",
                track="kla_internal",
                title=item.get("title") or "",
                company=item.get("company") or "KLA",
                location=item.get("location") or "United States",
                url=item.get("url") or "",
                description=item.get("description") or "",
                posted_at=_parse_datetime(item.get("posted_at")),
            )
            for item in rows or []
            if item.get("title")
        ]
    except Exception:
        logger.exception("KLA internal relocation feed failed")
        return []


async def collect_arbeitnow() -> list[dict]:
    if os.getenv("RELOC_ARBEITNOW", "0") != "1":
        return []
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=True, headers=HEADERS) as client:
            data = await _get_json(client, "https://www.arbeitnow.com/api/job-board-api")
    except Exception:
        logger.exception("Arbeitnow relocation collection failed")
        return []
    return [
        _job(
            source="arbeitnow",
            external_id=item.get("slug") or item.get("url") or item.get("title") or "",
            title=item.get("title") or "",
            company=item.get("company_name") or "",
            location=item.get("location") or "",
            url=item.get("url") or "",
            description=item.get("description") or "",
            posted_at=_parse_datetime(item.get("created_at")),
        )
        for item in data.get("data") or []
        if item.get("title") and item.get("company_name")
    ]


async def collect_jobs() -> list[dict]:
    collected: list[dict] = []
    for collector in (collect_greenhouse, collect_lever, collect_rss, collect_seed, collect_kla_feed, collect_arbeitnow):
        collected.extend(await collector())
    return collected


def _parse_datetime(value) -> Optional[datetime]:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.utcfromtimestamp(value / 1000 if value > 10_000_000_000 else value)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None
