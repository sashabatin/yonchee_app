"""Score the answers collected by bench_engines.py.

    python qa/bench_score.py agree              # how close the engines are to each other
    python qa/bench_score.py refs               # draft reference texts for the real pages
    python qa/bench_score.py finalize           # write the reference texts
    python qa/bench_score.py score              # the tables (qa/results/m1/report.md)
    python qa/bench_score.py stability          # repeated calls of the same page

Texts are compared in a "spoken" form: lower case, no punctuation or quotes,
numbers and in-word hyphens and apostrophes kept. It is what the voice says,
and it stops a different dash or quote style from counting as a reading error.

Synthetic pages come with an exact reference. A real page has none, so `refs`
builds one from the engines themselves: where they agree the text is taken, and
every place where they differ is listed with a crop of that line from the page,
to be settled by eye (decisions go to qa/results/m1/refs/<page>.decisions.json).
A place is accepted without a look only when most engines agree, they come from
two vendors, and Azure Read is among them: a reference voted by three models of
the same kind against the one engine that reads letter by letter would be unfair
to that engine.
"""
import argparse
import json
import re
import statistics
import sys
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

from bench_engines import CORPUS, ENGINES, OUT_DIR, QA_DIR, RAW_DIR, load_docs

REFS_DIR = OUT_DIR / "refs"
SHEETS_DIR = REFS_DIR / "sheets"
LOCAL_REF_DIR = CORPUS / "expected.local"
READ_CACHE = QA_DIR / "results" / "read_cache"

from bench_engines import AZURE_GPT, CLAUDE, PRICES  # noqa: E402

FAMILY = {"read": "azure", "bot": "anthropic", **{e: "openai" for e in AZURE_GPT},
          **{e: "anthropic" for e in CLAUDE}}
# An engine whose word order is this far from the pivot's (a page read column by
# column the other way) cannot vote on single words.
MIN_VOTER_SIMILARITY = 0.6
# A leftover word this close to a reference word is a misreading of it; anything
# further away was invented.
MISREAD_SIMILARITY = 0.6
KEEP_PUNCT = set("%&@#§")
_SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
# Letters that look the same in Latin and Cyrillic capitals. No eye can tell
# "07.009.21-AC" from "07.009.21-АС", so inside a token that has a digit or a
# Cyrillic letter they count as one letter. A whole word in the wrong alphabet
# ("no CH" for "по СН") is left alone: that one the voice does read wrong.
_LOOKALIKE = str.maketrans("aceopxykmhbti", "асеорхукмнвті")


def _fold_lookalikes(token):
    if any(ch.isdigit() or "\u0400" <= ch <= "\u04ff" for ch in token):
        return token.translate(_LOOKALIKE)
    return token


def spoken(text):
    t = unicodedata.normalize("NFC", text or "").lower().replace("ё", "е")
    t = re.sub(r"[’ʼ`´‘]", "'", t)
    t = re.sub(r"[‐‑‒–—―−]", "-", t).translate(_SUPERSCRIPT).replace("|", " ")
    # A hyphen between letters is not heard, and a word broken at a line end
    # ("utter- ing") is one word: join both, for every engine alike.
    t = re.sub(r"(?<=[^\W\d_])-\s*(?=[^\W\d_])", "", t)
    out, n = [], len(t)
    for i, ch in enumerate(t):
        if unicodedata.category(ch)[0] != "P" or ch in KEEP_PUNCT:
            out.append(ch)
            continue
        prev = t[i - 1] if i else " "
        nxt = t[i + 1] if i + 1 < n else " "
        if ch == "'" and prev.isalpha() and nxt.isalpha():
            out.append(ch)
        elif ch in ".,:/-" and prev.isdigit() and nxt.isdigit():
            out.append(ch)
        elif ch == "-" and prev.isalnum() and nxt.isalnum():
            out.append(ch)
        else:
            out.append(" ")
    return " ".join(_fold_lookalikes(tok) for tok in "".join(out).split())


