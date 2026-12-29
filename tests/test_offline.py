"""Offline tests: no Telegram, no AI, no internet.   Run:  python3 -m unittest discover tests"""
import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import Settings  # noqa: E402
from bot.models import Item  # noqa: E402
from bot.pipeline import Pipeline  # noqa: E402
from bot.rewriter import Decision, FakeRewriter, parse_decision  # noqa: E402
from bot.rss_source import parse_feed  # noqa: E402
from bot.storage import Storage  # noqa: E402
from bot.textutils import fingerprint, fit, remove_links_and_mentions, to_telegram_html  # noqa: E402

SAMPLE_RSS = b"""<?xml version="1.0"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>T</title>
<item><title>Bitcoin hits $100,000</title><guid>a1</guid><link>https://example.com/a1</link>
<pubDate>Tue, 24 Nov 2026 12:00:00 +0000</pubDate>
<description><![CDATA[<p><img src="https://example.com/img1.png"></p><p>BTC rose 5% today.</p>]]></description>
<media:content url="https://example.com/img1.png" type="image/png" medium="image"/></item>
<item><title>Gold falls</title><guid>a0</guid><link>https://example.com/a0</link>
<pubDate>Tue, 24 Nov 2026 11:00:00 +0000</pubDate><description>Gold fell 1%.</description></item>
</channel></rss>"""


class FakePublisher:
    def __init__(self):
        self.sent = []

    async def send_post(self, text, image, silent=False, **_):
        self.sent.append((text, image))
        self.silent = getattr(self, "silent", []) + [silent]
        return len(self.sent)


def make_settings(**kw):
    base = dict(bot_token="", api_id=None, api_hash="", gemini_api_key="", gemini_model="x",
                owner_chat_id=None, target_channel=None, daily_limit=60, llm_min_interval_seconds=0)
    base.update(kw)
    return Settings(**base)


def make_item(key, text, image=b"img", hours_old=0.1):
    return Item(key=key, source="test", text=text, image=image,
                published_at=datetime.now(timezone.utc) - timedelta(hours=hours_old))


async def no_alert(_):
    pass


class GrowthTests(unittest.TestCase):
    """5-6 posts a day, no repeated story, share buttons, quizzes, clean morning headlines."""

    def test_same_story(self):
        from bot.textutils import same_story
        a = "📈 بيتكوين تقترب من 50 ألف دولار بدعم من تراجع التوترات السياسية"
        self.assertTrue(same_story(a, "📈 بيتكوين تقترب من مستوى 50 ألف دولار بدعم هبوط النفط وانتعاش التكنولوجيا"))
        self.assertFalse(same_story("🚨 تراجع البيتكوين دون مستوى 45,000 دولار مع أسهم التكنولوجيا",
                                    "🚀 البيتكوين يستعيد مستويات 45,000 دولار مدعوماً بانتعاش أسهم التكنولوجيا"))
        self.assertFalse(same_story("🚨 تراجع البيتكوين إلى ما دون 49,000 دولار ترقباً لبيانات التضخم",
                                    "🚨 تراجع البيتكوين دون 48,000 دولار ترقباً لبيانات التضخم"))
        self.assertFalse(same_story("🚨 اختراق منصة Coinbase وسرقة 80 مليون دولار", a))

    def test_limits(self):
        from bot.models import SourceRules

        class Rw(FakeRewriter):
            async def process(self, text, *args, **k):
                self.calls += 1
                big = "Fed" in text
                return Decision(publish=True, breaking=big, importance=9 if big else 7,
                                post=f"📰 {text}\nنص الخبر هنا بما يكفي من الطول")

        async def scenario():
            storage, pub = Storage(":memory:"), FakePublisher()
            p = Pipeline(make_settings(daily_limit=0, breaking_daily_max=2, analysis_daily_max=1),
                         storage, Rw(), pub, no_alert)
            texts = ["Bitcoin moves sideways in a calm session", "Fed cuts rates sharply today in surprise",
                     "Fed governor resigns after scandal tonight", "Fed announces emergency liquidity program"]
            for n, text in enumerate(texts):
                await p.handle(make_item(f"n:{n}", text))
            news = len(pub.sent)
            await p.handle(make_item("slot", "Nvidia unveils another graphics processor lineup"), featured=True)
            slot = len(pub.sent)
            for n, text in enumerate(["Gold chart shows strong support zone", "Miners balance keeps falling this quarter"]):
                item = make_item(f"a:{n}", text)
                item.source, item.rules = f"src{n}", SourceRules(kind="analysis")
                await p.handle(item)
            await p.close()
            return news, slot, len(pub.sent)
        # normal news waits for the slots, 2 breaking at most, the slot always passes, 1 analysis in total
        self.assertEqual(asyncio.run(scenario()), (2, 3, 4))

    def test_quiz_bank(self):
        from bot.quiz import QUIZZES, question as quiz_question
        for question, right, wrong, why in QUIZZES:
            self.assertEqual(len({right, *wrong}), 4)
            self.assertLessEqual(len(why), 200)
        quiz = quiz_question(3)
        entry = next(q for q in QUIZZES if quiz.question.endswith(q[0]))
        self.assertEqual(quiz.options[quiz.correct_index], entry[1])
        self.assertEqual(quiz_question(3), quiz)

    def test_share(self):
        import json
        from bot.publisher import Publisher
        pub = Publisher("t", "-1001")
        pub.public_handle = "financemante"
        calls = []

        async def call(method, data, files=None):
            calls.append((method, data))
            return {"message_id": 7}

        async def scenario():
            pub._call = call
            await pub.send_post("🚨 خبر & عنوان\nنص", None, share=True)
            await pub.send_post("خبر عادي", None)
            await pub.send_post("☀️ <b>ملخص</b>\nنص", b"1", is_html=True, share=True)
            await pub.close()
        import bot.publisher as mod
        old, mod.react = mod.react, no_react
        try:
            asyncio.run(scenario())
        finally:
            mod.react = old
        edits = [d for m, d in calls if m == "editMessageReplyMarkup"]
        self.assertEqual(len(edits), 2)
        url = json.loads(edits[0]["reply_markup"])["inline_keyboard"][0][0]["url"]
        self.assertIn("t.me%2Ffinancemante%2F7", url)
        self.assertIn("%26", url)
        self.assertNotIn("%3Cb%3E", edits[1]["reply_markup"])  # no HTML tags in the shared text


