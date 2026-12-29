"""Unit checks for the LLM OCR fallback (no network, no paid calls).

Covers the parsing and segment-building helpers, the image the vision model is
sent, and run_llm_ocr against a stand-in for the Claude client. How well the
real model reads is measured by bench_engines.py, not here.

Run:  python qa/test_llm_ocr.py
"""
import io
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import app  # noqa: E402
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
    check("tiff is not a type the model takes", _img_mime(b"II*\x00\x08\x00\x00\x00") is None)

    # _image_for_llm: what the vision model is sent
    from PIL import Image

    def encoded(fmt, size=(400, 300), img=None, **save):
        img = img or Image.effect_noise(size, 20).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, fmt, **save)
        return buf.getvalue()

    def opened(data):
        return Image.open(io.BytesIO(data))

    png = encoded("PNG")
    check("a small png goes as it is", app._image_for_llm(png) == (png, "image/png"))
    data, mime = app._image_for_llm(encoded("BMP"))
    check("a bmp is re-encoded as jpeg", mime == "image/jpeg" and data[:3] == b"\xff\xd8\xff")
    big = encoded("PNG", (1600, 1200))
    with patch.object(app, "LLM_IMAGE_MAX_BYTES", 300_000):
        data, mime = app._image_for_llm(big)
    check("an oversized image is shrunk under the limit",
          len(big) > 300_000 and mime == "image/jpeg" and len(data) <= 300_000)
    data, mime = app._image_for_llm(encoded("PNG", img=Image.new("RGB", (200, 9000), "white")))
    check("an image too long for the API is shrunk",
          mime == "image/jpeg" and max(opened(data).size) <= 3000)
    exif = Image.Exif()
    exif[0x0112] = 6                      # "turn me a quarter clockwise to see me upright"
    sideways = encoded("JPEG", (400, 300), exif=exif)
    data, mime = app._image_for_llm(sideways)
    check("a photo that only its EXIF tag turns upright is sent upright",
          data != sideways and opened(data).size == (300, 400))
    clear = Image.new("RGBA", (60, 40), (0, 0, 0, 0))
    clear.putpixel((5, 5), (0, 0, 0, 255))
    flat = app._flatten_image(clear)
    check("transparency becomes white paper, the ink stays black",
          flat.getpixel((30, 20)) == (255, 255, 255) and flat.getpixel((5, 5)) == (0, 0, 0))
    grey = app._flatten_image(Image.new("I;16", (20, 20), 128 * 256))
    check("a 16-bit grey is scaled down, not clipped to white", grey.getpixel((3, 3)) == (128, 128, 128))

    # run_llm_ocr against a stand-in for the Claude client (no network)
    answer = '{"segments":[{"lang":"ka","text":"გამარჯობა"},{"lang":"en","text":"Hello"}]}'

    def message(*texts, stop_reason="end_turn"):
        return SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking="")] +
                    [SimpleNamespace(type="text", text=t) for t in texts if t],
            stop_reason=stop_reason, model="claude-sonnet-5-6",
            usage=SimpleNamespace(input_tokens=900, output_tokens=40))

    class Stream:
        def __init__(self, result):
            self.result = result

        def __enter__(self):
            if isinstance(self.result, Exception):
                raise self.result
            return self

        def __exit__(self, *exc):
            return False

        def get_final_message(self):
            return self.result

    def client_with(beta_results, plain_result=None):
        """A client whose calls with the refusal fallback answer `beta_results`
        in turn, and whose plain calls answer `plain_result`."""
        calls, queue = [], list(beta_results)

        def beta_stream(**kw):
            calls.append(("beta", kw))
            return Stream(queue.pop(0))

        def plain_stream(**kw):
            calls.append(("plain", kw))
            return Stream(plain_result)

        client = SimpleNamespace(
            beta=SimpleNamespace(messages=SimpleNamespace(stream=beta_stream)),
            messages=SimpleNamespace(stream=plain_stream))
        return client, calls

    import anthropic
    import httpx

    def ocr(client, path, pages=None):
        with patch.object(app, "ANTHROPIC_API_KEY", "test-key"), \
             patch.object(anthropic, "Anthropic", return_value=client):
            if pages is None:
                return app.run_llm_ocr(path, "image", None)
            with patch.object(app, "_llm_pages", return_value=pages):
                return app.run_llm_ocr(path, "pdf", None)

    def images_in(call):
        return sum(1 for b in call[1]["messages"][0]["content"] if b["type"] == "image")

    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, "page.png")
        with open(page, "wb") as f:
            f.write(png)

        client, calls = client_with([message(answer)])
        text, segs = ocr(client, page)
        kw = calls[0][1] if calls else {}
        blocks = (kw.get("messages") or [{}])[0].get("content") or []
        check("claude answer -> text and segments",
              text == "გამარჯობა\n\nHello" and segs == [("ka", "გამარჯობა"), ("en", "Hello")])
        check("one request, with the refusal fallback on",
              [c[0] for c in calls] == ["beta"] and kw.get("fallbacks") == "default"
              and kw.get("betas") == [app.LLM_OCR_FALLBACK_BETA])
        config = kw.get("output_config") or {}
        check("sonnet 5.6, least thinking, capped answer, answer held to the JSON schema",
              kw.get("model") == "claude-sonnet-5-6" and config.get("effort") == "low"
              and (config.get("format") or {}).get("type") == "json_schema"
              and kw.get("max_tokens") == 3000 + app.LLM_OCR_THINKING_ROOM)
        check("the page image comes before the prompt",
              [b.get("type") for b in blocks] == ["image", "text"]
              and blocks[0]["source"]["media_type"] == "image/png"
              and blocks[1]["text"] == app.LLM_OCR_PROMPT)

        client, calls = client_with([message(stop_reason="refusal")])
        check("a refusal gives no text", ocr(client, page) == ("", []))

        client, calls = client_with([message(answer[:30], stop_reason="max_tokens")])
        check("an answer cut at the cap gives no text", ocr(client, page) == ("", []))

        client, calls = client_with([message(answer, stop_reason="max_tokens")])
        check("...even when the cut answer happens to parse", ocr(client, page) == ("", []))

        client, calls = client_with([message('{"segments":[{"lang":"ka","text":"გამ', answer)])
        check("after a refusal fallback the last answer is the one used",
              ocr(client, page)[0] == "გამარჯობა\n\nHello")

        client, calls = client_with([message(stop_reason="schema_enforcement_failed"),
                                     message(answer)])
        check("an answer that missed the schema is asked for once more",
              ocr(client, page)[0] == "გამარჯობა\n\nHello" and len(calls) == 2)
        client, calls = client_with([message(stop_reason="schema_enforcement_failed")] * 2)
        check("...and only once", ocr(client, page) == ("", []) and len(calls) == 2)

        rejected = anthropic.BadRequestError(
            "unknown beta", body=None,
            response=httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com")))
        client, calls = client_with([rejected], message(answer))
        text, segs = ocr(client, page)
        check("a rejected beta is retried once without it",
              [c[0] for c in calls] == ["beta", "plain"] and text == "გამარჯობა\n\nHello"
              and "fallbacks" not in calls[1][1])

        client, calls = client_with([RuntimeError("network down")])
        check("a failed call gives ('', None)", ocr(client, page) == ("", None))

        with patch.object(app, "ANTHROPIC_API_KEY", ""), \
             patch.object(anthropic, "Anthropic", side_effect=AssertionError("no client")):
            check("no key -> no call", app.run_llm_ocr(page, "image", None) == ("", None))

        # a long document goes a few pages at a call
        second = '{"segments":[{"lang":"ka","text":"მეორე"}]}'
        client, calls = client_with([message(answer), message(second)])
        text, segs = ocr(client, page, pages=[png] * 7)
        check("7 pages -> two calls of 5 and 2, texts joined in order",
              [images_in(c) for c in calls] == [5, 2] and text == "გამარჯობა\n\nHello\n\nმეორე"
              and [c[1]["max_tokens"] for c in calls]
              == [5 * 3000 + app.LLM_OCR_THINKING_ROOM, 2 * 3000 + app.LLM_OCR_THINKING_ROOM])
        client, calls = client_with([message(answer), message(stop_reason="refusal")])
        check("a document with one unreadable part gives no text, not half of it",
              ocr(client, page, pages=[png] * 7) == ("", []))

        # a TIFF with several pages is read page by page
        tiff = os.path.join(tmp, "scan.tiff")
        frames = [Image.new("RGB", (120, 80), c) for c in ("white", "grey", "black")]
        frames[0].save(tiff, save_all=True, append_images=frames[1:])
        pages = app._llm_pages(tiff, "image")
        check("a 3-page tiff -> 3 page images",
              len(pages) == 3 and all(app._img_mime(p) == "image/png" for p in pages)
              and opened(pages[2]).getpixel((5, 5)) == (0, 0, 0))
        check("a png is one page, untouched", app._llm_pages(page, "image") == [png])

    print()
    if failures:
        print(f"FAILED: {len(failures)} — {', '.join(failures)}")
        return 1
    print("All LLM-OCR helper tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
