"""Unit checks for the LLM-OCR parsing/segment helpers (pure, no Azure calls).

The live Azure OpenAI path (run_llm_ocr) needs a provisioned gpt-4o-mini
deployment and is validated separately via run_ocr.py once configured. Here we
only exercise the deterministic parsing/segment-building logic.

Run:  python qa/test_llm_ocr.py
"""
import os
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

from app import _parse_llm_segments, _segments_from_raw, _img_mime  # noqa: E402


def run():
    failures = []

    def check(name, cond):
        print(f"  {'✓' if cond else '✗'} {name}")
        if not cond:
            failures.append(name)

    # _parse_llm_segments: clean JSON
    clean = '{"segments":[{"lang":"ka","text":"გამარჯობა"},{"lang":"en","text":"Hello"}]}'
    p = _parse_llm_segments(clean)
    check("parses clean json", p == [("ka", "გამარჯობა"), ("en", "Hello")])

    # tolerant of code fences + surrounding prose
    fenced = "Here you go:\n```json\n" + clean + "\n```\nDone."
    check("parses fenced json", _parse_llm_segments(fenced) == p)

    # garbage / empty -> []
    check("garbage -> []", _parse_llm_segments("not json at all") == [])
    check("empty -> []", _parse_llm_segments("") == [])

    # drops empty/whitespace text and missing lang
    messy = '{"segments":[{"lang":"ka","text":"  "},{"lang":"","text":"x"},{"lang":"hy","text":"Բարև"}]}'
    check("drops empty/no-lang spans", _parse_llm_segments(messy) == [("hy", "Բարև")])

    # _segments_from_raw: single known language -> (lang, None)
    dom, segs = _segments_from_raw([("ka", "გამარჯობა მსოფლიო")], "ka")
    check("single lang -> no segments", dom == "ka" and segs is None)

    # two known languages -> dominant by text length + segments preserved
    ka_long = "გაცილებით უფრო გრძელი ქართული ტექსტი აქ"
    dom, segs = _segments_from_raw(
        [("en", "A short English paragraph."), ("ka", ka_long)], "ka")
    check("two langs -> dominant ka", dom == "ka")
    check("two langs -> segments built", segs is not None and len(segs) == 2)

    # a stray word in another language of the same alphabet is not worth a second voice
    en_long = "The employee shall perform all assigned tasks diligently and in good faith."
    dom, segs = _segments_from_raw([("de", "Hallo"), ("en", en_long)], "en")
    check("stray same-alphabet word -> single voice", dom == "en" and segs is None)

    # ...but a short span in an alphabet the page's voice can't read keeps its own
    # voice: a little Georgian inside English, a Latin name inside Georgian
    dom, segs = _segments_from_raw([("en", en_long), ("ka", "ხელშეკრ")], "en")
    check("short Georgian span in an English page keeps the Georgian voice",
          dom == "en" and segs is not None and [loc for loc, _ in segs] == ["en", "ka"])
    dom, segs = _segments_from_raw([("en", "OK"), ("ka", ka_long)], "ka")
    check("short Latin span in a Georgian page keeps the English voice",
          dom == "ka" and segs is not None and len(segs) == 2)

    # the model tags Cyrillic by guess: a Ukrainian part it called "ru" is read
    # in Ukrainian, because the letters say so
    uk_part = "Київ — це місто, де їжа і життя завжди цікаві."
    dom, segs = _segments_from_raw([("ka", ka_long), ("ru", uk_part)], "ka")
    check("uk text tagged ru -> uk voice",
          segs is not None and [loc for loc, _ in segs] == ["ka", "uk"])

    # ...and a whole Ukrainian page it called "ru" gets the Ukrainian voice
    dom, segs = _segments_from_raw([("ru", uk_part)], "en")
    check("uk page tagged ru -> dominant uk", dom == "uk" and segs is None)

    # a page the model split into ru and uk line by line stays one voice when
    # the letters all point one way
    dom, segs = _segments_from_raw(
        [("uk", uk_part), ("ru", "Зміст розділу: їжа, місто, життя."), ("uk", uk_part)], "uk")
    check("uk page split ru/uk by guess -> single uk voice", dom == "uk" and segs is None)

    # voiceless locale dropped; if only that remains -> fallback + None
    dom, segs = _segments_from_raw([("xx", "unknown script")], "ka")
    check("voiceless folds to fallback", dom == "ka" and segs is None)

    # _img_mime sniffing
    check("jpeg magic", _img_mime(b"\xff\xd8\xff\xe0\x00\x10JFIF") == "image/jpeg")
    check("png magic", _img_mime(b"\x89PNG\r\n\x1a\n....") == "image/png")
    check("webp magic", _img_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp")

    print()
    if failures:
        print(f"FAILED: {len(failures)} — {', '.join(failures)}")
        return 1
    print("All LLM-OCR helper tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