async def no_react(*_):
    pass


class FacebookTests(unittest.TestCase):
    def page(self, **cfg):
        from bot.facebook import FacebookPage
        return FacebookPage("1", "t", cfg, "Asia/Dubai", dry_run=True)

    def test_text_has_no_links_and_has_hashtags(self):
        from bot.facebook import facebook_text
        out = facebook_text("<b>البيتكوين يتجاوز 100 ألف</b>\nتابعونا @financemante https://t.me/x #قديم",
                            "news", is_html=True)
        self.assertNotIn("http", out)
        self.assertNotIn("t.me", out)
        self.assertNotIn("@financemante", out)
        self.assertNotIn("<b>", out)
        self.assertNotIn("#قديم", out)
        tags = out.splitlines()[-1].split()
        self.assertIn("#كوين_بابا", tags)
        self.assertIn("#بيتكوين", tags)
        self.assertLessEqual(len(tags), 5)

    def test_limits(self):
        p = self.page(daily_max=3, min_gap_minutes=45, news_min_importance=7)
        now = 1_000_000.0
        self.assertIsNone(p.reason_to_skip("news", 8, [], now))
        self.assertIn("importance", p.reason_to_skip("news", 6, [], now))
        self.assertIn("min", p.reason_to_skip("news", 9, [now - 600], now))
        self.assertIsNone(p.reason_to_skip("lesson", None, [now - 600], now))  # scheduled: no gap
        self.assertIn("daily max", p.reason_to_skip("lesson", None, [1, 2, 3], now))
        self.assertIn("not enabled", p.reason_to_skip("poll", None, [], now))

    def test_story_follows_photo_post(self):
        import httpx
        from bot.facebook import FacebookPage
        calls = []

        def handler(request):
            path = request.url.path
            calls.append((request.method, path.split("/", 2)[-1], request.content))
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            if path.endswith("/photo_stories"):
                return httpx.Response(200, json={"success": True, "post_id": "story1"})
            return httpx.Response(200, json={"id": "ph%d" % len(calls), "post_id": "1_%d" % len(calls)})

        p = FacebookPage("1", "t", {"stories": True}, "Asia/Dubai")
        p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        p._page_ready = True  # page lookup is tested separately
        asyncio.run(p.maybe_post("خبر مهم عن البيتكوين", b"img", "news", 9))
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual([c[1] for c in posts], ["1/photos", "1/photos", "1/photo_stories"])
        self.assertIn(b"published", posts[1][2])
        self.assertIn(b"photo_id", posts[2][2])

        calls.clear()
        asyncio.run(p.maybe_post("خبر بلا صورة", None, "news", 9))
        self.assertEqual([c[1] for c in calls if c[0] == "POST"], ["1/feed"])  # no image: no story

    def _mock_page(self, user_token):
        import httpx
        from bot.facebook import FacebookPage
        calls = []

        def handler(request):
            path, q = request.url.path, dict(request.url.params)
            calls.append((request.method, path.split("/", 2)[-1], q, request.content))
            if path.endswith("/CoinbabaCrypto"):
                if "access_token" in q.get("fields", "") and not user_token:
                    return httpx.Response(400, json={"error": {"message": "page token"}})
                body = {"id": "555", "name": "COINBABA"}
                if user_token:
                    body["access_token"] = "PAGE_TOKEN"
                return httpx.Response(200, json=body)
            if request.method == "GET":
                return httpx.Response(200, json={"data": []})
            return httpx.Response(200, json={"id": "p1", "post_id": "555_1"})

        p = FacebookPage("", "GIVEN", {"page": "CoinbabaCrypto"}, "Asia/Dubai")
        p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return p, calls

    def test_page_found_from_name_with_page_token(self):
        p, calls = self._mock_page(user_token=False)
        self.assertEqual(asyncio.run(p.maybe_post("خبر مهم", None, "news", 9)), "555_1")
        self.assertEqual(p.page_id, "555")
        self.assertEqual(calls[-1][1], "555/feed")
        self.assertIn(b"GIVEN", calls[-1][3])

    def test_page_token_taken_from_user_token(self):
        p, calls = self._mock_page(user_token=True)
        asyncio.run(p.maybe_post("خبر مهم", None, "news", 9))
        self.assertIn(b"PAGE_TOKEN", calls[-1][3])

    def test_facebook_still_posts_when_telegram_fails(self):
        from bot.publisher import Publisher, PublishError

        class FB:
            posted = []
            async def maybe_post(self, *a):
                self.posted.append(a)

        pub = Publisher("x", "-1", dry_run=False)
        pub.facebook = FB()

        async def broken(*a):
            raise PublishError("sendMessage: Not Found")
        pub._send_telegram_post = broken
        with self.assertRaises(PublishError):
            asyncio.run(pub.send_post("خبر", None, fb_kind="news", importance=9))
        self.assertEqual(len(FB.posted), 1)

    def test_dry_run_counts_posts(self):
        p = self.page(daily_max=1)
        first = asyncio.run(p.maybe_post("خبر مهم عن الذهب", None, "news", 9))
        second = asyncio.run(p.maybe_post("خبر آخر", None, "lesson"))
        self.assertEqual(first, "dry-run")
        self.assertIsNone(second)


