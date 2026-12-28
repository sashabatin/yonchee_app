"""Tests for the pixel scan that looks for text Azure Read left without a word
box (`app._page_text_cells`).

The scan once counted every dark pixel as unread text, so real phone photos — a
page on a carpet, held by a thumb, with table rules and shadows — were sent to
the LLM engine although Azure had read them in full. These tests draw such
pages with Pillow, hand the scan the word boxes Azure would return, and check
both directions: a busy photo of a fully read page scores near zero, and a page
with a column nobody read scores high, upright or rotated.

No network, no corpus files. Run:  python qa/test_ink_scan.py
"""
import os
import random
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from PIL import Image, ImageChops, ImageDraw, ImageFont  # noqa: E402

import app  # noqa: E402

WORDS = ("agreement employee shall perform assigned tasks diligently in good faith and "
         "at the appropriate professional level comply with instructions").split()


class _Word:
    def __init__(self, box):
        x0, y0, x1, y1 = box
        self.polygon = [x0, y0, x1, y0, x1, y1, x0, y1]


class _Page:
    def __init__(self, size, words):
        self.width, self.height = size
        self.words = words


def _font():
    try:
        return ImageFont.load_default(size=18)
    except TypeError:          # Pillow without the scalable default font
        return ImageFont.load_default()


def _draw_column(draw, box, rnd):
    """Fill box with lines of words; return the word boxes."""
    x0, y0, x1, y1 = box
    font = _font()
    boxes = []
    y = y0
    while y + 22 < y1:
        x = x0
        while True:
            word = rnd.choice(WORDS)
            left, top, right, bottom = draw.textbbox((x, y), word, font=font)
            if right > x1:
                break
            draw.text((x, y), word, fill=25, font=font)
            boxes.append((left, top, right, bottom))
            x = right + 9
        y += 27
    return boxes


def _sheet(two_columns, rnd):
    """A white sheet with one or two columns of text. Returns (image, boxes of
    the left/only column, boxes of the right column)."""
    w, h = 760, 980
    img = Image.new("L", (w, h), 245)
    draw = ImageDraw.Draw(img)
    if two_columns:
        left = _draw_column(draw, (40, 50, 360, 930), rnd)
        right = _draw_column(draw, (400, 50, 720, 930), rnd)
        return img, left, right
    return img, _draw_column(draw, (40, 50, 720, 930), rnd), []


def _on_carpet(sheet, boxes, rnd):
    """Lay the sheet on a dark woven surface, add table rules, a thumb and a
    shadow across the paper. Returns (image, shifted boxes)."""
    sw, sh = sheet.size
    w, h = sw + 420, sh + 160
    photo = Image.new("L", (w, h))
    px = photo.load()
    for y in range(h):
        for x in range(w):
            weave = 205 if (x // 5 + y // 4) % 2 else 45      # bright stitches, dark gaps
            px[x, y] = max(0, min(255, weave + rnd.randint(-20, 20)))
    ox, oy = 380, 80
    draw = ImageDraw.Draw(sheet)
    for y in range(40, sh - 20, 108):                          # table rules
        draw.line((30, y, sw - 30, y), fill=40, width=2)
    draw.line((30, 40, 30, sh - 40), fill=40, width=2)
    draw.line((sw - 30, 40, sw - 30, sh - 40), fill=40, width=2)
    photo.paste(sheet, (ox, oy))
    ImageDraw.Draw(photo).ellipse((ox - 90, oy + sh - 260, ox + 60, oy + sh - 120), fill=150)  # thumb
    ramp = Image.linear_gradient("L").rotate(90).resize((w, h))
    photo = ImageChops.multiply(photo, ramp.point(lambda p: 175 + p * 80 // 255))               # shadow
    return photo, [(a + ox, b + oy, c + ox, d + oy) for a, b, c, d in boxes]


def _rotate90(img, boxes):
    """Rotate counter-clockwise like a phone held sideways, boxes included."""
    w, _ = img.size
    out = img.transpose(Image.ROTATE_90)
    return out, [(b, w - c, d, w - a) for a, b, c, d in boxes]


def _score(img, boxes):
    unread, read = app._page_text_cells(img, _Page(img.size, [_Word(b) for b in boxes]))
    fraction = unread / (unread + read) if unread >= app.INK_UNREAD_MIN_CELLS else 0.0
    return fraction, unread, read


def run():
    failures = []
    limit = app.UNREAD_INK_MIN_FRACTION

    def check(name, fraction, unread, read, want_rescue):
        ok = (fraction >= limit) == want_rescue
        print(f"  {'✓' if ok else '✗'} {name}: {fraction:.2f} (unread {unread}, read {read} cells)")
        if not ok:
            failures.append(name)

    rnd = random.Random(11)

    sheet, boxes, _ = _sheet(False, rnd)
    check("clean page, everything read -> stays on Azure", *_score(sheet, boxes), want_rescue=False)

    sheet, boxes, _ = _sheet(False, rnd)
    photo, pboxes = _on_carpet(sheet, boxes, rnd)
    check("page on a carpet with table rules, a thumb and a shadow -> stays on Azure",
          *_score(photo, pboxes), want_rescue=False)
    check("the same photo held sideways -> stays on Azure",
          *_score(*_rotate90(photo, pboxes)), want_rescue=False)

    sheet, left, _ = _sheet(True, rnd)
    check("two columns, the right one never read -> rescue", *_score(sheet, left), want_rescue=True)

    sheet, left, _ = _sheet(True, rnd)
    photo, pleft = _on_carpet(sheet, left, rnd)
    check("the same on a carpet -> rescue", *_score(photo, pleft), want_rescue=True)
    check("the same on a carpet, held sideways -> rescue",
          *_score(*_rotate90(photo, pleft)), want_rescue=True)

    sheet, left, right = _sheet(True, rnd)
    check("two columns, both read -> stays on Azure", *_score(sheet, left + right), want_rescue=False)

    print()
    if failures:
        print(f"FAILED: {len(failures)} — {', '.join(failures)}")
        return 1
    print("All ink scan tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
