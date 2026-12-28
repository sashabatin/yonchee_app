"""Unit checks for app.build_language_segments and the multi-voice SSML path.

Pure-function tests (no Azure calls): we fake an Azure AnalyzeResult with a
`content` string and per-language `spans`, the same shape the Read model returns.
Importing app.py validates env and builds clients, so inject a dummy Telegram
token first (Azure keys come from .env). Run:  python qa/test_segment.py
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

from app import build_language_segments, synthesize_to_file, VOICE_MAP  # noqa: E402


class _Span:
    def __init__(self, offset, length):
        self.offset = offset
        self.length = length


class _Lang:
    def __init__(self, locale, spans):
        self.locale = locale
        self.spans = [_Span(o, l) for o, l in spans]


class _Result:
    def __init__(self, content, languages):
        self.content = content
        self.languages = languages


def _ru_fr():
    ru = "Анна Павловна улыбнулась и обещала заняться Пьером. "  # 51 chars
    fr = "Eh bien, mon prince, Gênes n'est plus qu'une apanage."   # 53 chars
    content = ru + fr
    result = _Result(content, [
        _Lang("ru", [(0, len(ru))]),
        _Lang("fr", [(len(ru), len(fr))]),
    ])
    return content, ru, fr, result


def run():
    import app as _app
    failures = []

    def check(name, cond):
        mark = "✓" if cond else "✗"
        print(f"  {mark} {name}")
        if not cond:
            failures.append(name)

    # 1. Monolingual page -> None (single-voice path unchanged).
    text = "The library opened a new reading room this spring."
    mono = _Result(text, [_Lang("en", [(0, len(text))])])
    check("monolingual returns None", build_language_segments(mono, "en") is None)

    # 2. Russian + French -> two ordered segments, no text lost.
    content, ru, fr, result = _ru_fr()
    segs = build_language_segments(result, "ru")
    check("ru+fr returns segments", segs is not None and len(segs) == 2)
    if segs:
        check("ru+fr order and locales", [s[0] for s in segs] == ["ru", "fr"])
        check("ru+fr preserves all text", "".join(s[1] for s in segs) == content)

    # 3. Tiny secondary language (< MULTI_LANG_MIN_SHARE) -> folded, None.
    base = "Это полностью русский текст про городскую библиотеку и читателей. " * 2
    tiny = base + "OK"
    res3 = _Result(tiny, [_Lang("ru", [(0, len(base))]), _Lang("en", [(len(base), 2)])])
    check("tiny secondary stays monolingual", build_language_segments(res3, "ru") is None)

    # 4. Unknown locale (no voice) folded into dominant -> None.
    res4 = _Result(content, [_Lang("ru", [(0, len(ru))]), _Lang("xx", [(len(ru), len(fr))])])
    check("unknown locale folds to None", build_language_segments(res4, "ru") is None)

    # 6. Russian vs Ukrainian: the two share most of the alphabet, so a tag on a
    #    Cyrillic line is a guess. A second voice needs letters that prove it.
    uk = "Договір оренди житла укладено у місті Київ. Сторони погодили її умови. "
    uk_as_ru = "Орендар зобов'язується вчасно сплачувати за житло і комунальні послуги. "
    page = uk + uk_as_ru
    res6 = _Result(page, [_Lang("uk", [(0, len(uk))]), _Lang("ru", [(len(uk), len(uk_as_ru))])])
    check("uk line mis-tagged ru stays one voice", build_language_segments(res6, "uk") is None)

    no_telling_letters = "Договор на 12 месяцев, оплата до 5 числа, залог 400 долларов. "
    page = uk + no_telling_letters
    res7 = _Result(page, [_Lang("uk", [(0, len(uk))]),
                          _Lang("ru", [(len(uk), len(no_telling_letters))])])
    check("ru tag without telling letters stays with the page's voice",
          build_language_segments(res7, "uk") is None)

    real_ru = "Арендатор обязуется вовремя вносить плату за жильё и коммунальные услуги. Это были его слова. "
    page = uk + real_ru
    res8 = _Result(page, [_Lang("uk", [(0, len(uk))]), _Lang("ru", [(len(uk), len(real_ru))])])
    segs8 = build_language_segments(res8, "uk")
    check("genuine uk+ru page keeps two voices",
          segs8 is not None and [loc for loc, _ in segs8] == ["uk", "ru"])
    check("uk+ru preserves all text", segs8 is not None and "".join(t for _, t in segs8) == page)

    # 6b. Kazakh and Belarusian use both "і" and "ы": their letters must not be
    #     read as proof of Ukrainian or Russian.
    check("Kazakh text gives no ru/uk evidence",
          _app._cyrillic_evidence("Қазақстан Республикасының азаматтары білім алуға құқылы.") is None)
    check("Ukrainian text is recognized by its letters",
          _app._cyrillic_evidence("Громадяни мають право на освіту, її гарантує держава.") == "uk")
    check("Russian text is recognized by its letters",
          _app._cyrillic_evidence(
              "Граждане имеют право на образование, это было гарантировано, мы проверили.") == "ru")
    # One or two telling letters are a name, not a language: a Russian line with
    # a Ukrainian street name gives no evidence either way.
    check("a Ukrainian name in a Russian line is not evidence",
          _app._cyrillic_evidence("Адрес: м. Київ, вул. Хрещатик, 1. Договор на 12 месяцев.") is None)

    # 7. Once a page is multilingual, a third language with a few characters is
    #    still read by the main voice instead of getting its own speaker.
    content, ru, fr, _ = _ru_fr()
    page = content + " Ciao!"
    res9 = _Result(page, [_Lang("ru", [(0, len(ru))]), _Lang("fr", [(len(ru), len(fr))]),
                          _Lang("it", [(len(content) + 1, 5)])])
    segs9 = build_language_segments(res9, "ru")
    check("stray third language gets no voice of its own",
          segs9 is not None and {loc for loc, _ in segs9} == {"ru", "fr"})
    check("stray third language text is kept", segs9 is not None and "".join(t for _, t in segs9) == page)

    # 5. Per-span voice blocks use the right (distinct) voice per language.
    blk_ru = _app._voice_ssml_block(ru, "ru")
    blk_fr = _app._voice_ssml_block(fr, "fr")
    check("ru voice block uses ru voice", VOICE_MAP["ru"]["voice"] in blk_ru)
    check("fr voice block uses fr voice", VOICE_MAP["fr"]["voice"] in blk_fr)
    check("ru/fr voices differ", VOICE_MAP["ru"]["voice"] != VOICE_MAP["fr"]["voice"])

    print()
    if failures:
        print(f"FAILED: {len(failures)} — {', '.join(failures)}")
        return 1
    print("All segment tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