class TextTests(unittest.TestCase):
    def test_remove_links_and_mentions(self):
        out = remove_links_and_mentions("JUST IN: Fed cuts rates 🇺🇸\nhttps://t.me/abc\nJoin @WatcherGuru\n👉 t.me/x")
        self.assertNotIn("t.me", out)
        self.assertNotIn("@WatcherGuru", out)
        self.assertIn("Fed cuts rates", out)

    def test_email_not_treated_as_mention(self):
        self.assertIn("a@example.com", remove_links_and_mentions("mail a@example.com"))

    def test_fingerprint_ignores_links_and_case(self):
        self.assertEqual(fingerprint("BTC hits $100K! https://x.com/1"), fingerprint("btc hits $100k @chan"))

    def test_fit_respects_limit(self):
        text = "عنوان\n" + ("جملة طويلة. " * 200)
        self.assertLessEqual(len(fit(text, 1024)), 1024)
        self.assertEqual(fit("قصير", 1024), "قصير")

    def test_html_escape_and_bold(self):
        self.assertEqual(to_telegram_html("A<B\nx & y"), "<b>A&lt;B</b>\nx &amp; y")

    def test_parse_decision_with_extra_text(self):
        d = parse_decision('```json\n{"publish": true, "post": "نص", "category": "gold"}\n```')
        self.assertTrue(d.publish)
        self.assertEqual(d.category, "gold")


class RssTests(unittest.TestCase):
    def test_parse_feed(self):
        items = parse_feed("Demo", SAMPLE_RSS)
        self.assertEqual([i.key for i in items], ["rss:Demo:a0", "rss:Demo:a1"])  # oldest first
        self.assertEqual(items[1].image_url, "https://example.com/img1.png")
        self.assertIn("BTC rose 5%", items[1].text)
        self.assertNotIn("<p>", items[1].text)