def edit_distance(a, b):
    """Levenshtein distance between two sequences (Myers' bit-vector algorithm:
    one big-integer step per item of `b`, so a 3000-character page takes
    milliseconds where the plain table takes seconds)."""
    if not a:
        return len(b)
    m = len(a)
    peq = {}
    for i, item in enumerate(a):
        peq[item] = peq.get(item, 0) | (1 << i)
    mask, last = (1 << m) - 1, 1 << (m - 1)
    pv, mv, score = mask, 0, m
    for item in b:
        eq = peq.get(item, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | (~(xh | pv) & mask)
        mh = pv & xh
        if ph & last:
            score += 1
        elif mh & last:
            score -= 1
        ph = ((ph << 1) | 1) & mask
        mh = (mh << 1) & mask
        pv = mh | (~(xv | ph) & mask)
        mv = ph & xv
    return score


def word_errors(ref_words, hyp_words):
    """(misread, invented, omitted), whatever the order the words came in."""
    ref_left, hyp_left = Counter(ref_words), Counter(hyp_words)
    common = ref_left & hyp_left
    pool = list((ref_left - common).elements())
    misread = invented = 0
    for word in (hyp_left - common).elements():
        best, best_i = 0.0, -1
        for i, ref in enumerate(pool):
            if ref is None:
                continue
            s = SequenceMatcher(None, word, ref, autojunk=False).ratio()
            if s > best:
                best, best_i = s, i
        if best >= MISREAD_SIMILARITY:
            misread += 1
            pool[best_i] = None
        else:
            invented += 1
    return misread, invented, sum(1 for r in pool if r is not None)


def optional_phrases(doc):
    """Text that is on the page but cannot be asked of an engine, such as a line
    cut in half by the edge of the photo: one phrase per line of
    expected.local/<page>.optional.txt. An engine that reads it is not charged
    with inventing words, and one that skips it is not charged with an omission."""
    p = LOCAL_REF_DIR / f"{doc.get('ref_of') or doc['id']}.optional.txt"
    if not p.exists():
        return []
    return [spoken(line).split() for line in p.read_text(encoding="utf-8").splitlines()
            if spoken(line)]


def score_answer(ref, text, optional=()):
    rw, hw = spoken(ref).split(), spoken(text).split()
    for phrase in optional:
        i = 0
        while i + len(phrase) <= len(hw):
            if hw[i:i + len(phrase)] == phrase:
                del hw[i:i + len(phrase)]
            else:
                i += 1
    r, h = " ".join(rw), " ".join(hw)
    mis, inv, om = word_errors(rw, hw)
    return {"cer": edit_distance(r, h) / len(r), "wer": edit_distance(rw, hw) / len(rw),
            "mis": mis, "inv": inv, "om": om, "n": len(rw)}


# --- data ---------------------------------------------------------------------

def load_answers():
    out = {}
    for engine in ENGINES:
        folder = RAW_DIR / engine
        if not folder.exists():
            continue
        for f in folder.glob("*.json"):
            r = json.loads(f.read_text(encoding="utf-8"))
            out.setdefault(engine, {}).setdefault(r["doc"], {})[r["rep"]] = r
    return out


def reference_for(doc):
    if doc.get("expected"):
        p = CORPUS / doc["expected"]
        if p.exists():
            return p.read_text(encoding="utf-8")
    p = LOCAL_REF_DIR / f"{doc.get('ref_of') or doc['id']}.txt"
    return p.read_text(encoding="utf-8") if p.exists() else None


def group_of(doc):
    cid = doc["id"]
    if doc["set"] == "synth":
        base = "fb-syn" if doc["role"] == "fallback" else "syn"
        for kind in ("harsh", "degraded"):
            if kind in cid:
                return f"{base}-{kind}"
        return f"{base}-clean"
    if doc["role"] == "fallback":
        return "fb-" + doc["set"]
    if doc["kind"] == "photo":
        return "photo"
    return "page" if doc["set"] == "real" else "page-tg"


GROUP_TITLES = {
    "photo": "Настоящие фото страниц (ru, en)",
    "page": "Чистые страницы и сканы",
    "page-tg": "Те же страницы после сжатия JPEG",
    "syn-clean": "Синтетика uk/ru/en: числа и смесь, чисто",
    "syn-degraded": "Синтетика uk/ru/en: лёгкие искажения",
    "syn-harsh": "Синтетика uk/ru/en: тяжёлые искажения",
    "fb-real": "Грузинский и армянский: настоящие страницы",
    "fb-tg": "Грузинский и армянский: после сжатия JPEG",
    "fb-syn-clean": "Грузинский и армянский, синтетика: чисто",
    "fb-syn-degraded": "Грузинский и армянский, синтетика: лёгкие искажения",
    "fb-syn-harsh": "Грузинский и армянский, синтетика: тяжёлые искажения",
}


# --- agreement ----------------------------------------------------------------

def cmd_agree(args):
    answers, docs = load_answers(), load_docs()
    engines = [e for e in ENGINES if e in answers]
    print("word-order similarity to Azure Read / to the closest other engine; chars")
    for doc in docs:
        if args.only and doc["id"] not in args.only.split(","):
            continue
        words = {e: spoken(answers[e][doc["id"]][1]["text"]).split()
                 for e in engines if 1 in answers[e].get(doc["id"], {})}
        cells = []
        for e in engines:
            if e not in words:
                cells.append(f"{e}: -")
                continue
            others = [SequenceMatcher(None, words[e], words[o], autojunk=False).ratio()
                      for o in words if o != e]
            to_read = (SequenceMatcher(None, words["read"], words[e], autojunk=False).ratio()
                       if "read" in words and e != "read" else None)
            cells.append(f"{e}: {'' if to_read is None else f'{to_read:.2f}/'}"
                         f"{max(others) if others else 0:.2f} n={len(words[e])}")
        print(f"{doc['id']:26} " + "  ".join(cells))


# --- reference texts ----------------------------------------------------------

def _variant(pivot, opcodes, hyp, a, b):
    out = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            lo, hi = max(i1, a), min(i2, b)
            if lo < hi:
                out.extend(pivot[lo:hi])
        elif a <= i1 and i2 <= b:
            out.extend(hyp[j1:j2])
    return out


def build_regions(doc_id, words, pivot=None):
    """words: {engine: [spoken words]}. Returns (pivot engine, pivot words,
    voters, regions); a region is a stretch of the pivot where a voter differs.
    The pivot gives the reading order: Azure Read when it read the page, unless
    `pivot` names another engine (a table that Read takes out of row order, a
    column Read dropped)."""
    usable = {e: w for e, w in words.items() if w}
    sims = {e: statistics.mean(SequenceMatcher(None, w, o, autojunk=False).ratio()
                               for oe, o in usable.items() if oe != e)
            for e, w in usable.items()}
    read_ok = "read" in usable and sims["read"] >= MIN_VOTER_SIMILARITY
    pivot_engine = pivot or ("read" if read_ok else max(sims, key=sims.get))
    pivot = usable[pivot_engine]
    ops, voters = {}, [pivot_engine]
    for e, w in usable.items():
        if e == pivot_engine:
            continue
        sm = SequenceMatcher(None, pivot, w, autojunk=False)
        if sm.ratio() >= MIN_VOTER_SIMILARITY:
            ops[e] = sm.get_opcodes()
            voters.append(e)
    spans = sorted((i1, i2) for e in ops for tag, i1, i2, _, _ in ops[e] if tag != "equal")
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    regions = []
    for idx, (a, b) in enumerate(merged):
        variants = {pivot_engine: pivot[a:b]}
        for e in ops:
            variants[e] = _variant(pivot, ops[e], usable[e], a, b)
        groups = {}
        for e, v in variants.items():
            groups.setdefault(tuple(v), []).append(e)
        best, backers = max(groups.items(), key=lambda kv: (len(kv[1]), "read" in kv[1]))
        auto = (len(backers) * 2 > len(variants)
                and len({FAMILY[e] for e in backers}) >= 2
                and (not read_ok or "read" in backers))
        regions.append({"idx": idx, "a": a, "b": b, "status": "auto" if auto else "open",
                        "chosen": list(best), "backers": backers,
                        "before": pivot[max(0, a - 6):a], "after": pivot[b:b + 6],
                        "variants": variants})
    return pivot_engine, pivot, voters, regions


def _read_geometry(doc):
    """Azure Read's word boxes for a one-page image: (boxes per spoken token, angle)."""
    cache = READ_CACHE / ((CORPUS / doc["file"]).name + ".json")
    if not cache.exists():
        return None, 0
    result = json.loads(cache.read_text(encoding="utf-8"))
    pages = result.get("pages") or []
    if len(pages) != 1:
        return None, 0
    tokens = []
    for w in pages[0].get("words") or []:
        poly = w.get("polygon") or []
        box = (min(poly[0::2]), min(poly[1::2]), max(poly[0::2]), max(poly[1::2]))
        for tok in spoken(w.get("content", "")).split():
            tokens.append((tok, box))
    return tokens, pages[0].get("angle") or 0


def _crop_sheets(doc, pivot, regions):
    """Save sheets of line crops for the open regions (the pivot must be Azure Read)."""
    from PIL import Image, ImageDraw
    tokens, angle = _read_geometry(doc)
    if not tokens:
        return 0
    sm = SequenceMatcher(None, pivot, [t for t, _ in tokens], autojunk=False)
    box_of = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                box_of[i1 + k] = tokens[j1 + k][1]
    img = Image.open(CORPUS / doc["file"]).convert("RGB")
    sideways = 45 < abs(angle) < 135
    crops = []
    for r in regions:
        if r["status"] != "open":
            continue
        idxs = [i for i in range(r["a"] - 2, r["b"] + 2) if i in box_of]
        if not idxs:
            near = [i for i in box_of if abs(i - r["a"]) <= 8]
            idxs = sorted(near, key=lambda i: abs(i - r["a"]))[:2]
        if not idxs:
            continue
        boxes = [box_of[i] for i in idxs]
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
        line = min((b[2] - b[0]) if sideways else (b[3] - b[1]) for b in boxes) or 20
        along, across = 3.0 * line, 0.9 * line
        dx, dy = (across, along) if sideways else (along, across)
        crop = img.crop((max(0, int(x0 - dx)), max(0, int(y0 - dy)),
                         min(img.width, int(x1 + dx)), min(img.height, int(y1 + dy))))
        if abs(angle) > 45:
            crop = crop.rotate(round(angle / 90) * 90, expand=True)
        scale = min(3.0, 1100 / crop.width)
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.LANCZOS)
        crops.append((r["idx"], crop))
    SHEETS_DIR.mkdir(parents=True, exist_ok=True)
    for old in SHEETS_DIR.glob(f"{doc['id']}-*.png"):
        old.unlink()
    per_sheet, count = 7, 0
    for s in range(0, len(crops), per_sheet):
        part = crops[s:s + per_sheet]
        height = sum(c.height + 34 for _, c in part)
        sheet = Image.new("RGB", (1120, height), (255, 255, 255))
        draw, y = ImageDraw.Draw(sheet), 0
        for idx, c in part:
            draw.rectangle((0, y, 1120, y + 30), fill=(225, 235, 255))
            draw.text((8, y + 8), f"#{idx}", fill=(0, 0, 160))
            sheet.paste(c, (10, y + 32))
            y += c.height + 34
        sheet.save(SHEETS_DIR / f"{doc['id']}-{s // per_sheet + 1}.png")
        count += 1
    return count


