"""Draws the e-ink frame's weather picture: 1200 x 1600, white background, today large and tomorrow below.

The layout is the user's own design (2026-12-25); change it only when they ask. The panel shows six pure
inks and dithers everything else into speckles, so only pure colours are used and no edge is smoothed.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from io import BytesIO
from math import cos, isfinite, radians, sin
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BLUE, WHITE, YELLOW, INK = "#0000FF", "#FFFFFF", "#FFFF00", "#000000"
WEATHER = ("sunny", "partly_cloudy", "cloudy", "overcast", "rain", "showers", "thunderstorm", "snow", "fog")
WIDTH, HEIGHT = 1200, 1600
S = 3                # drawn this many times larger, for finer positions


@lru_cache(maxsize=16)
def font(size, name="Jost_400Regular.ttf"):
    """Jost, or Week.otf: the seven characters 一二三四五六日 of Noto Sans CJK TC."""
    return ImageFont.truetype(str(Path(__file__).with_name(name)), size * S)


def texts(day: dict) -> tuple[str, str, str]:
    """One day's {low, high, rain, weather} as shown; ValueError for anything that must not reach the screen."""
    low, high, rain = day["low"], day["high"], day["rain"]
    if any(type(n) not in (float, int) or not isfinite(n) for n in (low, high, rain)):
        raise ValueError("low, high and rain must be finite numbers")
    if not -100 <= low <= high <= 100 or not 0 <= rain <= 100:
        raise ValueError("temperature or chance of rain out of range")
    if day["weather"] not in WEATHER:
        raise ValueError(f"weather must be one of {WEATHER}")
    return f"{round(low)}°–{round(high)}°", f"{round(rain)}%", day["weather"]


