"""Measure OCR engines side by side on the same pages.

Engines: Azure Read (the bot's main reader), Claude vision models (Sonnet 5.6 is
the bot's fallback reader) and gpt-4.1-mini on Azure OpenAI (the fallback before it). Every LLM gets the bot's own
prompt (app.LLM_OCR_PROMPT) and the same image bytes, and every answer goes
through the bot's normalize_ocr_text, so the numbers describe what a user
would hear.

    python qa/bench_engines.py prepare                  # build the page set
    python qa/bench_engines.py run --engines read       # one engine, all pages
    python qa/bench_engines.py run --engines haiku --only ka1,ukr2
    python qa/bench_engines.py run --engines gpt --only ka1.tg --reps 3
    python qa/bench_engines.py status                   # calls done, money spent

These are paid calls. Claude spend is added up from each response's `usage`
in qa/results/m1/ledger.json, and a run stops before CLAUDE_CAP_USD. Answers
are cached under qa/results/m1/raw/, so a second run of the same page is free.
Scores are computed by bench_score.py.

The Azure OpenAI engines are reached with the `az login` token (no key on
disk); set AZURE_OPENAI_ENDPOINT for them. Claude needs ANTHROPIC_API_KEY in .env.
"""
import argparse
import base64
import json
import os
import sys
import time
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
REPO_ROOT = QA_DIR.parent
CORPUS = QA_DIR / "corpus"
M1_DIR = CORPUS / "m1"
DOCS = M1_DIR / "docs.json"
OUT_DIR = QA_DIR / "results" / "m1"
RAW_DIR = OUT_DIR / "raw"
LEDGER = OUT_DIR / "ledger.json"

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(QA_DIR))

# The whole measurement may spend this much on the Claude API, no more.
CLAUDE_CAP_USD = 2.40

# USD per million tokens (input, output). Claude: list prices of 2026-12. The
# Azure OpenAI prices are in AZURE_GPT below.
PRICES = {"haiku": (0.10, 0.50), "haiku_think": (0.10, 0.50), "haiku_high": (0.10, 0.50),
          "sonnet": (2.00, 10.00), "opus": (4.00, 20.00)}
READ_USD_PER_PAGE = 0.0015

# Reading a page aloud needs no reasoning, so every model runs with as little
# thinking as it allows: Haiku with thinking off, Sonnet and Opus (which cannot
# turn it off) at low effort. `room` is the extra output budget for that thinking
# on top of the bot's own cap per page.
CLAUDE = {
    "haiku": {"model": "claude-haiku-5-5", "thinking": {"type": "disabled"},
              "effort": None, "room": 0},
    # Does letting the cheap model think buy the accuracy of the dear one?
    "haiku_think": {"model": "claude-haiku-5-5", "thinking": {"type": "adaptive"},
                    "effort": "medium", "room": 3000},
    "haiku_high": {"model": "claude-haiku-5-5", "thinking": {"type": "adaptive"},
                   "effort": "high", "room": 6000},
    "sonnet": {"model": "claude-sonnet-5-6", "thinking": {"type": "adaptive"},
               "effort": "low", "room": 3000},
    "opus": {"model": "claude-opus-5-6", "thinking": {"type": "adaptive"},
             "effort": "low", "room": 3000},
}