def cmd_refs(args):
    answers, docs = load_answers(), load_docs()
    REFS_DIR.mkdir(parents=True, exist_ok=True)
    total_open = 0
    for doc in docs:
        if doc["set"] != "real" or doc.get("expected"):
            continue
        if args.only and doc["id"] not in args.only.split(","):
            continue
        words = {e: spoken(answers[e][doc["id"]][1]["text"]).split()
                 for e in answers if 1 in answers[e].get(doc["id"], {})
                 and (args.engines is None or e in args.engines.split(","))}
        pivot_engine, pivot, voters, regions = build_regions(doc["id"], words, args.pivot)
        opened = [r for r in regions if r["status"] == "open"]
        sheets = _crop_sheets(doc, pivot, regions) if pivot_engine == "read" else 0
        (REFS_DIR / f"{doc['id']}.json").write_text(json.dumps(
            {"doc": doc["id"], "pivot": pivot_engine, "voters": voters, "pivot_words": pivot,
             "regions": regions}, ensure_ascii=False, indent=1), encoding="utf-8")
        lines = [f"# {doc['id']}: pivot={pivot_engine}, voters={voters}, words={len(pivot)}, "
                 f"regions={len(regions)}, open={len(opened)}", ""]
        for r in opened:
            lines.append(f"#{r['idx']}  ...{' '.join(r['before'])} [ ] {' '.join(r['after'])}...")
            for e, v in r["variants"].items():
                lines.append(f"    {e:7} {' '.join(v) or '(nothing)'}")
        (REFS_DIR / f"{doc['id']}.open.txt").write_text("\n".join(lines), encoding="utf-8")
        total_open += len(opened)
        left_out = sorted(set(words) - set(voters))
        print(f"{doc['id']:24} pivot={pivot_engine:6} words={len(pivot):4} regions={len(regions):3} "
              f"open={len(opened):3} sheets={sheets}" + (f"  not voting: {left_out}" if left_out else ""))
    print(f"open places to settle by eye: {total_open}")