SAMPLE_CHANNEL_PAGE = """<div class="tgme_channel_info_header_title"><span dir="auto">Demo &amp; Co</span></div>
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="Demo/10">
<a class="tgme_widget_message_photo_wrap" style="width:100px;background-image:url('https://cdn.example/p.jpg')"></a>
<div class="tgme_widget_message_text js-message_text" dir="auto">JUST IN: <b>Bitcoin</b> ETF sees $1B inflow<br/>More soon</div>
<time datetime="2026-11-24T15:05:00+00:00" class="time">15:05</time></div></div>
<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" data-post="Demo/11">
<a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example/q.jpg')"></a>
<time datetime="2026-11-24T15:06:00+00:00"></time></div></div>"""


class WebChannelTests(unittest.TestCase):
    def test_parse_channel_page(self):
        from bot.web_channel_source import parse_channel_page
        items = parse_channel_page("Demo", SAMPLE_CHANNEL_PAGE)
        self.assertEqual(len(items), 1)  # the photo without caption is skipped
        item = items[0]
        self.assertEqual(item.key, "tg:Demo/10")
        self.assertEqual(item.source, "Demo & Co")
        self.assertEqual(item.image_url, "https://cdn.example/p.jpg")
        self.assertEqual(item.text, "JUST IN: Bitcoin ETF sees $1B inflow\nMore soon")

    def test_channel_username(self):
        from bot.web_channel_source import channel_username
        for ref in ("@WatcherGuru", "WatcherGuru", "https://t.me/WatcherGuru", "t.me/s/WatcherGuru/"):
            self.assertEqual(channel_username(ref), "WatcherGuru")


class PromoTests(unittest.TestCase):
    def test_is_due(self):
        from bot.promo import is_due
        self.assertFalse(is_due(datetime(2026, 11, 24, 19, 59), "20:00", ""))
        self.assertTrue(is_due(datetime(2026, 11, 24, 20, 0), "20:00", ""))
        self.assertTrue(is_due(datetime(2026, 11, 24, 23, 0), "20:00", "2026-11-23"))
        self.assertFalse(is_due(datetime(2026, 11, 24, 23, 0), "20:00", "2026-11-24"))


class LessonTests(unittest.TestCase):
    def test_due_slot(self):
        from bot.lessons import due_slot
        times = ["10:00", "15:00", "21:00"]
        self.assertIsNone(due_slot(datetime(2026, 11, 25, 9, 59), times, set()))
        self.assertEqual(due_slot(datetime(2026, 11, 25, 10, 5), times, set()), 0)
        self.assertIsNone(due_slot(datetime(2026, 11, 25, 10, 5), times, {"2026-11-25:0"}))
        self.assertIsNone(due_slot(datetime(2026, 11, 25, 14, 0), times, set()))  # missed by > 3h
        self.assertEqual(due_slot(datetime(2026, 11, 25, 21, 30), times, {"2026-11-25:0"}), 2)

    def test_topics_rotate_without_repeat_in_a_day(self):
        from datetime import date
        from bot.lessons import slot_topic
        day = date(2026, 11, 25)
        titles = {slot_topic(day, i, 3)[0] for i in range(3)}
        self.assertEqual(len(titles), 3)
        self.assertNotEqual(slot_topic(day, 0, 3), slot_topic(date(2026, 11, 26), 0, 3))

    def test_card_renders(self):
        from bot.card import card_title, render_card
        self.assertEqual(card_title("ما الفرق بين الفوري (Spot) والآجلة (Futures)؟"), "ما الفرق بين الفوري والآجلة؟")
        self.assertTrue(render_card("ما هو التضخم؟").startswith(b"\xff\xd8"))  # a JPEG


class MorningTests(unittest.TestCase):
    def test_day_look(self):
        from bot.morning import day_look
        self.assertEqual(day_look(datetime(2026, 11, 27))["theme"], "friday")    # Friday
        self.assertEqual(day_look(datetime(2026, 11, 28))["theme"], "weekend")   # Saturday
        self.assertEqual(day_look(datetime(2026, 11, 25))["title"], "ملخص الصباح")

    def test_theme_cards_render(self):
        from bot.card import render_card
        for theme in ("friday", "weekend"):
            self.assertTrue(render_card("عنوان", "صباح الخير", "@x", "السبت 28 نوفمبر", theme).startswith(b"\xff\xd8"))


