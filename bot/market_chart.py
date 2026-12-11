"""The second image of the morning post: Bitcoin, gold and the S&P 500 over the last 7 days.
Latin text only (no Arabic drawn on images), real prices from Yahoo Finance."""
from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

import httpx
from PIL import Image, ImageDraw, ImageFont

from .ideas import fetch_candles

FONT = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "NotoSans-Bold.ttf"
W, H = 1280, 720
NAVY, PANEL, GRID = (10, 20, 40), (18, 32, 60), (40, 56, 88)
WHITE, MUTED, GOLD = (240, 244, 250), (150, 165, 190), (212, 175, 55)
UP, DOWN = (38, 194, 129), (235, 77, 75)

MARKETS: List[Tuple[str, str, int]] = [  # (label, Yahoo symbol, decimals)
    ("BITCOIN", "BTC-USD", 0),
    ("GOLD", "GC=F", 1),
    ("S&P 500", "^GSPC", 0),
]


def _font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(FONT), size)
    except OSError:
        return ImageFont.load_default()


def render(series: List[Tuple[str, List[float], int]], day: datetime) -> bytes:
    img = Image.new("RGB", (W, H), NAVY)
    d = ImageDraw.Draw(img)
    d.text((48, 40), "MARKETS", font=_font(44), fill=WHITE)
    d.text((48 + d.textlength("MARKETS ", font=_font(44)), 52), "LAST 7 DAYS", font=_font(28), fill=GOLD)
    d.text((W - 48, 52), day.strftime("%d %b %Y").upper(), font=_font(28), fill=MUTED, anchor="ra")

    gap, top, bottom = 24, 130, H - 70
    pw = (W - 2 * 48 - 2 * gap) // 3
    for i, (label, closes, dec) in enumerate(series):
        x0 = 48 + i * (pw + gap)
        d.rounded_rectangle((x0, top, x0 + pw, bottom), radius=22, fill=PANEL)
        last, first = closes[-1], closes[0]
        pct = (last - first) / first * 100 if first else 0.0
        color = UP if pct >= 0 else DOWN
        d.text((x0 + 28, top + 26), label, font=_font(30), fill=MUTED)
        d.text((x0 + 28, top + 70), f"{last:,.{dec}f}", font=_font(46), fill=WHITE)
        d.text((x0 + 28, top + 130), f"{'+' if pct >= 0 else ''}{pct:.2f}%", font=_font(32), fill=color)
        # line chart
        cx0, cx1, cy0, cy1 = x0 + 24, x0 + pw - 24, top + 200, bottom - 30
        for k in range(4):
            y = cy0 + (cy1 - cy0) * k / 3
            d.line([(cx0, y), (cx1, y)], fill=GRID, width=1)
        lo, hi = min(closes), max(closes)
        span = (hi - lo) or 1.0
        pts = [(cx0 + (cx1 - cx0) * j / (len(closes) - 1), cy1 - (c - lo) / span * (cy1 - cy0))
               for j, c in enumerate(closes)]
        d.polygon(pts + [(cx1, cy1), (cx0, cy1)], fill=tuple(int(a * 0.25 + b * 0.75) for a, b in zip(color, PANEL)))
        d.line(pts, fill=color, width=4, joint="curve")
        d.ellipse((pts[-1][0] - 7, pts[-1][1] - 7, pts[-1][0] + 7, pts[-1][1] + 7), fill=color)
    d.text((48, H - 48), "@financemante", font=_font(26), fill=GOLD)
    d.text((W - 48, H - 48), "Source: Yahoo Finance", font=_font(22), fill=MUTED, anchor="ra")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


async def market_chart(day: datetime) -> Optional[bytes]:
    """None when the prices can't be read (the morning post then goes with the photo only)."""
    series = []
    async with httpx.AsyncClient(timeout=30) as client:
        for label, symbol, dec in MARKETS:
            c = await fetch_candles(client, symbol, rng="7d", interval="1h")
            if len(c.closes) < 10:
                return None
            series.append((label, c.closes, dec))
    return render(series, day)