def cmd_finalize(args):
    LOCAL_REF_DIR.mkdir(parents=True, exist_ok=True)
    for f in sorted(REFS_DIR.glob("*.json")):
        if f.name.endswith(".decisions.json"):
            continue
        data = json.loads(f.read_text(encoding="utf-8"))
        dec_file = REFS_DIR / f"{data['doc']}.decisions.json"
        decisions = json.loads(dec_file.read_text(encoding="utf-8")) if dec_file.exists() else {}
        whole = decisions.get("whole_text")
        if whole is not None:
            words, unsettled = spoken(whole).split(), 0
        else:
            words, pos, unsettled = [], 0, 0
            for r in data["regions"]:
                words.extend(data["pivot_words"][pos:r["a"]])
                d = decisions.get(str(r["idx"]))
                if d is None:
                    chosen = r["chosen"]
                    unsettled += r["status"] == "open"
                elif isinstance(d, str):
                    chosen = r["variants"][d] if d in r["variants"] else spoken(d).split()
                else:
                    chosen = d
                words.extend(chosen)
                pos = r["b"]
            words.extend(data["pivot_words"][pos:])
        if unsettled and not args.allow_unsettled:
            print(f"{data['doc']:24} skipped: {unsettled} open places have no decision")
            continue
        (LOCAL_REF_DIR / f"{data['doc']}.txt").write_text(" ".join(words), encoding="utf-8")
        print(f"{data['doc']:24} {len(words)} words" + (f", {unsettled} unsettled" if unsettled else ""))