class MirrorTests(unittest.TestCase):
    def test_links_cleaned(self):
        from bot.mirror import clean_html
        out = clean_html('A <a href="https://zoom.us/j/1">https://zoom.us/j/1</a> B '
                         '<a href="https://hashnet.ai/r/x">hashnet.ai/r/x</a> <a href="https://t.me/x">@x</a>', ["zoom.us"])
        self.assertIn("zoom.us/j/1", out)
        self.assertNotIn("hashnet.ai", out)
        self.assertNotIn("@x", out)

    def test_duplicates(self):
        from bot.mirror import is_duplicate
        a = "🛠 طازج من المناجم 🏹 0.38٪ من البيتكوين 💥 6.74٪ حتى الآن في شهر نوفمبر اليوم السادس عشر وقد تجاوزنا"
        b = "طازج من المناجم! 0.38٪ من البيتكوين، 6.74٪ حتى الآن في شهر نوفمبر اليوم السادس عشر 🔥 وقد تجاوزنا الهدف"
        c = "اجتماع اليوم على زوم مع فريق الإدارة لشرح منتج التأجير الجديد وطريقة السحب والإيداع خطوة بخطوة"
        self.assertTrue(is_duplicate(b, [a]))
        self.assertFalse(is_duplicate(c, [a]))


class PollTests(unittest.TestCase):
    def test_parse_poll(self):
        from bot.rewriter import parse_poll
        p = parse_poll('{"question": "كيف تتوقع البيتكوين؟", "options": ["📈 صعود", "📉 هبوط", "↔️ استقرار"], '
                       '"correct_index": null, "explanation": ""}')
        self.assertEqual(len(p.options), 3)
        self.assertIsNone(p.correct_index)
        with self.assertRaises(ValueError):
            parse_poll('{"question": "x", "options": ["only one"]}')

    def test_kinds_rotate_without_repeats(self):
        from bot.community import QUESTIONS
        from bot.polls import START, plan_for_day
        days = [plan_for_day(START + timedelta(days=n)) for n in range(56)]
        self.assertEqual([k for k, _ in days[:4]], ["community", "quiz", "community", "event"])
        self.assertEqual(len(set(days)), 56)
        self.assertEqual(sorted(i for k, i in days if k == "community"), list(range(28)))
        for text, options in QUESTIONS:
            self.assertTrue(len(text) <= 300 and 2 <= len(options) <= 10 and max(map(len, options)) <= 100)

    def test_news_poll_falls_back_to_the_bank(self):
        import bot.heartbeat as hb
        import bot.polls as polls
        from unittest import mock
        from bot.community import QUESTIONS

        class Broken:
            async def write_poll(self, *_):
                raise RuntimeError("Gemini busy")

        class Pipe:
            async def published_headlines(self):
                return ["🚨 خبر"]

        sent = []

        class Pub:
            async def send_poll(self, question, options, correct=None, why=""):
                sent.append((question, correct))

        async def not_there(*_):
            return False
        st = Storage(":memory:")
        s = make_settings(polls={"enabled": True, "times": ["00:00"]})
        with mock.patch.object(hb, "may_publish", lambda: True), \
                mock.patch.object(polls, "due_slot", lambda *_: 0), \
                mock.patch.object(polls, "plan_for_day", lambda _: ("event", 0)), \
                mock.patch.object(polls, "poll_already_in_channel", not_there):
            self.assertTrue(asyncio.run(polls.post_due_poll(s, st, Broken(), Pub(), Pipe())))
        self.assertEqual(sent, [(QUESTIONS[14][0], None)])


class MirrorKindTests(unittest.TestCase):
    def test_photo_and_voice_with_the_same_text_are_both_copied(self):
        from unittest import mock
        import bot.heartbeat as hb
        import bot.mirror as mirror
        text = "كانت هناك محادثة مع المستثمرين وقادة العرب ومع مؤسس المشروع عن الإطلاق القادم في دبي"
        now = datetime.now(timezone.utc)
        P = mirror.MirrorPost
        posts = [P(1, "صورة قديمة", photos=["x"], published_at=now - timedelta(days=5)),
                 P(2, text, photos=["x"], published_at=now), P(3, text, audios=["x"], published_at=now),
                 P(4, "نص فقط", published_at=now), P(5, "فيديو", videos=["x"], published_at=now),
                 P(6, text, photos=["x"], published_at=now)]
        sent = []

        class Pub:
            def __init__(self, *_):
                pass

            async def post(self, p, silent):
                sent.append(p.msg_id)

            async def close(self):
                pass

        async def fake_fetch(*_, **__):
            return posts
        st = Storage(":memory:")
        st.set("mirror:Src:last_id", "0")
        cfg = {"source": "@Src", "target": "-100", "only": ["audio", "photo"], "max_age_hours": 48}
        with mock.patch.object(hb, "may_publish", lambda: True), mock.patch.object(mirror, "fetch_all", fake_fetch), \
                mock.patch.object(mirror, "MirrorPublisher", Pub):
            asyncio.run(mirror.run_mirror(cfg, "t", st, delay=0))
        self.assertEqual(sent, [2, 3])  # not: too old, text only, video only, repeated photo post


