"""Regression test for the 3-way-language-split rescue trigger in extract_text.

Reproduces a real prod failure: a Georgian page that Azure Read can't actually
read came back split into three *supported* languages (Thai/English/
Indonesian) with high confidence — none of them Georgian — because Azure's
per-line classifier guessed wrong on every line. The old rescue only fired on
empty text or an unsupported dominant locale, so this page sailed through and
got rendered with three wrong voices instead of running the LLM-OCR rescue.

Mocks doc_client.begin_analyze_document and run_llm_ocr (no live Azure calls).
Run:  python qa/test_extract_rescue.py
"""
import os
import sys
import tempfile
from pathlib import Path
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


class _Span:
    def __init__(self, offset, length):
        self.offset = offset
        self.length = length


class _Lang:
    def __init__(self, locale, confidence, spans):
        self.locale = locale
        self.confidence = confidence
        self.spans = [_Span(o, l) for o, l in spans]


class _Line:
    def __init__(self, content):
        self.content = content


class _Page:
    def __init__(self, content):
        self.lines = [_Line(content)]


class _Result:
    def __init__(self, content, languages):
        self.content = content
        self.languages = languages
        self.pages = [_Page(content)]


class _Poller:
    def __init__(self, result):
        self._result = result

    def result(self):
        return self._result