# --- tables -------------------------------------------------------------------

def cmd_score(args):
    answers, docs = load_answers(), load_docs()
    engines = [e for e in ENGINES if e in answers]
    # Azure Read answers taken from ink_bench's cache carry no timing; that bench
    # wrote the seconds of its own live calls to ink-after.json.
    read_seconds = {}
    for name in ("ink-after.json", "ink-before.json"):
        timing = QA_DIR / "results" / name
        if timing.exists():
            for r in json.loads(timing.read_text(encoding="utf-8")):
                if r.get("read_s") and r["file"] not in read_seconds:
                    read_seconds[r["file"]] = r["read_s"]
    rows, no_ref = [], []
    for doc in docs:
        ref = reference_for(doc)
        if not ref or not spoken(ref):
            no_ref.append(doc["id"])
            continue
        for e in engines:
            r = answers[e].get(doc["id"], {}).get(1)
            if r is None:
                continue
            s = score_answer(ref, r["text"], optional_phrases(doc))
            # The bot speaks whatever text came back, so "no answer" is an empty
            # text; a call that ended any other way than normally is counted apart.
            s.update(engine=e, doc=doc["id"], group=group_of(doc),
                     usable=bool(r["text"].strip()),
                     clean_finish=r.get("finish") in ("ok", "stop", "end_turn"),
                     seconds=r.get("seconds") or read_seconds.get((CORPUS / doc["file"]).name),
                     cost=((r["tokens_in"] * PRICES[e][0] + r["tokens_out"] * PRICES[e][1]) / 1e6
                           if e in PRICES and r.get("tokens_in") is not None
                           else r.get("cost_usd") or 0.0),
                     tokens_out=r.get("tokens_out"),
                     pages=r.get("pages") or 1)
            rows.append(s)
    (OUT_DIR / "scores.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    out = []
    head = ("| Движок | Страниц | Ошибка по буквам, среднее | медиана | Ошибка по словам | "
            "Неверно прочитано на 1000 слов | Выдумано на 1000 | Пропущено на 1000 | "
            "Без ответа | Оборвано | Секунд | $ за 1000 страниц |")
    for group, title in GROUP_TITLES.items():
        part = [r for r in rows if r["group"] == group]
        if not part:
            continue
        out += [f"### {title}", "", head, "|" + "---|" * 12]
        for e in engines:
            rs = [r for r in part if r["engine"] == e]
            if not rs:
                continue
            n = sum(r["n"] for r in rs)
            secs = [r["seconds"] for r in rs if r["seconds"]]
            pages = sum(r["pages"] for r in rs)
            out.append(
                f"| {e} | {len(rs)} | {statistics.mean(r['cer'] for r in rs):.3f} | "
                f"{statistics.median(r['cer'] for r in rs):.3f} | "
                f"{statistics.mean(r['wer'] for r in rs):.3f} | "
                f"{1000 * sum(r['mis'] for r in rs) / n:.1f} | "
                f"{1000 * sum(r['inv'] for r in rs) / n:.1f} | "
                f"{1000 * sum(r['om'] for r in rs) / n:.1f} | "
                f"{sum(1 for r in rs if not r['usable'])} | "
                f"{sum(1 for r in rs if not r['clean_finish'])} | "
                f"{statistics.mean(secs) if secs else 0:.1f} | "
                f"{1000 * sum(r['cost'] for r in rs) / pages:.2f} |")
        out.append("")
    if args.per_page:
        out += ["### По страницам: ошибка по буквам", "",
                "| Страница | " + " | ".join(engines) + " |", "|---|" + "---|" * len(engines)]
        for doc in docs:
            cells = [next((f"{r['cer']:.3f}" for r in rows
                           if r["doc"] == doc["id"] and r["engine"] == e), "") for e in engines]
            if any(cells):
                out.append(f"| {doc['id']} | " + " | ".join(cells) + " |")
        out.append("")
    if no_ref:
        out.append(f"Без эталона, в таблицы не вошли: {', '.join(no_ref)}")
    text = "\n".join(out)
    (OUT_DIR / "report.md").write_text(text, encoding="utf-8")
    print(text)


def cmd_stability(args):
    answers, docs = load_answers(), load_docs()
    print("page, engine: usable answers of all; finish reasons; output tokens; "
          "largest letter difference between two answers")
    for doc in docs:
        for e in ENGINES:
            reps = answers.get(e, {}).get(doc["id"], {})
            if len(reps) < 2:
                continue
            texts = [spoken(r["text"]) for _, r in sorted(reps.items())]
            diffs = [edit_distance(texts[i], texts[j]) / max(1, len(texts[i]), len(texts[j]))
                     for i in range(len(texts)) for j in range(i + 1, len(texts))]
            print(f"{doc['id']:12} {e:7} usable={sum(1 for r in reps.values() if r.get('usable'))}"
                  f"/{len(reps)}  finish={[r['finish'] for _, r in sorted(reps.items())]}  "
                  f"tokens_out={[r.get('tokens_out') for _, r in sorted(reps.items())]}  "
                  f"max_diff={max(diffs):.3f}")


def cmd_selftest(args):
    import random
    import metrics
    rnd = random.Random(1)
    for _ in range(300):
        a = "".join(rnd.choice("abcde ") for _ in range(rnd.randint(0, 40)))
        b = "".join(rnd.choice("abcde ") for _ in range(rnd.randint(0, 40)))
        assert edit_distance(a, b) == metrics._levenshtein(list(a), list(b)), (a, b)
        assert edit_distance(a.split(), b.split()) == metrics._levenshtein(a.split(), b.split())
    assert spoken("«Об'єкт» — К-5, 14:30; м². Ё!") == "об'єкт к-5 14:30 м2 е"
    assert spoken("utter- ing | tip-top - У-19") == "uttering tiptop у-19"
    assert spoken("M50 и М50, 21-AC, no CH") == "м50 и м50 21-ас no ch"
    assert word_errors("a b c d".split(), "d c b a".split()) == (0, 0, 0)
    assert word_errors(["библиотека", "зал"], ["библиотеки", "xyz", "qq"]) == (1, 2, 1)
    assert score_answer("a b c", "a b c d e", [["d", "e"]])["inv"] == 0
    assert score_answer("a b c", "a b c d e")["inv"] == 2
    print("selftest ok")


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="Score OCR engine answers.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("agree")
    a.add_argument("--only")
    r = sub.add_parser("refs")
    r.add_argument("--only")
    r.add_argument("--engines", help="comma list of engines that may vote (default: all)")
    r.add_argument("--pivot", help="engine whose reading order the draft follows")
    f = sub.add_parser("finalize")
    f.add_argument("--allow-unsettled", action="store_true")
    s = sub.add_parser("score")
    s.add_argument("--per-page", action="store_true")
    sub.add_parser("stability")
    sub.add_parser("selftest")
    args = ap.parse_args()
    {"agree": cmd_agree, "refs": cmd_refs, "finalize": cmd_finalize, "score": cmd_score,
     "stability": cmd_stability, "selftest": cmd_selftest}[args.cmd](args)


if __name__ == "__main__":
    main()