class Poster:
    def __init__(self):
        # A palette image takes a third of the memory of an RGB one at this size (17 MB against 52).
        self.im = Image.new("P", (WIDTH * S, HEIGHT * S), WHITE)
        self.d = ImageDraw.Draw(self.im)
        self.d.fontmode = "1"

    def rect(self, x, y, w, h, c, r=0):
        self.d.rounded_rectangle((x * S, y * S, (x + w) * S, (y + h) * S), r * S, c)

    def dot(self, x, y, r, c):
        self.d.ellipse(((x - r) * S, (y - r) * S, (x + r) * S, (y + r) * S), c)

    def poly(self, points, c):
        self.d.polygon([(x * S, y * S) for x, y in points], c)

    def label(self, x, y, value, size, width, align=0.0):
        """Aligned by the actual ink; align 0 left, .5 centre, 1 right. Shrinks to fit `width`."""
        while True:
            f = font(size)
            left, top, right, bottom = f.getbbox(value)
            if right - left <= width * S:
                break
            size = max(1, int(size * width * S / (right - left)))
        self.d.text((x * S - left - align * (right - left), y * S - (top + bottom) / 2), value, INK, font=f)

    def today(self, x, y, day, size):
        """12/30 (三). The slash reaches below the numerals, so the weekday is centred on the numerals' ink."""
        def middle(value):
            _, top, _, bottom = font(size).getbbox(value)
            return (top + bottom) / 2

        text = day.strftime("%m/%d")
        self.label(x, y, text, size, 350)
        y += (middle(text.replace("/", "")) - middle(text)) / S
        x += font(size).getlength(text) / S + 24
        self.label(x, y, "(", int(size * .83), 40)
        self.label(x + size * .98, y, ")", int(size * .83), 40)
        name, f = "一二三四五六日"[day.weekday()], font(62, "Week.otf")
        _, first, _, last = f.getmask(name, "1").getbbox()      # getbbox of the font is not the ink for 一
        self.d.text(((x + size * .6) * S, y * S - f.getbbox(name)[1] - (first + last) / 2), name, INK, font=f, anchor="ma")

    def rain(self, right, y, chance, size):
        w = min(font(size).getlength(chance) / S, size * 2.5)
        x, r = right - w - size * .52, size * .215
        self.dot(x, y + r * .55, r, INK)
        self.poly([(x, y - r * 1.75), (x - r * .87, y + r * .06), (x + r * .87, y + r * .06)], INK)
        self.label(right, y, chance, size, size * 2.5, 1)

    def icon(self, kind, x, y, k, small=False):
        """Local coordinates scaled by k, so the same symbol serves the main picture and the footer."""
        def circle(a, b, r, c):
            self.dot(x + a * k, y + b * k, r * k, c)

        def box(a, b, w, h, c, r=0):
            self.rect(x + a * k, y + b * k, w * k, h * k, c, r * k)

        def shape(points, c):
            self.poly([(x + a * k, y + b * k) for a, b in points], c)

        def turned(a, b, points, degrees, scale=1.0):
            u = radians(degrees)
            return [(a + scale * (v * cos(u) - w * sin(u)), b + scale * (v * sin(u) + w * cos(u))) for v, w in points]

        def sun(a, b, r):
            if small:
                for i in range(12):
                    shape(turned(a, b, [(1.15, -.075), (1.48, -.075), (1.48, .075), (1.15, .075)], i * 30, r), YELLOW)
            circle(a, b, r, YELLOW)

        def puff(a, b, s, c):
            for dx, dy, r in [(-201, -91, 91), (-78, -151, 124), (66, -181, 162), (205, -87, 87)]:
                circle(a + s * dx, b + s * dy, s * r, c)
            box(a - 201 * s, b - 95 * s, 406 * s, 95 * s, c)

        if kind == "sunny":
            sun(0, 0, 207 if small else 268)
            return
        wet = kind in ("rain", "showers", "thunderstorm", "snow", "fog")
        base = 48 if wet else 185
        if kind in ("partly_cloudy", "showers"):
            sun(110, base - 294, 144 if small or wet else 192)
            puff(-55, base + 22, .94, BLUE)
            if not small and not wet:
                for a, b, w in [(-324, 260, 335), (-160, 307, 386), (268, 307, 75)]:
                    box(a, b, w, 16, BLUE, 8)
        else:
            if kind == "overcast":
                puff(59, base - 105, .89, BLUE)
                puff(-35, base + 3, 1.05, WHITE)
            puff(-35 if kind == "overcast" else 0, base, 1, BLUE)
        if kind in ("rain", "showers"):
            for i, a in enumerate(range(-180, 221, 100)):
                b, h = base + 67, 104 if i % 2 == 0 else 165
                shape([(a, b), (a + 36, b), (a + 36 - h * .42, b + h), (a - h * .42, b + h)], BLUE)
        elif kind == "thunderstorm":
            shape([(-22, base + 31), (90, base + 31), (16, base + 131), (94, base + 131),
                   (-93, base + 316), (-32, base + 177), (-113, base + 177)], YELLOW)
        elif kind == "snow":
            for b in (116, 218):
                for a in (-166, 0, 166):
                    for i in range(3):
                        shape(turned(a, b, [(-44, -10), (44, -10), (44, 10), (-44, 10)], i * 60), BLUE)
        elif kind == "fog":
            for i in range(3):
                box(-251 + 75 * (i % 2), 106 + i * 65, 448, 28, BLUE, 14)


def draw(day: date, today: dict, tomorrow: dict) -> Image.Image:
    temp, rain, kind = texts(today)
    next_temp, next_rain, next_kind = texts(tomorrow)
    p = Poster()
    p.today(80, 122, day, 92)
    p.rain(1120, 122, rain, 92)
    y, scale = {"showers": (631, .94), "thunderstorm": (535, 1), "partly_cloudy": (593, .97)}.get(kind, (574, 1))
    p.icon(kind, 600, y, scale)
    p.label(600, 1080, temp, 310, 1070, .5)
    p.rect(80, 1280, 1040, 6, INK)
    p.label(80, 1440, (day + timedelta(days=1)).strftime("%m/%d"), 72, 205)
    p.icon(next_kind, 425, 1440, .307, small=True)
    p.label(728, 1440, next_temp, 100, 344, .5)
    p.rain(1120, 1440, next_rain, 62)
    return p.im.resize((WIDTH, HEIGHT), Image.Resampling.NEAREST).convert("RGB")


def jpeg(day: date, today: dict, tomorrow: dict) -> bytes:
    """What the frame takes: a baseline JPEG of exactly this size (about 180 KB; 1.3 MB was too much for it)."""
    out = BytesIO()
    draw(day, today, tomorrow).save(out, "JPEG", quality=95, subsampling=0, progressive=False)
    return out.getvalue()
