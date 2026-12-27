"""Small text helpers: cleaning, fingerprinting, length limits, HTML formatting."""
from __future__ import annotations

import hashlib
import html
import re

_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+)", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<![\w@])@[A-Za-z][A-Za-z0-9_]{3,}")
_SPACES_RE = re.compile(r"[ \t ]+")
_MANY_NEWLINES_RE = re.compile(r"\n{3,}")


def strip_html(text: str) -> str:
    text = re.sub(r"<\s*br\s*/?>|</p>", "\n", text or "", flags=re.IGNORECASE)
    text = html.unescape(_TAG_RE.sub("", text))
    return tidy(text)


def tidy(text: str) -> str:
    lines = [_SPACES_RE.sub(" ", line).strip() for line in (text or "").splitlines()]
    return _MANY_NEWLINES_RE.sub("\n\n", "\n".join(lines)).strip()


def remove_links_and_mentions(text: str) -> str:
    """Removes any URL, t.me link and @username so the post never points to another channel."""
    text = _URL_RE.sub("", text or "")
    text = _MENTION_RE.sub("", text)
    # Lines that became empty labels like "👉" or "Follow:" are dropped.
    cleaned = []
    for line in text.splitlines():
        if line.strip() and not re.search(r"\w", line):
            continue
        cleaned.append(line)
    return tidy("\n".join(cleaned))


def fingerprint(text: str) -> str:
    """Same news copied word-for-word by several channels gets the same fingerprint."""
    text = remove_links_and_mentions(text).lower()
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    text = " ".join(text.split())
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def fit(text: str, limit: int) -> str:
    """Cuts text to `limit` characters at a clean boundary (line, sentence or word)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    for sep in ("\n", ". ", "۔ ", "، ", " "):
        pos = cut.rfind(sep)
        if pos > limit * 0.6:
            cut = cut[:pos]
            break
    return cut.rstrip(" ,،.") + "…"


def to_telegram_html(text: str) -> str:
    """Escapes the text for Telegram HTML mode and makes the first line (the headline) bold."""
    lines = text.strip().split("\n", 1)
    headline = html.escape(lines[0])
    rest = html.escape(lines[1]) if len(lines) > 1 else ""
    return f"<b>{headline}</b>" + (f"\n{rest}" if rest else "")


_STOP = {"من", "في", "على", "إلى", "الى", "عن", "مع", "بعد", "قبل", "بين", "خلال", "وسط", "بدعم", "نحو", "قرب",
         "تحليل", "عاجل", "أن", "ان", "قد", "رغم", "بسبب", "دولار", "ألف", "مليون", "مليار", "مستوى", "مستويات",
         "عملة", "العملة", "المستقرة", "التابعة", "التابع", "شركة", "أسهم", "سعر", "أسعار", "الأمريكي", "الأمريكية"}


def headline_words(headline: str) -> set:
    """Content words of a headline, without emojis, common words and the Arabic article."""
    out = set()
    for w in re.findall(r"[\w,.%]+", headline.lower()):
        w = w.strip(".,").replace(",", "")
        if re.fullmatch(r"\d+000", w):
            w = w[:-3]  # 50,000 = 50 ألف
        if w in _STOP:
            continue
        w = re.sub(r"^(?:وال|بال|لل|ال)(?=\w{3})", "", w)
        if w and (len(w) > 1 or w.isdigit()):
            out.add(w)
    return out


_UP = re.compile(r"ارتفاع|يرتفع|ترتفع|ارتفع|صعود|يصعد|تصعد|صعد|يستعيد|تستعيد|استعاد|قفز|يقفز|تقفز|انتعاش|تعافي|يتعافى|اختراق|مكاسب")
_DOWN = re.compile(r"انخفاض|ينخفض|تنخفض|انخفض|هبوط|يهبط|تهبط|هبط|تراجع|يتراجع|خسائر|انهيار|كسر|نزوح")


def _lead(headline: str) -> str:
    """The move itself, without its cause ("Bitcoin nears 50,000" | "helped by ...")."""
    return re.split(r"\s(?:بدعم|وسط|بسبب|مع|مدعوماً|بعد|رغم|بالتزامن|في)\s", headline)[0]


def _direction(headline: str) -> int:
    """+1 up, -1 down, 0 unclear: the first direction word of the headline decides."""
    headline = _lead(headline)
    up, down = _UP.search(headline), _DOWN.search(headline)
    if up and (not down or up.start() < down.start()):
        return 1
    return -1 if down else 0


def same_story(a: str, b: str) -> bool:
    """Two headlines that tell the same story in nearly the same words. A new number or the opposite
    direction (fell below 45,000 / reclaimed 45,000) is a new story."""
    if _direction(a) * _direction(b) < 0:
        return False
    x, y = headline_words(a), headline_words(b)
    nx, ny = {w for w in x if w[0].isdigit()}, {w for w in y if w[0].isdigit()}
    if (nx and ny and not nx & ny) or min(len(x), len(y)) < 3:
        return False
    if nx & ny:  # same level: compare the moves only, whatever the cause given
        p, q = headline_words(_lead(a)), headline_words(_lead(b))
        if len(p & q) >= 3 and len(p & q) / min(len(p), len(q)) >= 0.6:
            return True
    common = len(x & y)
    return common >= 3 and common / min(len(x), len(y)) >= 0.6
