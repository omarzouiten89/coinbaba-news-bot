"""The heart of the bot: new item -> checks -> AI rewrite -> publish."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable, List, Optional

import httpx

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

from .models import Item
from .publisher import CAPTION_LIMIT, MESSAGE_LIMIT
from .rewriter import RewriterError
from .rss_source import download_image, find_og_image
from .storage import Storage
from .textutils import fingerprint, fit, remove_links_and_mentions, same_story

log = logging.getLogger(__name__)

MIN_SOURCE_CHARS = 25


def on_topic(text: str, topics: list) -> bool:
    """True when `topics` is empty or the text mentions one of them as a whole word."""
    if not topics:
        return True
    low = text.lower()
    for t in topics:
        t = str(t).lower()
        if re.search(r"(?<![\w])" + re.escape(t) + r"(?![\w])", low):
            return True
    return False


class Pipeline:
    def __init__(self, settings, storage: Storage, rewriter, publisher,
                 alert: Callable[[str], Awaitable[None]]):
        self.settings = settings
        self.storage = storage
        self.rewriter = rewriter
        self.publisher = publisher
        self.alert = alert
        self.queue: "asyncio.Queue[Item]" = asyncio.Queue()
        self.tz = ZoneInfo(settings.timezone)
        self._http = httpx.AsyncClient(timeout=30)
        self.published = 0
        self._retries: dict = {}
        self._channel_cache: tuple = (-1e9, [])

    async def published_headlines(self, hours: int = 24) -> List[str]:
        """Headlines already in the channel: from our own memory AND from the channel's public page,
        so the Mac bot and the GitHub bot never repeat what the other one posted (hybrid mode)."""
        own = self.storage.recent_headlines(hours=hours)
        public = (self.settings.target_channel_public or "").strip().lstrip("@")
        if not public:
            return own
        now = time.monotonic()
        if now - self._channel_cache[0] > 120:
            try:
                from .web_channel_source import fetch_channel
                items = await fetch_channel(self._http, public)
                self._channel_cache = (now, [(i.published_at, i.text.splitlines()[0][:200]) for i in items[-25:]])
            except Exception as exc:
                log.info("Could not read own channel page: %s", exc)
        merged = list(dict.fromkeys([h for _, h in self._channel_cache[1][::-1]] + own))
        return merged[:60]

    async def analyses_today(self) -> int:
        """Analyses of today, from our own memory or the channel page (the other bot's), whichever is higher."""
        await self.published_headlines()  # refreshes the channel cache
        today = self.local_date()
        public = sum(1 for when, h in self._channel_cache[1]
                     if h.startswith("📊 تحليل") and when.astimezone(self.tz).strftime("%Y-%m-%d") == today)
        return max(public, self.storage.count_category_on(today, "analysis"))

    def local_date(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    async def submit(self, item: Item) -> None:
        """Called by every source. Cheap checks only; the slow work happens in the worker."""
        if not self.storage.mark_seen(item.key):
            return  # already handled
        if len(remove_links_and_mentions(item.text)) < MIN_SOURCE_CHARS:
            log.info("Skip (too short) %s", item.key)
            return
        if not self.storage.mark_seen("fp:" + fingerprint(item.text)):
            log.info("Skip (same text already seen) %s", item.key)
            return
        if item.age_hours() > self.settings.max_item_age_hours:
            log.info("Skip (too old) %s", item.key)
            return
        await self.queue.put(item)

    async def drain_once(self) -> None:
        """GitHub mode: handle everything queued, then return. A news item that failed because
        Gemini was busy is 'forgotten' so the next run (10 minutes later) tries it again."""
        while not self.queue.empty():
            item = self.queue.get_nowait()
            try:
                await self.handle(item)
            except RewriterError as exc:
                log.warning("Gemini busy, %s will be retried next run (%s)", item.key, str(exc)[:120])
                self.storage.unmark_seen(item.key)
                self.storage.unmark_seen("fp:" + fingerprint(item.text))
            except Exception as exc:
                log.exception("Failed on %s", item.key)
                await self.alert(f"خطأ أثناء معالجة خبر من {item.source}: {exc}")

    async def worker(self) -> None:
        while True:
            item = await self.queue.get()
            try:
                await self.handle(item)
            except RewriterError as exc:
                # Gemini busy: put the news back in the queue and try again later (max 3 times).
                tries = self._retries.get(item.key, 0) + 1
                self._retries[item.key] = tries
                if tries <= 3 and "HTTP 40" not in str(exc):
                    log.warning("Gemini busy, will retry %s in 5 min (try %d/3)", item.key, tries)
                    asyncio.get_running_loop().call_later(300, self.queue.put_nowait, item)
                else:
                    await self.alert(f"مشكل في الذكاء الاصطناعي (Gemini): {str(exc)[:300]}")
            except Exception as exc:
                log.exception("Failed on %s", item.key)
                await self.alert(f"خطأ أثناء معالجة خبر من {item.source}: {exc}")
            finally:
                self.queue.task_done()

    def in_quiet_hours(self, now: Optional[datetime] = None) -> bool:
        q = self.settings.quiet_hours or {}
        if not q.get("start") or not q.get("end"):
            return False
        now = now or datetime.now(self.tz)
        cur = now.hour * 60 + now.minute
        sh, sm = (int(x) for x in str(q["start"]).split(":"))
        eh, em = (int(x) for x in str(q["end"]).split(":"))
        start, end = sh * 60 + sm, eh * 60 + em
        return start <= cur < end if start < end else (cur >= start or cur < end)

    def news_too_soon(self) -> bool:
        gap = self.settings.news_min_gap_minutes
        last = self.storage.last_news_at()
        if not gap or not last:
            return False
        try:
            then = datetime.fromisoformat(last)
        except ValueError:
            return False
        return (datetime.now(timezone.utc) - then).total_seconds() < gap * 60

    def defer(self, item: Item) -> None:
        """Forget the item so the source loop offers it again later (e.g. after quiet hours)."""
        self.storage.unmark_seen(item.key)
        self.storage.unmark_seen("fp:" + fingerprint(item.text))

    async def handle(self, item: Item, featured: bool = False) -> Optional[int]:
        """featured=True: the news of a fixed time slot (10:00, 15:00, 21:00): it skips the daily limit,
        the gap between news and the per-source limit, and is not silent."""
        from .heartbeat import may_publish
        if not may_publish():  # the Mac just woke up / can't reach GitHub: GitHub posts this one
            log.info("Standby: %s left to GitHub", item.key)
            return None
        today = self.local_date()
        rules = item.rules
        is_news = rules.kind != "analysis"
        quiet = self.in_quiet_hours()
        if quiet and not is_news:
            self.defer(item)  # analyses wait for the morning
            return None
        breaking_only = False
        if is_news and not featured:
            news_today = self.storage.count_news_on(today)
            if news_today >= self.settings.daily_limit + self.settings.breaking_daily_max:
                log.info("Daily news limit reached, skipping %s", item.key)
                return None
            breaking_only = news_today >= self.settings.daily_limit
        if item.age_hours() > self.settings.max_item_age_hours:
            return None
        if rules.keywords and not any(k in item.text.lower() for k in rules.keywords):
            log.info("Skip (no keyword match) %s", item.key)
            return None
        if not on_topic(item.text, self.settings.news_topics):  # news and analyses alike
            log.info("Skip (not gold / bitcoin / big stocks) %s", item.key)
            return None
        if not is_news and self.settings.analysis_daily_max is not None:
            if await self.analyses_today() >= self.settings.analysis_daily_max:
                log.info("Skip (analysis of the day already posted) %s", item.key)
                return None
            if item.source == self.storage.last_source("analysis") and datetime.now(self.tz).hour < 16:
                self.defer(item)  # not the same source two days in a row, unless nothing else came by 16:00
                return None
        too_soon = is_news and not featured and self.news_too_soon()
        if not featured and rules.daily_max is not None and self.storage.count_posts_by_source(today, item.source) >= rules.daily_max:
            log.info("Skip (daily max %d reached for %s) %s", rules.daily_max, item.source, item.key)
            return None

        # Image: Telegram items already carry bytes; for websites we download it.
        if item.image is None and not item.image_url and item.link:
            item.image_url = await find_og_image(self._http, item.link)
        if item.image is None and item.image_url:
            item.image = await download_image(self._http, item.image_url)
        has_image = item.image is not None

        limit = CAPTION_LIMIT if has_image else MESSAGE_LIMIT
        target_chars = 950 if has_image else 1800
        decision = await self.rewriter.process(
            item.text, has_image, await self.published_headlines(hours=72), target_chars, kind=rules.kind
        )
        if not decision.publish or decision.duplicate:
            log.info("Not published (%s): %s", decision.reason or "rejected", item.key)
            return None
        min_importance = rules.min_importance or (self.settings.news_min_importance if is_news else 0)
        if decision.importance < min_importance:
            log.info("Not published (importance %d < %d): %s", decision.importance, min_importance, item.key)
            return None
        breaking = is_news and decision.breaking and decision.importance >= 9
        if breaking_only and not breaking:
            log.info("Not published (only breaking news outside the fixed slots): %s", item.key)
            return None
        if too_soon and not breaking:
            log.info("Not published (less than %d min after the last news): %s",
                     self.settings.news_min_gap_minutes, item.key)
            return None
        if quiet and not breaking:
            log.info("Not published (quiet hours, not breaking): %s", item.key)
            return None

        text = fit(remove_links_and_mentions(decision.post), limit)
        if len(text) < 30:
            log.info("Rewrite too short, skipping %s", item.key)
            return None

        title = text.splitlines()[0]
        if any(same_story(title, h) for h in await self.published_headlines(hours=72)
               if not h.startswith(("☀️", "📚", "💼"))):
            log.info("Not published (same story as a recent post): %s", title)
            return None

        silent = self.settings.silent_news and not breaking and not featured
        message_id = await self.publisher.send_post(text, item.image, silent=silent,
                                                    fb_kind="news" if is_news else "analysis",
                                                    importance=decision.importance,
                                                    share=featured or breaking)
        headline = text.splitlines()[0][:200]
        category = "analysis" if not is_news else ("featured" if featured else decision.category)
        self.storage.add_post(today, item.source, item.key, category, headline, text, message_id)
        self.published += 1
        log.info("Published (%s) from %s: %s", decision.category, item.source, headline)
        return message_id or 0

    async def close(self) -> None:
        await self._http.aclose()