class PipelineTests(unittest.TestCase):
    def run_async(self, coro):
        return asyncio.run(coro)

    def build(self, **kw):
        storage = Storage(":memory:")
        publisher = FakePublisher()
        rewriter = FakeRewriter()
        pipeline = Pipeline(make_settings(**kw), storage, rewriter, publisher, no_alert)
        return pipeline, storage, publisher, rewriter

    def test_publish_and_dedup(self):
        async def scenario():
            p, storage, pub, rw = self.build()
            text = "JUST IN: BlackRock buys 1,000 Bitcoin for its ETF https://t.me/source"
            await p.submit(make_item("tg:1:1", text))
            await p.submit(make_item("tg:1:1", text))                 # same message again
            await p.submit(make_item("tg:2:9", text + " @other"))     # same text from another channel
            await p.submit(make_item("tg:3:3", "hi"))                 # too short
            await p.submit(make_item("tg:4:4", "Old news about gold prices rising", hours_old=10))
            self.assertEqual(p.queue.qsize(), 1)
            await p.handle(p.queue.get_nowait())
            await p.close()
            return storage, pub, rw
        storage, pub, rw = self.run_async(scenario())
        self.assertEqual(len(pub.sent), 1)
        text, image = pub.sent[0]
        self.assertNotIn("t.me", text)
        self.assertEqual(image, b"img")
        self.assertEqual(rw.calls, 1)
        self.assertEqual(len(storage.recent_headlines()), 1)

    def test_ad_is_not_published(self):
        async def scenario():
            p, storage, pub, rw = self.build()
            await p.handle(make_item("tg:1:2", "Join our VIP signals group now, 90% accuracy!!!"))
            await p.close()
            return pub
        self.assertEqual(self.run_async(scenario()).sent, [])

    def test_daily_limit(self):
        async def scenario():
            p, storage, pub, rw = self.build(daily_limit=2)
            for n in range(4):
                await p.handle(make_item(f"tg:1:{n}", f"Market update number {n}: Ethereum moves {n}%"))
            await p.close()
            return pub, rw
        pub, rw = self.run_async(scenario())
        self.assertEqual(len(pub.sent), 2)
        self.assertEqual(rw.calls, 2)  # no AI calls wasted after the limit

    def test_source_rules(self):
        from bot.models import SourceRules

        class ScoredRewriter(FakeRewriter):
            async def process(self, text, *a, **k):
                self.calls += 1
                score = 9 if "Fed" in text else 3
                return Decision(publish=True, post="📰 عنوان\nنص الخبر هنا بما يكفي من الطول", importance=score)

        async def scenario():
            storage, pub = Storage(":memory:"), FakePublisher()
            p = Pipeline(make_settings(), storage, ScoredRewriter(), pub, no_alert)
            ct = SourceRules(daily_max=1, min_importance=8)
            for n, text in enumerate(["Minor exchange listing news today", "Fed cuts rates by 50bp today",
                                      "Fed chair speaks again about rates"]):
                item = make_item(f"rss:ct:{n}", text)
                item.source, item.rules = "Cointelegraph", ct
                await p.handle(item)
            gold = make_item("rss:fx:1", "EUR/USD outlook for the week")
            gold.rules = SourceRules(keywords=["gold", "xau"])
            await p.handle(gold)
            await p.close()
            return pub
        pub = self.run_async(scenario())
        self.assertEqual(len(pub.sent), 1)  # minor skipped (importance), 2nd Fed skipped (daily max), no gold keyword

    def test_quiet_hours_and_silent(self):
        class Rw(FakeRewriter):
            async def process(self, text, *a, **k):
                self.calls += 1
                big = "Fed" in text
                return Decision(publish=True, post="📰 عنوان\nنص الخبر هنا بما يكفي من الطول",
                                importance=9 if big else 6, breaking=big)

        async def scenario(quiet):
            pub = FakePublisher()
            s = make_settings(silent_news=True, news_min_importance=6,
                              quiet_hours={"start": "00:00", "end": "07:00"})
            p = Pipeline(s, Storage(":memory:"), Rw(), pub, no_alert)
            p.in_quiet_hours = lambda now=None: quiet
            await p.handle(make_item("a", "Normal market update about stocks today"))
            await p.handle(make_item("b", "Fed emergency rate cut announced now"))
            await p.close()
            return pub
        day = self.run_async(scenario(False))
        self.assertEqual(day.silent, [True, False])       # normal news silent, breaking with sound
        night = self.run_async(scenario(True))
        self.assertEqual(len(night.sent), 1)               # only the breaking news at night

    def test_quiet_window(self):
        async def scenario():
            p = Pipeline(make_settings(quiet_hours={"start": "00:00", "end": "07:00"}), Storage(":memory:"),
                         FakeRewriter(), FakePublisher(), no_alert)
            result = (p.in_quiet_hours(datetime(2026, 11, 25, 3, 0)), p.in_quiet_hours(datetime(2026, 11, 25, 7, 0)))
            await p.close()
            return result
        self.assertEqual(self.run_async(scenario()), (True, False))

    def test_caption_limit_with_image(self):
        class LongRewriter(FakeRewriter):
            async def process(self, *a, **k):
                return Decision(publish=True, post="🚨 عنوان\n" + "كلمة " * 600)
        async def scenario():
            storage = Storage(":memory:")
            pub = FakePublisher()
            p = Pipeline(make_settings(), storage, LongRewriter(), pub, no_alert)
            await p.handle(make_item("tg:1:1", "Long story about the Federal Reserve decision today"))
            await p.close()
            return pub
        text, _ = self.run_async(scenario()).sent[0]
        self.assertLessEqual(len(text), 1024)


