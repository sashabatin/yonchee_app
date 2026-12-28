"""Bench for the "would this page be sent to the LLM engine" decision.

Runs every file in qa/corpus/images through Azure Read ONCE, caches the raw
result under qa/results/read_cache/, and then replays the bot's own decision
(`app._rescue_reason`) offline. So the rescue triggers, and above all the
pixel scan `_unread_ink_fraction`, can be tuned and compared before/after a
change without paying for OCR again.

Why it exists: the pixel scan was calibrated on clean scans only and fired on
7 of 10 real phone photos (carpet, a thumb, table rules counted as "unread
text"), which silently replaced Azure Read with the LLM on most prod requests.
Real photos are the negatives that matter.

Usage:
    python qa/ink_bench.py --label before     # save qa/results/ink-before.json
    python qa/ink_bench.py --label after --compare before
    python qa/ink_bench.py --refresh          # drop the cache, call Azure again
    python qa/ink_bench.py --make-variants    # photo-like copies of the positives

Exit code 1 when a page's decision differs from EXPECT_LLM (see below).
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
REPO_ROOT = QA_DIR.parent
IMAGES_DIR = QA_DIR / "corpus" / "images"
RESULTS_DIR = QA_DIR / "results"
CACHE_DIR = RESULTS_DIR / "read_cache"

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))

# Pages that Azure Read cannot read in full, so the LLM engine must take over.
# Everything else in the corpus is readable by Azure Read and must stay on it.
#   ka1 / am1  - Georgian / Armenian only
#   en-ge1     - English + Georgian columns; Azure silently drops the Georgian one
EXPECT_LLM = {"ka1.png", "am1.png", "en-ge1.png"}

SUFFIXES = {".png", ".jpg", ".jpeg", ".pdf"}

# The corpus has a single page where Azure drops a column (en-ge1), and it is a
# clean scan. --make-variants turns it into what a phone would send: rotated,
# shadowed and compressed, lying askew on a dark textured surface. A file named
# <positive stem>.v-<kind>.jpg inherits the positive's expectation.
VARIANT_SOURCES = ["en-ge1.png"]
VARIANT_MARK = ".v-"


def expects_llm(name):
    if name in EXPECT_LLM:
        return True
    stem = name.split(VARIANT_MARK)[0]
    return VARIANT_MARK in name and any(Path(n).stem == stem for n in EXPECT_LLM)


def make_variants():
    import random
    from PIL import Image, ImageChops
    made = []
    for name in VARIANT_SOURCES:
        src = Image.open(IMAGES_DIR / name).convert("RGB")
        stem = Path(name).stem
        w, h = src.size

        rot = src.rotate(90, expand=True)
        out = IMAGES_DIR / f"{stem}{VARIANT_MARK}rot90.jpg"
        rot.save(out, quality=70)
        made.append(out.name)

        # A shadow falling across the sheet: brightness drops to 55% left to right.
        ramp = Image.linear_gradient("L").rotate(90).resize((w, h))      # white -> black
        shade = ramp.point(lambda p: 140 + p * 115 // 255)               # 55%..100%
        shadow = ImageChops.multiply(src, Image.merge("RGB", (shade, shade, shade)))
        out = IMAGES_DIR / f"{stem}{VARIANT_MARK}shadow.jpg"
        shadow.save(out, quality=60)
        made.append(out.name)
        # The same, shrunk and compressed hard: here Azure stops dropping the
        # column and half-reads it as garbage in several "languages" instead.
        out = IMAGES_DIR / f"{stem}{VARIANT_MARK}shadow-small.jpg"
        shadow.resize((int(w * 0.75), int(h * 0.75))).save(out, quality=45)
        made.append(out.name)

        # The sheet askew on a dark, busy surface (the carpet in the real photos).
        rnd = random.Random(7)
        cw, ch = int(w * 1.5), int(h * 1.35)
        desk = Image.new("RGB", (cw, ch))
        px = desk.load()
        for y in range(ch):
            for x in range(cw):
                weave = 150 if (x // 5 + y // 4) % 2 else 40
                v = max(0, min(255, weave + rnd.randint(-25, 25)))
                px[x, y] = (v, v // 3, v // 3)
        sheet = src.convert("RGBA").rotate(4, expand=True)
        desk.paste(sheet, ((cw - sheet.width) // 2, (ch - sheet.height) // 2), sheet)
        out = IMAGES_DIR / f"{stem}{VARIANT_MARK}desk.jpg"
        desk.save(out, quality=60)
        made.append(out.name)
    print("made:", ", ".join(made))


def _file_type_for(path):
    return "pdf" if path.suffix.lower() == ".pdf" else "image"


def _read_result(app, path, refresh):
    """Azure Read result for `path`, from the cache when present. Returns
    (result, seconds or None when it came from the cache)."""
    from azure.ai.documentintelligence.models import AnalyzeResult, DocumentAnalysisFeature
    cache = CACHE_DIR / (path.name + ".json")
    if cache.exists() and not refresh:
        return AnalyzeResult(json.loads(cache.read_text(encoding="utf-8"))), None
    t0 = time.monotonic()
    with open(path, "rb") as f:
        result = app.doc_client.begin_analyze_document(
            "prebuilt-read", f, features=[DocumentAnalysisFeature.LANGUAGES]).result()
    seconds = time.monotonic() - t0
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(result.as_dict(), ensure_ascii=False), encoding="utf-8")
    return result, seconds


def bench(refresh=False):
    import logging
    import app
    for name in ("azure", "azure.core.pipeline.policies.http_logging_policy"):
        logging.getLogger(name).setLevel(logging.WARNING)

    rows = []
    for path in sorted(p for p in IMAGES_DIR.iterdir() if p.suffix.lower() in SUFFIXES):
        ftype = _file_type_for(path)
        result, read_s = _read_result(app, path, refresh)
        text = app.normalize_ocr_text(
            "".join(line.content + "\n" for page in result.pages for line in page.lines))
        locale2, conf, cov, _script, raw_segments = app._read_languages(result, text)
        t0 = time.monotonic()
        ink = app._unread_ink_fraction(str(path), ftype, result)
        scan_s = time.monotonic() - t0
        reason = app._rescue_reason(str(path), ftype, result, text, locale2, raw_segments,
                                    len(result.pages), llm_available=True)
        segments = app._tidy_segments(raw_segments, locale2) if raw_segments else None
        azure_lang = app.detect_dominant_language(result)[0] if text.strip() else None
        rows.append({
            "file": path.name,
            "lang": locale2,
            "azure_lang": azure_lang,   # before the ru/uk letters and the script check
            "conf": round(conf, 2),
            "coverage": round(cov, 2),
            "chars": len(text),
            "voices": len({loc for loc, _ in segments}) if segments else 1,
            "ink": round(ink, 2),
            "reason": reason,
            "expect_llm": expects_llm(path.name),
            "ok": bool(reason) == expects_llm(path.name),
            "read_s": round(read_s, 1) if read_s is not None else None,
            "scan_ms": round(scan_s * 1000),
        })
    return rows


def print_table(rows, before=None):
    old = {r["file"]: r for r in (before or [])}
    head = f"{'file':34} {'lang':5} {'cov':>5} {'chars':>6} {'vc':>2} {'ink':>5} {'reason':16} {'ok':3}"
    if before:
        head += f"  {'was: ink':>8} {'reason':16}"
    print(head)
    for r in rows:
        line = (f"{r['file'][:34]:34} {str(r['lang']):5} {r['coverage']:>5} {r['chars']:>6} "
                f"{r['voices']:>2} {r['ink']:>5} {str(r['reason']):16} "
                f"{'ok' if r['ok'] else 'BAD':3}")
        if before:
            o = old.get(r["file"])
            line += f"  {o['ink']:>8} {str(o['reason']):16}" if o else "  (new)"
        print(line)
    bad = [r["file"] for r in rows if not r["ok"]]
    to_llm = sum(1 for r in rows if r["reason"])
    expected = sum(1 for r in rows if r["expect_llm"])
    print(f"\n{len(rows)} pages, {to_llm} would go to the LLM engine, "
          f"{expected} expected. Wrong decisions: {len(bad)}"
          + (f" ({', '.join(bad)})" if bad else ""))
    return bad


def main():
    ap = argparse.ArgumentParser(description="Replay the LLM-rescue decision over the corpus.")
    ap.add_argument("--label", help="save the table to qa/results/ink-<label>.json")
    ap.add_argument("--compare", help="show the numbers from ink-<label>.json next to the new ones")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and call Azure Read again")
    ap.add_argument("--make-variants", action="store_true",
                    help="write photo-like variants of the positives into the corpus and exit")
    args = ap.parse_args()
    if args.make_variants:
        make_variants()
        return 0

    rows = bench(refresh=args.refresh)
    before = None
    if args.compare:
        before = json.loads((RESULTS_DIR / f"ink-{args.compare}.json").read_text(encoding="utf-8"))
    bad = print_table(rows, before)
    if args.label:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        out = RESULTS_DIR / f"ink-{args.label}.json"
        out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"saved {out.relative_to(REPO_ROOT)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
