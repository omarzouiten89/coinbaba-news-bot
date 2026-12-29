"""Scheduled posts for the COINBABA Facebook Page, written in scheduled_posts.yaml.

Each post is handed to Facebook's own scheduler as soon as the bot sees it, so Facebook
publishes it at the exact minute (the bot does not need to be running at that time).
A post whose time is already near or just past is published right away (up to 6 hours late).
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import httpx
import yaml

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

from .config import BASE_DIR
from .facebook import facebook_text
from .textutils import remove_links_and_mentions

log = logging.getLogger(__name__)

SCHEDULE_FILE = BASE_DIR / "scheduled_posts.yaml"
MIN_AHEAD = 11 * 60          # Facebook only schedules 10 minutes to 30 days ahead
MAX_AHEAD = 29 * 24 * 3600
MAX_LATE = 6 * 3600


def load_posts(path: Path = SCHEDULE_FILE) -> List[dict]:
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [p for p in (data.get("posts") or []) if isinstance(p, dict) and p.get("time") and p.get("text")]


def post_key(post: dict) -> str:
    raw = f"{post['time']}|{post['text']}|{post.get('image') or ''}"
    return "fbsched:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def message_for(post: dict, max_tags: int = 5) -> str:
    text = str(post["text"]).strip()
    if "#" in text:  # the owner wrote their own hashtags: keep them, only take links out
        return "\n".join(l.rstrip() for l in remove_links_and_mentions(text).splitlines()).strip()
    return facebook_text(text, str(post.get("kind") or "news"), max_tags)


def post_time(post: dict, tz: str) -> int:
    dt = datetime.strptime(str(post["time"]).strip(), "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz))
    return int(dt.timestamp())


async def load_image(ref: Optional[str]) -> Optional[bytes]:
    if not ref:
        return None
    ref = str(ref).strip()
    if ref.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            resp = await client.get(ref)
            resp.raise_for_status()
            return resp.content
    return (BASE_DIR / ref).read_bytes()


async def schedule_page_posts(settings, storage, fb, alert=None, posts: Optional[List[dict]] = None,
                              now: Optional[float] = None) -> int:
    """Sends every new post of scheduled_posts.yaml to the Page. Returns how many were sent."""
    if fb is None:
        return 0
    posts = load_posts() if posts is None else posts
    now = now or time.time()
    max_tags = int((settings.facebook or {}).get("max_hashtags", 5))
    waiting: Optional[List[str]] = None
    sent = 0
    for post in posts:
        key = post_key(post)
        if storage.get(key):
            continue
        try:
            when = post_time(post, settings.timezone)
            message = message_for(post, max_tags)
            if when < now - MAX_LATE:
                log.info("Scheduled post %s is too old: skipped", post["time"])
                storage.set(key, "too-old")
                continue
            if when > now + MAX_AHEAD:
                continue  # Facebook refuses more than 30 days ahead: sent on a later run
            if waiting is None:
                waiting = [m.strip() for m in await fb.scheduled_messages()]
            if message.strip() in waiting:  # already on Facebook (e.g. the bot's memory was lost)
                storage.set(key, "already-scheduled")
                continue
            image = await load_image(post.get("image"))
            if when < now + MIN_AHEAD:
                post_id = await fb._publish(message, image)
                if image and post.get("story", (settings.facebook or {}).get("stories")):
                    await fb._publish_story(image)
            else:
                post_id = await fb.schedule(message, image, when)
            storage.set(key, str(post_id or "sent"))
            sent += 1
        except Exception as exc:
            log.warning("Scheduled post %s failed: %s", post.get("time"), exc)
            if alert:
                await alert(f"مشكل في منشور فيسبوك المجدول ({post.get('time')}): {str(exc)[:300]}")
    return sent