if __name__ == "__main__":
    unittest.main()


# ---- trade ideas -------------------------------------------------------------
import unittest as _ut


class TradeIdeaTests(_ut.TestCase):
    def _data(self, **kw):
        base = {"ticker": "TEST", "side": "long", "entry_low": 99, "entry_high": 101, "entry": 100,
                "stop": 95, "tp1": 110, "tp2": 115, "posted_at": 1000, "status": "open",
                "filled": False, "tp1_hit": False}
        base.update(kw)
        return base

    def test_long_hits_tp1_then_breakeven(self):
        from bot.ideas import evaluate
        d = self._data()
        ev = evaluate(d, [(1100, 101, 99), (1200, 111, 104), (1300, 104, 99.5)])
        self.assertEqual(ev, ["tp1", "breakeven"])

    def test_stop_wins_when_same_bar(self):
        from bot.ideas import evaluate
        d = self._data()
        self.assertEqual(evaluate(d, [(1100, 100, 99), (1200, 111, 94)]), ["stopped"])

    def test_short_full_target(self):
        from bot.ideas import evaluate
        d = self._data(side="short", stop=105, tp1=90, tp2=85)
        self.assertEqual(evaluate(d, [(1100, 100.5, 99), (1200, 99, 89), (1300, 95, 84)]), ["tp1", "tp2"])

    def test_cancel_when_entry_not_reached(self):
        from bot.ideas import evaluate
        d = self._data()
        self.assertEqual(evaluate(d, [(1100, 108, 104), (1000 + 3 * 86400, 109, 105)]), ["cancelled"])

    def test_build_idea_uptrend(self):
        from bot.ideas import Candles, build_idea
        closes = [100 + i * 0.5 + (2 if i % 6 < 3 else -2) for i in range(120)]
        c = Candles("T", list(range(120)), closes, [x + 1.5 for x in closes], [x - 1.5 for x in closes],
                    closes, closes[-1], True)
        idea = build_idea(c)
        if idea:  # when produced, it must be coherent
            self.assertEqual(idea.side, "long")
            self.assertLess(idea.stop, idea.entry_low)
            self.assertGreater(idea.tp2, idea.tp1)
            self.assertGreaterEqual(idea.rr, 1.5 - 1e-9)


