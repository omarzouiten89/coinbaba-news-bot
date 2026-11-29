"""Shares every new Instagram video (Reel) of the owner's account to the Telegram channel:
its cover image, a short line from its caption and the link to watch it.

Reads the account through Meta's official API, one of:
- IG_ACCESS_TOKEN: an "Instagram API with Instagram Login" token (graph.instagram.com/me);
- otherwise FB_PAGE_TOKEN: the Facebook Page token, when the Instagram professional
  account is linked to that Page (needs the instagram_basic permission).

Safe by design:
- the first run only remembers the videos already there (no flood of old videos);
- a video older than `max_age_hours` is never shared;
- before posting, the public channel page (t.me/s/...) is checked for the link,
  so the Mac bot and the GitHub bot never share the same video twice.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timezone
from typing import List, Optional

import httpx

from .textutils import remove_links_and_mentions

log = logging.getLogger(__name__)

FIELDS = "id,media_type,media_product_type,permalink,thumbnail_url,media_url,caption,timestamp"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124 Safari/537.36"}


class InstagramError(Exception):
    pass


def is_video(m: dict) -> bool:
    return m.get("media_type") == "VIDEO" or m.get("media_product_type") == "REELS"


def shortcode(permalink: str) -> str:
    m = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", permalink or "")
    return m.group(1) if m else ""


def caption_line(caption: str, limit: int = 220) -> str:
    """The first meaningful line(s) of the caption, without hashtags, links or @mentions."""
    text = remove_links_and_mentions(caption or "")
    text = re.sub(r"#\S+", "", text)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    out = ""
    for line in lines:
        nxt = (out + "\n" + line).strip()
        if len(nxt) > limit:
            break
        out = nxt
    if not out and lines:
        out = lines[0][:limit].rstrip() + "…"
    return out


def build_text(m: dict, cfg: dict) -> str:
    title = cfg.get("title", "🎬 فيديو جديد على إنستغرام")
    link_text = cfg.get("link_text", "👈 شاهد الفيديو كاملاً")
    line = caption_line(m.get("caption", ""))
    parts = [f"<b>{html.escape(title)}</b>"]
    if line:
        parts.append(html.escape(line))
    parts.append(f'<a href="{html.escape(m["permalink"], quote=True)}">{html.escape(link_text)}</a>')
    return "\n\n".join(parts)


def _age_hours(m: dict) -> float:
    try:
        ts = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
    except (KeyError, ValueError):
        return 0.0
    return (datetime.now(timezone.utc) - ts).total_seconds() / 3600


async def fetch_media(client: httpx.AsyncClient, settings, limit: int = 12) -> List[dict]:
    cfg = settings.instagram
    version = cfg.get("graph_version", "v22.0")
    if settings.ig_access_token:
        url = f"https://graph.instagram.com/{version}/me/media"
        token = settings.ig_access_token
    elif settings.fb_page_token:
        token = settings.fb_page_token
        ig_id = settings.ig_user_id
        if not ig_id:
            page = settings.fb_page_id or (settings.facebook or {}).get("page")
            if not page:
                raise InstagramError("no FB_PAGE_ID / facebook.page to find the Instagram account")
            r = await client.get(f"https://graph.facebook.com/{version}/{page}",
                                 params={"fields": "instagram_business_account", "access_token": token})
            data = r.json()
            if "error" in data:
                raise InstagramError(data["error"].get("message", "page lookup failed"))
            ig_id = (data.get("instagram_business_account") or {}).get("id")
            if not ig_id:
                raise InstagramError("the Facebook Page has no linked Instagram professional account")
        url = f"https://graph.facebook.com/{version}/{ig_id}/media"
    else:
        raise InstagramError("no IG_ACCESS_TOKEN or FB_PAGE_TOKEN")
    r = await client.get(url, params={"fields": FIELDS, "limit": limit, "access_token": token})
    data = r.json()
    if "error" in data:
        raise InstagramError(data["error"].get("message", "media request failed"))
    return data.get("data", [])


async def already_in_channel(client: httpx.AsyncClient, channel_handle: str, code: str) -> bool:
    """True if the public channel page already has a post with this video's link."""
    if not channel_handle or not code:
        return False
    try:
        r = await client.get(f"https://t.me/s/{channel_handle.lstrip('@')}", headers=HEADERS,
                             follow_redirects=True)
        return code in r.text
    except httpx.HTTPError:
        return False


async def share_new_videos(settings, storage, publisher) -> int:
    """Posts the new videos (oldest first). Returns how many were posted."""
    from .heartbeat import may_publish
    if not may_publish():
        return 0
    cfg = settings.instagram
    max_age = float(cfg.get("max_age_hours", 48))
    async with httpx.AsyncClient(timeout=30) as client:
        media = [m for m in await fetch_media(client, settings) if is_video(m) and m.get("permalink")]
        if not storage.get("ig:seeded"):
            for m in media:
                storage.mark_seen(f"ig:{m['id']}")
            storage.set("ig:seeded", datetime.now(timezone.utc).isoformat())
            log.info("Instagram: first run, %d existing video(s) remembered, none posted", len(media))
            return 0
        posted = 0
        for m in reversed(media):  # the API lists newest first
            key = f"ig:{m['id']}"
            if storage.is_seen(key):
                continue
            if _age_hours(m) > max_age:
                storage.mark_seen(key)
                continue
            code = shortcode(m["permalink"])
            if await already_in_channel(client, cfg.get("channel_handle", ""), code):
                storage.mark_seen(key)
                log.info("Instagram: %s is already in the channel", code)
                continue
            image = None
            cover = m.get("thumbnail_url") or m.get("media_url")
            if cover:
                try:
                    r = await client.get(cover, follow_redirects=True)
                    if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
                        image = r.content
                except httpx.HTTPError as exc:
                    log.warning("Instagram cover download failed: %s", exc)
            msg_id = await publisher.send_post(build_text(m, cfg), image, is_html=True)
            if msg_id is None and not publisher.dry_run:
                return posted  # standby: try again next time
            storage.mark_seen(key)
            posted += 1
            log.info("Instagram video shared: %s", m["permalink"])
        return posted


async def instagram_loop(settings, storage, publisher, alert) -> None:
    every = int(settings.instagram.get("check_minutes", 10)) * 60
    failures = 0
    while True:
        try:
            await share_new_videos(settings, storage, publisher)
            failures = 0
        except Exception as exc:
            failures += 1
            log.warning("Instagram check failed: %s", exc)
            if failures == 3:
                await alert(f"⚠️ Instagram: {exc}")
        await asyncio.sleep(every)