def run():
    failures = []

    def check(name, cond):
        print(f"  {'✓' if cond else '✗'} {name}")
        if not cond:
            failures.append(name)

    fake_path = tempfile.mktemp()
    Path(fake_path).write_bytes(b"\x00")

    # A garbage-but-plausible 3-way split: Azure tags three equal-length runs
    # as th/en/id, none of them Georgian — detect_script_language finds no
    # dominant script (plain Latin-range filler), so it can't override.
    seg_th, seg_en, seg_id = "T" * 10, "E" * 10, "I" * 10
    content = seg_th + seg_en + seg_id
    bad_result = _Result(content, [
        _Lang("th-TH", 0.91, [(0, 10)]),
        _Lang("en-US", 0.85, [(10, 10)]),
        _Lang("id-ID", 0.80, [(20, 10)]),
    ])

    rescued_text = "ნამდვილი ქართული ტექსტი"

    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(bad_result)), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text)])), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result = app.extract_text(fake_path, "image")

    check("3-way split triggers the LLM rescue", result.text.startswith(rescued_text))
    check("rescued result is tagged ka", result.locale2 == "ka")
    check("rescued result marked used_fallback", result.used_fallback is True)

    # Sanity: a genuine 2-language page (ru+fr) must NOT be rescued away —
    # the >=3 trigger must not catch ordinary multilingual pages.
    ru, fr = "Р" * 30, "F" * 10
    good_result = _Result(ru + fr, [
        _Lang("ru-RU", 0.99, [(0, 30)]),
        _Lang("fr-FR", 0.95, [(30, 10)]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(good_result)), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result2 = app.extract_text(fake_path, "image")

    check("2-language page is not rescued", result2.locale2 == "ru" and result2.segments is not None)

    # A genuine 3-language Latin/Cyrillic page (kk+ru+en — Yonchee's actual
    # target market, e.g. a Kazakh document quoting Russian and English) must
    # NOT be rescued either: none of these have a distinct-script signal to
    # mismatch, so the suspect-segment check must leave them alone. Rescuing
    # these anyway would mean paying for an LLM-OCR call on routine traffic.
    kk, ru3, en3 = "Қ" * 20, "Р" * 20, "E" * 20
    trilingual_result = _Result(kk + ru3 + en3, [
        _Lang("kk-KZ", 0.98, [(0, 20)]),
        _Lang("ru-RU", 0.97, [(20, 20)]),
        _Lang("en-US", 0.96, [(40, 20)]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(trilingual_result)), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result3 = app.extract_text(fake_path, "image")

    check("genuine 3-language kk+ru+en page is not rescued",
          result3.segments is not None and len({loc for loc, _ in result3.segments}) == 3)

    # The original motivating bug: a side-by-side Georgian+English contract.
    # Azure tags only the English column and leaves the Georgian column
    # completely untagged (no language span at all, not even a wrong one) —
    # build_language_segments has nothing to split on, so it silently
    # inherits "en" everywhere and reports a clean monolingual English page.
    ka_text = "ა" * 20
    en_text = "E" * 40
    bilingual_result = _Result(ka_text + en_text, [
        _Lang("en-US", 0.98, [(len(ka_text), len(en_text))]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(bilingual_result)), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text), ("en", "the english half")])), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result4 = app.extract_text(fake_path, "image")

    check("untagged Georgian column triggers the LLM rescue",
          result4.used_fallback is True and result4.text.startswith(rescued_text))

    # The real-world worst case (verified on en-ge1.png): Azure drops the
    # Georgian column ENTIRELY — not even garbage, no Georgian unicode in the
    # text at all — and returns clean, confident English. Nothing in the result
    # can reveal it; only the image pixels can. Here the text is pure Latin
    # English (no hidden script to catch) and the only signal is a high
    # unread-ink fraction.
    clean_en = _Result("E" * 60, [_Lang("en-US", 0.98, [(0, 60)])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(clean_en)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.52), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text), ("en", "english half")])), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result5 = app.extract_text(fake_path, "image")

    check("dropped column (high unread ink) triggers the LLM rescue",
          result5.used_fallback is True and result5.text.startswith(rescued_text))

    # And the same clean English page with LOW unread ink (genuinely monolingual)
    # must NOT pay for an LLM call.
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(clean_en)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.02), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result6 = app.extract_text(fake_path, "image")

    check("clean English page with low unread ink is not rescued",
          result6.locale2 == "en" and result6.used_fallback is False)
    check("rescue reason is recorded for the dropped column", result5.rescue_reason == "unread_ink")
    check("no rescue reason on a clean page", result6.rescue_reason is None)

    # The pixel scan is a guess. When it fires on a page Azure read correctly (a
    # photo with a busy background) the model answers with the same page in the
    # same script — nothing new. Azure's verbatim text must stay: a listener who
    # can't see the page should not get the model's retelling instead.
    retold = "Something that reads like the page but is not what is printed on it."
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(clean_en)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.52), \
         patch.object(app, "run_llm_ocr", return_value=(retold, [("en", retold)])), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result7 = app.extract_text(fake_path, "image")

    check("LLM text without a new script is rejected, Azure text stays",
          result7.used_fallback is False and result7.text.startswith("E" * 60))
    check("the rejected rescue is visible in telemetry",
          result7.rescue_reason == "unread_ink_rejected")

    # The page language itself, between Russian and Ukrainian. Azure tags these
    # line by line and can call most of a Ukrainian page Russian. The letters
    # decide: the whole page must come out Ukrainian, in one voice, confident
    # enough to play without the language menu.
    uk_a = "Договір оренди житла укладено у місті Київ. Сторони погодили її умови та строки. "
    uk_b = "Орендар зобов'язується вчасно сплачувати за житло і комунальні послуги щомісяця. "
    uk_c = "Цей договір діє протягом одного року від дня його підписання сторонами. "
    page = uk_a + uk_b + uk_c
    mostly_ru = _Result(page, [
        _Lang("ru-RU", 0.93, [(0, len(uk_a)), (len(uk_a), len(uk_b))]),
        _Lang("uk-UA", 0.95, [(len(uk_a) + len(uk_b), len(uk_c))]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(mostly_ru)), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result8 = app.extract_text(fake_path, "image")

    check("Ukrainian page tagged mostly ru is read in Ukrainian",
          result8.locale2 == "uk" and result8.segments is None)
    check("...and with full coverage, so it plays without the language menu",
          result8.coverage >= 0.99)

    all_ru_tagged = _Result(page, [_Lang("ru-RU", 0.9, [(0, len(page))])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(all_ru_tagged)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result9 = app.extract_text(fake_path, "image")

    check("Ukrainian page tagged entirely ru is read in Ukrainian", result9.locale2 == "uk")

    # A Russian page stays Russian, and a page with real Russian and Ukrainian
    # parts keeps both voices.
    ru_a = "Арендатор обязуется вовремя вносить плату за жильё и коммунальные услуги. Это были его слова. "
    ru_page = _Result(ru_a + ru_a, [_Lang("ru-RU", 0.97, [(0, len(ru_a))]),
                                    _Lang("uk-UA", 0.6, [(len(ru_a), len(ru_a))])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(ru_page)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result10 = app.extract_text(fake_path, "image")

    check("Russian page half-tagged uk is read in Russian, one voice",
          result10.locale2 == "ru" and result10.segments is None)

    both = _Result(page + ru_a + ru_a, [_Lang("uk-UA", 0.95, [(0, len(page))]),
                                        _Lang("ru-RU", 0.95, [(len(page), 2 * len(ru_a))])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(both)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result11 = app.extract_text(fake_path, "image")

    check("genuine uk+ru page keeps two voices",
          result11.segments is not None and [loc for loc, _ in result11.segments] == ["uk", "ru"])

    # Azure half-read a Georgian column as garbage and tagged a small piece of it
    # Thai, on a page that is multilingual anyway (a second language over 15%).
    # The small piece must still be seen: the check runs on Azure's tags as
    # given, before small spans are folded into another voice. (On a page with a
    # single real language a lone small mis-tagged span is deliberately ignored.)
    en_part, fr_part, junk = "E" * 60, "F" * 30, "T" * 8
    garbage = _Result(en_part + fr_part + junk, [
        _Lang("en-US", 0.95, [(0, 60)]),
        _Lang("fr-FR", 0.9, [(60, 30)]),
        _Lang("th-TH", 0.7, [(90, 8)]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(garbage)), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text)])), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result12 = app.extract_text(fake_path, "image")

    check("on a multilingual page a small span with a wrong-script tag triggers the rescue",
          result12.used_fallback is True and result12.rescue_reason == "script_mismatch")

    # The same failure with ONE tag: after Telegram's JPEG compression Azure
    # called the whole Georgian page Thai, 60% coverage and nothing else with a
    # voice. No segments to compare, so the page language itself is checked
    # against the letters: there is no Thai in this text.
    whole = "bodydamb ambafonmmmda zarfombin nbgnbgfon ancamaom " * 3
    one_wrong_tag = _Result(whole, [_Lang("th-TH", 0.97, [(0, int(len(whole) * 0.6))]),
                                    _Lang("jv-ID", 0.5, [(int(len(whole) * 0.6), 20)])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(one_wrong_tag)), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text)])), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result13 = app.extract_text(fake_path, "image")

    check("a page tagged Thai without Thai letters triggers the rescue",
          result13.used_fallback is True and result13.locale2 == "ka"
          and result13.rescue_reason == "page_script_mismatch")

    # ...and when the LLM can't read it either (it ran away to the token cap on
    # dev), the bot must not read Azure's misreading aloud in a Thai voice:
    # no text is the honest result.
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(one_wrong_tag)), \
         patch.object(app, "run_llm_ocr", return_value=("", [])), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result13b = app.extract_text(fake_path, "image")

    check("wrong-alphabet page the LLM can't read gives no text, not garbage",
          result13b.text == "" and result13b.rescue_reason == "page_script_mismatch")

    # A real Thai page is not touched.
    thai = "ภาษาไทยเป็นภาษาราชการของประเทศไทย " * 3
    real_thai = _Result(thai, [_Lang("th-TH", 0.98, [(0, len(thai))])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(real_thai)), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result14 = app.extract_text(fake_path, "image")

    check("a real Thai page stays on Azure Read",
          result14.locale2 == "th" and result14.used_fallback is False)

    # What the Georgian page really looked like in Azure's result: a third of
    # the letters ARE Thai (Azure wrote Thai garbage), the rest Latin garbage,
    # and the tags are confetti - Thai plus small Welsh, Uzbek, Indonesian spans.
    thai_junk = "สงจิจูดทางเด็กตังชงเองของจิล"
    latin_junk = "bodydamb ambafonmmmda zarfombin nbgnbgfon ancamaom obffmeg"
    confetti_text = (thai_junk + " " + latin_junk + " ") * 2
    n = len(confetti_text)
    confetti = _Result(confetti_text, [
        _Lang("th-TH", 0.96, [(0, int(n * 0.58))]),
        _Lang("cy-GB", 0.5, [(int(n * 0.58), int(n * 0.1))]),
        _Lang("uz-UZ", 0.5, [(int(n * 0.68), int(n * 0.1))]),
        _Lang("id-ID", 0.5, [(int(n * 0.78), int(n * 0.1))]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(confetti)), \
         patch.object(app, "run_llm_ocr",
                       return_value=(rescued_text, [("ka", rescued_text)])), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result15 = app.extract_text(fake_path, "image")

    check("Thai garbage with confetti tags triggers the rescue",
          result15.used_fallback is True and result15.rescue_reason == "page_script_mismatch")

    # An honest page that is half Thai and half English must stay on Azure Read:
    # two tags, no confetti. Its Thai part is full of numbers, so Thai letters
    # are a minority of the letters although the Thai span is the longer one.
    thai_part = "ภาษาไทย 2567 12345 67890 ราคา 1,250.00 บาท 0812345678 เลขที่ 44/12 "
    english_part = "Total price including tax and delivery to your address"
    half = _Result(thai_part + english_part, [
        _Lang("th-TH", 0.97, [(0, len(thai_part))]),
        _Lang("en-US", 0.97, [(len(thai_part), len(english_part))]),
    ])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(half)), \
         patch.object(app, "run_llm_ocr", side_effect=AssertionError("should not be called")), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result16 = app.extract_text(fake_path, "image")

    check("an honest Thai+English page stays on Azure Read",
          result16.used_fallback is False and result16.rescue_reason is None
          and result16.text.strip() != "")

    # A Russian page with a Ukrainian address must stay Russian: one or two
    # Ukrainian letters are a street name, not the language of the page. (The
    # first three lines happen to have none of ы/э/ё/ъ.)
    ru_contract = ("Договор на 12 месяцев. Оплата до 5 числа каждого месяца. "
                   "Сумма залога 400 долларов. Адрес: м. Київ, вул. Січових Стрільців, 1")
    ru_with_address = _Result(ru_contract, [_Lang("ru-RU", 0.95, [(0, len(ru_contract))])])
    with patch.object(app.doc_client, "begin_analyze_document",
                       return_value=_Poller(ru_with_address)), \
         patch.object(app, "_unread_ink_fraction", return_value=0.0), \
         patch.object(app, "OCR_FALLBACK", "llm"), \
         patch.object(app, "_azure_openai_configured", return_value=True):
        result17 = app.extract_text(fake_path, "image")

    check("Russian page with a Ukrainian address stays Russian", result17.locale2 == "ru")

    os.remove(fake_path)
    print()
    if failures:
        print(f"FAILED: {len(failures)} — {', '.join(failures)}")
        return 1
    print("All extract_text rescue tests passed.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