class InstagramTests(_ut.TestCase):
    def test_video_text_and_flow(self):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock
        from bot import instagram
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
        vid = {"id": "1", "media_type": "VIDEO", "media_product_type": "REELS",
               "permalink": "https://www.instagram.com/reel/ABC123/", "timestamp": now,
               "caption": "كيفاش تبدا فالتداول؟ 📈\nشرح بسيط\n#trading @someone https://x.com"}
        pic = {"id": "2", "media_type": "IMAGE", "permalink": "https://www.instagram.com/p/Z/", "timestamp": now}
        self.assertTrue(instagram.is_video(vid))
        self.assertFalse(instagram.is_video(pic))
        self.assertEqual(instagram.shortcode(vid["permalink"]), "ABC123")
        text = instagram.build_text(vid, {})
        self.assertIn('href="https://www.instagram.com/reel/ABC123/"', text)
        self.assertNotIn("#trading", text)
        self.assertNotIn("@someone", text)

        storage = Storage(Path(tempfile.mkdtemp()) / "t.db")
        settings = SimpleNamespace(instagram={"channel_handle": ""})
        sent = []

        class Pub:
            dry_run = False
            async def send_post(self, text, image, is_html=False):
                sent.append(text)
                return 7

        listing = [[vid, pic], [dict(vid, id="3", permalink="https://www.instagram.com/reel/NEW1/"), vid]]

        async def fake_fetch(client, s, limit=12):
            return listing.pop(0)

        with mock.patch.object(instagram, "fetch_media", fake_fetch):
            n1 = asyncio.run(instagram.share_new_videos(settings, storage, Pub()))
            n2 = asyncio.run(instagram.share_new_videos(settings, storage, Pub()))
        self.assertEqual(n1, 0)          # first run only remembers
        self.assertEqual(n2, 1)          # only the new video
        self.assertIn("NEW1", sent[0])


class NewsTopicTests(_ut.TestCase):
    def test_topics_and_gap(self):
        import tempfile
        from types import SimpleNamespace
        from bot.pipeline import Pipeline, on_topic
        topics = ["gold", "bitcoin", "meta", "الذهب"]
        self.assertTrue(on_topic("Gold rallies", topics))
        self.assertTrue(on_topic("ارتفاع الذهب اليوم", topics))
        self.assertFalse(on_topic("MetaMask update", topics))
        self.assertFalse(on_topic("Solana news", topics))
        self.assertTrue(on_topic("anything", []))
        storage = Storage(Path(tempfile.mkdtemp()) / "t.db")
        p = Pipeline.__new__(Pipeline)
        p.storage, p.settings = storage, SimpleNamespace(news_min_gap_minutes=90)
        self.assertFalse(p.news_too_soon())
        storage.add_post("2026-12-01", "x", "k", "crypto", "h", "t", 1)
        self.assertTrue(p.news_too_soon())
        storage.add_post("2026-12-01", "x", "k2", "lesson", "h", "t", 2)
        p.settings.news_min_gap_minutes = 0
        self.assertFalse(p.news_too_soon())


class FacebookScheduleTests(unittest.TestCase):
    def test_schedule_and_dedup(self):
        import asyncio, tempfile
        from types import SimpleNamespace
        from bot.fb_schedule import schedule_page_posts, post_time
        from bot.storage import Storage

        class FakeFB:
            def __init__(self):
                self.scheduled, self.published = [], []
            async def scheduled_messages(self):
                return ["already there #كوين_بابا"]
            async def schedule(self, message, image, when):
                self.scheduled.append((message, when)); return "s1"
            async def _publish(self, message, image):
                self.published.append(message); return "p1"
            async def _publish_story(self, image):
                return "st"

        settings = SimpleNamespace(timezone="Asia/Dubai", facebook={"max_hashtags": 5})
        posts = [
            {"time": "2027-01-10 18:00", "text": "البيتكوين اليوم https://x.com/a"},
            {"time": "2027-01-10 19:00", "text": "already there #كوين_بابا"},
            {"time": "2027-01-01 08:00", "text": "قديم بزاف"},
            {"time": "2027-01-10 09:05", "text": "دابا"},
        ]
        now = post_time({"time": "2027-01-10 09:00"}, "Asia/Dubai")
        with tempfile.TemporaryDirectory() as d:
            storage = Storage(f"{d}/db.sqlite")
            fb = FakeFB()
            n = asyncio.run(schedule_page_posts(settings, storage, fb, posts=posts, now=now))
            self.assertEqual(n, 2)
            self.assertEqual(len(fb.scheduled), 1)
            self.assertNotIn("http", fb.scheduled[0][0])
            self.assertIn("#بيتكوين", fb.scheduled[0][0])
            self.assertEqual(fb.published, [fb.published[0]])
            self.assertTrue(fb.published[0].startswith("دابا"))
            # second run: nothing is sent twice
            self.assertEqual(asyncio.run(schedule_page_posts(settings, storage, fb, posts=posts, now=now)), 0)