# Azure OpenAI engines. "gpt" (gpt-4.1-mini) was the bot's fallback until
# 2026-12-29 and is the baseline. The others are deployments made for a
# comparison; their names are whatever `--deployment-name` they were given.
# The bot's Azure OpenAI resource was deleted on 2026-12-30: these engines now
# need a resource and deployments of your own.
# price: USD per million tokens (input, output), Azure retail price list for
#   swedencentral on 2026-12-29: regional for "gpt", EU data zone for the rest.
# effort: reasoning_effort for the GPT-5 family (the least each model accepts,
#   and "low" as a second try); None = a model without reasoning.
# wait: seconds between calls. The "gpt" deployment had 20 000 tokens a minute
#   and one page is counted as about 4 500 (image + the answer cap), so one
#   call every 20 s stays under the limit.
GPT_ENDPOINT = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
GPT_API_VERSION = "2025-04-01-preview"
AZURE_GPT = {
    "gpt": {"deployment": os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1-mini"),
            "effort": None, "price": (0.484, 1.936), "wait": 20},
    "gpt41": {"deployment": "bench-gpt-4.1", "effort": None, "price": (2.20, 8.80), "wait": 12},
    "gpt5mini": {"deployment": "bench-gpt-5-mini", "effort": "minimal",
                 "price": (0.275, 2.20), "wait": 12},
    "gpt5mini_low": {"deployment": "bench-gpt-5-mini", "effort": "low",
                     "price": (0.275, 2.20), "wait": 12},
    "luna": {"deployment": "bench-gpt-5.6-luna", "effort": "none",
             "price": (0.22, 1.32), "wait": 12},
    "luna_low": {"deployment": "bench-gpt-5.6-luna", "effort": "low",
                 "price": (0.22, 1.32), "wait": 12},
    "terra": {"deployment": "bench-gpt-5.6-terra", "effort": "none",
              "price": (2.20, 13.20), "wait": 12},
    "terra_low": {"deployment": "bench-gpt-5.6-terra", "effort": "low",
                  "price": (2.20, 13.20), "wait": 12},
}
PRICES.update({key: cfg["price"] for key, cfg in AZURE_GPT.items()})

# "bot" is the bot's own fallback reader, run_llm_ocr, exactly as it runs in
# production (model, request shape, image preparation). The spending cap does not
# count it: run it on a handful of pages.
ENGINES = ["read"] + list(AZURE_GPT) + list(CLAUDE) + ["bot"]

# Pages Azure Read cannot read in full (Georgian, Armenian): the fallback's job.
FALLBACK_REAL = {"ka1", "am1", "en-ge1"}
# Pages to re-encode the way a messenger does before the bot gets them.
TG_SOURCES = ["ka1", "am1", "en-ge1", "mix1", "mix2", "ukr2", "rus"]

M1_TEXTS = {
    "ka": ["ქალაქის ბიბლიოთეკამ ამ გაზაფხულზე ახალი სამკითხველო დარბაზი გახსნა.",
           "სტუმრებს შეუძლიათ ოცზე მეტ ენაზე წიგნების თხოვება და უფასო საღამოს ლექციებზე დასწრება.",
           "თანამშრომლების თქმით, ახალგაზრდა მკითხველთა რაოდენობა გასული წლის განმავლობაში სტაბილურად იზრდებოდა."],
    "hy": ["Քաղաքային գրադարանն այս գարնանը նոր ընթերցասրահ է բացել։",
           "Այցելուները կարող են գրքեր վերցնել ավելի քան քսան լեզուներով և մասնակցել անվճար երեկոյան դասախոսությունների։",
           "Աշխատակիցների խոսքով՝ երիտասարդ ընթերցողների թիվը անցած տարվա ընթացքում կայուն աճել է։"],
}
M1_MIXED = [("ka", "en"), ("ka", "ru"), ("hy", "en"), ("uk", "ka")]
# From the generated corpus (exact reference text): the languages the bot's users
# read, in the degraded and harsh renders, plus the number-heavy and mixed pages.
GEN_PICK = ([f"gen-{lang}-degraded-{i}" for lang in ("uk", "ru", "en") for i in (1, 2, 3)]
            + [f"gen-{lang}-harsh-{i}" for lang in ("uk", "ru", "en") for i in (1, 2)]
            + [f"gen-num-{lang}-{kind}" for lang in ("en", "ru", "uk") for kind in ("clean", "degraded")]
            + ["gen-mixed-en-ru"])


# --- page set -----------------------------------------------------------------

