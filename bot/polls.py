"""One poll a day, of a different kind each day: a question about the followers, a quiz, or the news."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone

import httpx

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    from backports.zoneinfo import ZoneInfo  # type: ignore

from .lessons import due_slot
from .community import question as community_question
from .quiz import question as quiz_question
from .rss_source import HEADERS

log = logging.getLogger(__name__)

EVENT_TOPIC = ("The most important economic event in the recent channel headlines: what do followers think "
               "its impact will be")

# Four different kinds in a row, always from the date, so the Mac and GitHub agree on the poll of the day.
ROTATION = ["community", "quiz", "community", "event"]
START = date(2026, 12, 27)


def plan_for_day(day) -> tuple:
    """(kind, index): community = question about the followers (community.py), quiz = one right answer
    (quiz.py), event = the AI asks about the news of the moment."""
    n = (day - START).days
    kind = ROTATION[n % 4]
    index = (n // 4) * 2 + (1 if n % 4 == 2 else 0) if kind == "community" else n // 4
    return kind, index


async def poll_already_in_channel(public_name: str, since_utc: datetime) -> bool:
    """Hybrid safety: did the other bot already post a poll in the channel since `since_utc`?"""
    if not public_name:
        return False
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            page = (await client.get(f"https://t.me/s/{public_name}", headers=HEADERS, follow_redirects=True)).text
    except httpx.HTTPError:
        return False
    for block in page.split('class="tgme_widget_message_wrap')[1:]:
        if "tgme_widget_message_poll" not in block:
            continue
        m = re.search(r'<time[^>]+datetime="([^"]+)"', block)
        if m and datetime.fromisoformat(m.group(1)).astimezone(timezone.utc) >= since_utc:
            return True
    return False


async def post_due_poll(settings, storage, rewriter, publisher, pipeline=None) -> bool:
    from .heartbeat import may_publish
    if not may_publish():  # standby: wait, the slot stays open
        return False
    cfg = settings.polls
    if not cfg.get("enabled"):
        return False
    times = [str(t) for t in cfg.get("times") or ["19:00"]]
    now = datetime.now(ZoneInfo(settings.timezone))
    done = {k[len("poll:"):] for k in storage.keys_with_prefix("poll:")}
    slot = due_slot(now, times, done)
    if slot is None:
        return False
    key = f"poll:{now:%Y-%m-%d}:{slot}"
    h, m = (int(x) for x in times[slot].split(":"))
    slot_start = now.replace(hour=h, minute=m, second=0, microsecond=0).astimezone(timezone.utc)
    if await poll_already_in_channel(settings.target_channel_public.lstrip("@"), slot_start - timedelta(minutes=1)):
        storage.set(key, "posted-by-other")
        return False
    kind, index = plan_for_day(now.date())
    poll = None
    if kind == "quiz":
        poll = quiz_question(index)
    elif kind == "event" and pipeline is not None:
        headlines = [h for h in await pipeline.published_headlines()
                     if not h.startswith(("📚", "☀️", "💼"))][:15]
        if headlines:
            topic = EVENT_TOPIC + "\nRecent channel headlines:\n" + "\n".join(f"- {h}" for h in headlines)
            last = storage.get("lastpoll:event")
            if last:
                topic += f"\nLast time you asked: \"{last}\". Use a different subject and a different wording."
            try:
                poll = await rewriter.write_poll("opinion", topic)
                poll.correct_index = None
                storage.set("lastpoll:event", poll.question)
            except Exception as exc:
                log.warning("News poll failed (%s): using the question bank", exc)
    if poll is None:
        poll = community_question(index if kind == "community" else index + 14)  # +14: far from this week's ones
    await publisher.send_poll(poll.question, poll.options, poll.correct_index, poll.explanation)
    storage.set(key, "1")
    log.info("Poll posted (%s): %s", kind, poll.question)
    return True


async def polls_loop(settings, storage, rewriter, publisher, alert, pipeline=None) -> None:
    while True:
        try:
            await post_due_poll(settings, storage, rewriter, publisher, pipeline)
        except Exception as exc:
            log.warning("Poll failed: %s", exc)
            await alert(f"ما قدرتش ننشر الاستطلاع اليومي: {str(exc)[:200]}")
            await asyncio.sleep(600)
        await asyncio.sleep(60)
