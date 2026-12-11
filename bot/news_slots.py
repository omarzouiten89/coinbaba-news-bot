"""Fixed-time news posts (in place of the old educational tips): at each slot, the freshest
news from CoinDesk, Cointelegraph or Watcher Guru that the channel has not posted yet,
rewritten in Arabic with the news' own image (never the personal photo)."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import List

import httpx

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

from .lessons import due_slot
from .models import Item, SourceRules
from .pipeline import on_topic

log = logging.getLogger(__name__)


async def candidates(settings, storage) -> List[Item]:
    """Fresh, not yet published items from the slot sources, newest first; on-topic ones first."""
    from .rss_source import fetch_feed
    from .web_channel_source import channel_username, fetch_channel
    cfg = settings.news_slots
    names = [str(n).lower() for n in cfg.get("sources") or ["CoinDesk", "Cointelegraph", "@WatcherGuru"]]
    max_age = float(cfg.get("max_age_hours", 4))
    items: List[Item] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for feed in settings.rss_feeds:
            if feed["name"].lower() in names:
                try:
                    items += await fetch_feed(client, feed)
                except Exception as exc:
                    log.warning("News slot: feed %s failed: %s", feed["name"], exc)
        for name in names:
            if name.startswith("@"):
                try:
                    items += await fetch_channel(client, channel_username(name))
                except Exception as exc:
                    log.warning("News slot: channel %s failed: %s", name, exc)
    fresh = [i for i in items if i.age_hours() <= max_age and not storage.was_published(i.key)
             and not storage.get(f"slottry:{i.key}")]  # already refused by the AI: don't pay again
    for i in fresh:
        i.rules = SourceRules()  # plain news, no per-source limits
    fresh.sort(key=lambda i: i.age_hours())
    return sorted(fresh, key=lambda i: not on_topic(i.text, settings.news_topics))  # stable: keeps newest first


async def post_due_news(settings, storage, pipeline) -> bool:
    from .heartbeat import may_publish
    if not may_publish():
        return False
    cfg = settings.news_slots
    if not cfg.get("enabled"):
        return False
    times = [str(t) for t in cfg.get("times") or ["10:00", "15:00", "21:00"]]
    now = datetime.now(ZoneInfo(settings.timezone))
    done = {k[len("newsslot:"):] for k in storage.keys_with_prefix("newsslot:")}
    slot = due_slot(now, times, done)
    if slot is None:
        return False
    key = f"newsslot:{now:%Y-%m-%d}:{slot}"
    tries = int(cfg.get("max_tries", 4))
    for item in (await candidates(settings, storage))[:tries]:
        result = await pipeline.handle(item, featured=True)
        storage.set(f"slottry:{item.key}", "1")
        if result is not None:
            storage.set(key, "1")
            log.info("News slot %s posted from %s", key, item.source)
            return True
    log.info("News slot %s: nothing fresh and new yet, will look again", key)
    return False


async def news_slots_loop(settings, storage, pipeline, alert) -> None:
    while True:
        try:
            posted = await post_due_news(settings, storage, pipeline)
        except Exception as exc:
            posted = False
            log.warning("News slot failed: %s", exc)
        await asyncio.sleep(60 if posted else 600)