def prepare():
    import random
    from PIL import Image
    import generate_corpus as gc

    img_dir, exp_dir = M1_DIR / "images", M1_DIR / "expected"
    img_dir.mkdir(parents=True, exist_ok=True)
    exp_dir.mkdir(parents=True, exist_ok=True)
    docs = []

    cases = json.loads((QA_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]
    by_id = {c["id"]: c for c in cases}
    for c in cases:
        cid = c["id"]
        docs.append({
            "id": cid, "file": c["file"], "set": "real",
            "kind": "photo" if cid.startswith("photo-") else "page",
            "role": "fallback" if cid in FALLBACK_REAL else "primary",
            "expected": c.get("expected_text_file"), "lang": c.get("expected_lang"),
        })

    # What a messenger sends on: fitted into 1280 px, re-encoded as JPEG.
    for cid in TG_SOURCES:
        src = Image.open(CORPUS / by_id[cid]["file"]).convert("RGB")
        src.thumbnail((1280, 1280))
        src.save(img_dir / f"{cid}.tg.jpg", "JPEG", quality=80)
        docs.append({
            "id": f"{cid}.tg", "file": f"m1/images/{cid}.tg.jpg", "set": "tg", "kind": "page",
            "role": "fallback" if cid in FALLBACK_REAL else "primary",
            "expected": None, "ref_of": cid, "lang": by_id[cid].get("expected_lang"),
        })

    rnd = random.Random(2026)
    texts = dict(gc.TEXTS, **M1_TEXTS)
    fonts_for = {"ka": [f"{gc.FONTS}/sylfaen.ttf", f"{gc.FONTS}/segoeui.ttf"],
                 "hy": [f"{gc.FONTS}/sylfaen.ttf", f"{gc.FONTS}/segoeui.ttf"]}
    cache = {}

    def font(lang, size, i=0):
        paths = fonts_for.get(lang) or gc.font_paths(lang)
        key = (paths[i % len(paths)], size)
        if key not in cache:
            cache[key] = gc.ImageFont.truetype(*key)
        return cache[key]

    def add(cid, img, text, lang, notes):
        img.save(img_dir / f"{cid}.png")
        (exp_dir / f"{cid}.txt").write_text(text, encoding="utf-8")
        docs.append({"id": cid, "file": f"m1/images/{cid}.png", "set": "synth", "kind": "synth",
                     "role": "fallback", "expected": f"m1/expected/{cid}.txt", "lang": lang,
                     "notes": notes})

    def stack(a, b, size):
        top = gc.render(" ".join(texts[a]), font(a, size), a)
        bottom = gc.render(" ".join(texts[b]), font(b, size), b)
        img = Image.new("RGB", (max(top.width, bottom.width), top.height + bottom.height),
                        (255, 255, 255))
        img.paste(top, (0, 0))
        img.paste(bottom, (0, top.height))
        return img

    def columns(a, b, size):
        left = gc.render(" ".join(texts[a]), font(a, size), a, width=640)
        right = gc.render(" ".join(texts[b]), font(b, size), b, width=640)
        img = Image.new("RGB", (left.width + right.width, max(left.height, right.height)),
                        (255, 255, 255))
        img.paste(left, (0, 0))
        img.paste(right, (left.width, 0))
        return img

    for lang in ("ka", "hy"):
        full = " ".join(texts[lang])
        add(f"m1-{lang}-clean", gc.render(full, font(lang, 36), lang), full, lang, "clean")
        for i in (1, 2):
            img, tags = gc.degrade(gc.render(full, font(lang, 36, i), lang), rnd, "mild")
            add(f"m1-{lang}-degraded-{i}", img, full, lang, "degraded: " + "+".join(tags))
        img, tags = gc.degrade(gc.render(full, font(lang, 40), lang), rnd, "harsh")
        add(f"m1-{lang}-harsh-1", img, full, lang, "harsh: " + "+".join(tags))
    for a, b in M1_MIXED:
        text = " ".join(texts[a]) + " " + " ".join(texts[b])
        add(f"m1-mixed-{a}-{b}-clean", stack(a, b, 34), text, None, f"{a} block over {b} block")
        img, tags = gc.degrade(stack(a, b, 34), rnd, "mild")
        add(f"m1-mixed-{a}-{b}-degraded", img, text, None,
            f"{a} over {b}, degraded: " + "+".join(tags))
    text = " ".join(texts["en"]) + " " + " ".join(texts["ka"])
    add("m1-cols-en-ka-clean", columns("en", "ka", 30), text, None, "two columns: en left, ka right")
    img, tags = gc.degrade(columns("en", "ka", 30), rnd, "mild")
    add("m1-cols-en-ka-degraded", img, text, None, "two columns, degraded: " + "+".join(tags))
    num = gc.NUMBER_TEXTS["ka"]
    add("m1-num-ka-clean", gc.render(num, font("ka", 34), "ka"), num, "ka", "numbers")
    img, tags = gc.degrade(gc.render(num, font("ka", 36), "ka"), rnd, "mild")
    add("m1-num-ka-degraded", img, num, "ka", "numbers, degraded: " + "+".join(tags))

    gen = {c["id"]: c for c in
           json.loads((QA_DIR / "cases.gen.json").read_text(encoding="utf-8"))["cases"]}
    for cid in GEN_PICK:
        c = gen[cid]
        docs.append({"id": cid, "file": c["file"], "set": "synth", "kind": "synth",
                     "role": "primary", "expected": c["expected_text_file"],
                     "lang": c.get("expected_lang"), "notes": c.get("notes")})

    DOCS.write_text(json.dumps(docs, ensure_ascii=False, indent=1), encoding="utf-8")
    by_set = {}
    for d in docs:
        by_set[d["set"]] = by_set.get(d["set"], 0) + 1
    print(f"{len(docs)} pages -> {DOCS.relative_to(REPO_ROOT)}: {by_set}")


def load_docs():
    if not DOCS.exists():
        sys.exit("No page set yet: run `python qa/bench_engines.py prepare` first.")
    return json.loads(DOCS.read_text(encoding="utf-8"))


# --- engines ------------------------------------------------------------------

def _images_for(app, path):
    if path.suffix.lower() == ".pdf":
        return [app._image_for_llm(png)
                for png in app._pdf_to_png_bytes(str(path), app.LLM_OCR_MAX_PDF_PAGES)]
    return [app._image_for_llm(path.read_bytes())]


def _answer(app, raw, finish, usable_finish):
    """The same handling as the bot's run_llm_ocr: text is whatever segments parse."""
    segs = app._parse_llm_segments(raw)
    text = app.normalize_ocr_text("\n\n".join(t for _, t in segs))
    return {"text": text, "segments": segs, "finish": finish,
            "usable": bool(segs) and finish == usable_finish, "raw_chars": len(raw)}


def run_read(app, path):
    import ink_bench
    result, seconds = ink_bench._read_result(app, path, refresh=False)
    pages = len(result.pages or []) or 1
    return {"text": app.normalize_ocr_text(result.content or ""), "segments": None,
            "finish": "ok", "usable": True, "seconds": seconds, "pages": pages,
            "cost_usd": READ_USD_PER_PAGE * pages}


_clients = {}


def run_gpt(app, path, key):
    from openai import AzureOpenAI
    cfg = AZURE_GPT[key]
    if "gpt" not in _clients:
        if not GPT_ENDPOINT:
            sys.exit("Set AZURE_OPENAI_ENDPOINT to run an Azure OpenAI engine.")
        from azure.identity import AzureCliCredential, get_bearer_token_provider
        token = get_bearer_token_provider(AzureCliCredential(),
                                          "https://cognitiveservices.azure.com/.default")
        _clients["gpt"] = AzureOpenAI(azure_endpoint=GPT_ENDPOINT,
                                      azure_ad_token_provider=token,
                                      api_version=GPT_API_VERSION,
                                      timeout=180, max_retries=1)
    images = _images_for(app, path)
    content = [{"type": "text", "text": app.LLM_OCR_PROMPT}]
    for img, mime in images:
        b64 = base64.b64encode(img).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    cap = min(16000, app.LLM_OCR_MAX_TOKENS_PER_PAGE * len(images))
    request = dict(model=cfg["deployment"], messages=[{"role": "user", "content": content}],
                   response_format={"type": "json_object"})
    if cfg["effort"] is None:
        request.update(temperature=0, max_tokens=cap)
    else:
        # The GPT-5 family takes no temperature; reasoning counts toward the cap.
        room = 0 if cfg["effort"] in ("none", "minimal") else 3000
        request.update(reasoning_effort=cfg["effort"], max_completion_tokens=cap + room)
    t0 = time.monotonic()
    resp = _clients["gpt"].chat.completions.create(**request)
    seconds = time.monotonic() - t0
    choice = resp.choices[0]
    out = _answer(app, choice.message.content or "", choice.finish_reason, "stop")
    tin, tout = resp.usage.prompt_tokens, resp.usage.completion_tokens
    details = getattr(resp.usage, "completion_tokens_details", None)
    pin, pout = cfg["price"]
    out.update(seconds=seconds, pages=len(images), tokens_in=tin, tokens_out=tout,
               tokens_reasoning=getattr(details, "reasoning_tokens", None),
               cost_usd=(tin * pin + tout * pout) / 1e6, model=resp.model)
    return out


def _ledger():
    if LEDGER.exists():
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    return {"claude_usd": 0.0, "calls": 0, "by_engine": {}}


def run_claude(app, path, key):
    import anthropic
    cfg = CLAUDE[key]
    if "claude" not in _clients:
        _clients["claude"] = anthropic.Anthropic(timeout=240, max_retries=2)
    images = _images_for(app, path)
    content = [{"type": "image", "source": {"type": "base64", "media_type": mime,
                                            "data": base64.b64encode(img).decode("ascii")}}
               for img, mime in images]
    content.append({"type": "text", "text": app.LLM_OCR_PROMPT})
    cap = app.LLM_OCR_MAX_TOKENS_PER_PAGE * len(images) + cfg["room"]
    pin, pout = PRICES[key]

    ledger = _ledger()
    worst = (4000 * len(images) * pin + cap * pout) / 1e6
    if ledger["claude_usd"] + worst > CLAUDE_CAP_USD:
        raise RuntimeError(f"Claude cap: spent ${ledger['claude_usd']:.3f}, this call could add "
                           f"${worst:.3f}, cap ${CLAUDE_CAP_USD:.2f}")

    kwargs = dict(model=cfg["model"], max_tokens=cap, thinking=cfg["thinking"],
                  messages=[{"role": "user", "content": content}])
    if cfg["effort"]:
        kwargs["output_config"] = {"effort": cfg["effort"]}
    t0 = time.monotonic()
    resp = _clients["claude"].messages.create(**kwargs)
    seconds = time.monotonic() - t0
    raw = "".join(b.text for b in resp.content if b.type == "text")
    out = _answer(app, raw, resp.stop_reason, "end_turn")
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    cost = (tin * pin + tout * pout) / 1e6
    out.update(seconds=seconds, pages=len(images), tokens_in=tin, tokens_out=tout,
               cost_usd=cost, model=resp.model)

    ledger["claude_usd"] = round(ledger["claude_usd"] + cost, 6)
    ledger["calls"] += 1
    ledger["by_engine"][key] = round(ledger["by_engine"].get(key, 0.0) + cost, 6)
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    LEDGER.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
    return out


def run_bot(app, path):
    t0 = time.monotonic()
    raw, segs = app.run_llm_ocr(str(path), "pdf" if path.suffix.lower() == ".pdf" else "image", None)
    return {"text": app.normalize_ocr_text(raw or ""), "segments": segs, "finish": "ok",
            "usable": bool(segs), "seconds": time.monotonic() - t0, "pages": 1,
            "cost_usd": 0.0, "model": app.LLM_OCR_MODEL}


def raw_path(engine, doc_id, rep):
    return RAW_DIR / engine / f"{doc_id}.r{rep}.json"


def run(engines, docs, reps):
    import logging
    logging.disable(logging.INFO)
    import app
    last_gpt = 0.0
    for engine in engines:
        done = failed = 0
        for doc in docs:
            path = CORPUS / doc["file"]
            for rep in range(1, reps + 1):
                out_file = raw_path(engine, doc["id"], rep)
                if out_file.exists():
                    continue
                if engine == "read" and rep > 1:
                    continue                      # Azure Read is deterministic
                try:
                    if engine == "read":
                        out = run_read(app, path)
                    elif engine in AZURE_GPT:
                        wait = AZURE_GPT[engine]["wait"] - (time.monotonic() - last_gpt)
                        if wait > 0:
                            time.sleep(wait)
                        last_gpt = time.monotonic()
                        out = run_gpt(app, path, engine)
                    elif engine == "bot":
                        out = run_bot(app, path)
                    else:
                        out = run_claude(app, path, engine)
                except RuntimeError as ex:        # the spending cap
                    print(f"STOP {engine}: {ex}")
                    return
                except Exception as ex:
                    failed += 1
                    print(f"  {engine} {doc['id']} r{rep}: FAILED {type(ex).__name__}: "
                          f"{str(ex)[:200]}")
                    continue
                out.update(engine=engine, doc=doc["id"], rep=rep)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
                done += 1
                secs = f"{out['seconds']:.1f}s" if out.get("seconds") else "cached"
                print(f"  {engine} {doc['id']} r{rep}: {len(out['text'])} chars, {secs}, "
                      f"finish={out['finish']}, ${out['cost_usd']:.4f}", flush=True)
        print(f"{engine}: {done} new answers, {failed} failed")


def status():
    docs = load_docs()
    print(f"{len(docs)} pages in the set")
    for engine in ENGINES:
        files = list((RAW_DIR / engine).glob("*.json")) if (RAW_DIR / engine).exists() else []
        rows = [json.loads(f.read_text(encoding="utf-8")) for f in files]
        cost = sum(r.get("cost_usd") or 0 for r in rows)
        bad = sum(1 for r in rows if not r.get("usable"))
        print(f"  {engine:7} answers={len(rows):3}  unusable={bad:2}  cost=${cost:.4f}")
    ledger = _ledger()
    print(f"Claude spent by the ledger: ${ledger['claude_usd']:.4f} of ${CLAUDE_CAP_USD:.2f} "
          f"({ledger['calls']} calls) {ledger['by_engine']}")


def main():
    ap = argparse.ArgumentParser(description="Run OCR engines over the same pages.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare")
    sub.add_parser("status")
    r = sub.add_parser("run")
    r.add_argument("--engines", required=True, help="comma list of: " + ", ".join(ENGINES))
    r.add_argument("--sets", default="real,tg,synth")
    r.add_argument("--roles", default="primary,fallback")
    r.add_argument("--only", help="comma list of page ids")
    r.add_argument("--reps", type=int, default=1, help="repeat each page this many times")
    r.add_argument("--limit", type=int)
    args = ap.parse_args()

    if args.cmd == "prepare":
        return prepare()
    if args.cmd == "status":
        return status()
    engines = [e.strip() for e in args.engines.split(",")]
    unknown = [e for e in engines if e not in ENGINES]
    if unknown:
        sys.exit(f"Unknown engine(s): {unknown}")
    docs = load_docs()
    if args.only:
        want = [x.strip() for x in args.only.split(",")]
        docs = [d for d in docs if d["id"] in want]
    else:
        docs = [d for d in docs if d["set"] in args.sets.split(",")
                and d["role"] in args.roles.split(",")]
    if args.limit:
        docs = docs[:args.limit]
    run(engines, docs, args.reps)


if __name__ == "__main__":
    main()
