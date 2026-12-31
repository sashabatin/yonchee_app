# QA toolkit

Automated black-box checks for the Yonchee bot's **OCR + content-language
detection**. Instead of manually feeding documents to the bot and eyeballing the
result, this runs a corpus of files through the bot's *real* extraction code and
scores it: which language was detected, how confident, and (where a reference
text exists) how accurate the OCR is.

It imports `extract_text` straight from [`../app.py`](../app.py), so it tests the
exact code path users hit — not a reimplementation. When the bot's OCR/detection
logic changes, re-run this to catch regressions.

It also includes a TTS voice smoke test, a synthetic-corpus generator, and a
Claude-assisted failure analysis (see below).

## Cost

Every case is a **real, billed Azure Document Intelligence call**. Keep the
corpus focused and use `--limit` / `--case` while iterating. Use `--dry-run` to
validate the manifest without spending anything.

## Setup

Needs the same Azure keys the bot uses. `app.py` loads them from the repo-root
`.env` automatically, so if the bot runs locally, this does too. A Telegram token
is **not** required (a dummy is injected — the bot is never started).

The Georgian/Armenian fallback cases also need `ANTHROPIC_API_KEY` in `.env`
(the fallback reader is Claude vision, a paid call); pure Azure cases don't.

## Adding cases

1. Drop the source file under `corpus/images/` (e.g. `corpus/images/uk-note.jpg`).
   PDFs work too — the runner picks the file type from the extension.
2. (Optional, for CER/WER) Put the ground-truth text in
   `corpus/expected/<id>.txt`.
3. Add an entry to [`cases.json`](cases.json):

   ```json
   {
     "id": "uk-note",
     "file": "images/uk-note.jpg",
     "expected_lang": "uk",
     "expected_text_file": "expected/uk-note.txt",
     "pinned_lang": null,
     "notes": "handwritten, low contrast"
   }
   ```

   - `expected_lang` — 2-letter code the detector *should* return (drives the
     accuracy metric). Omit to skip language scoring for that case.
   - `expected_text_file` — omit if you don't have a reference text yet; the case
     still contributes to language-detection accuracy.
   - `pinned_lang` — set to `ka`/`hy` to exercise the fallback OCR path
     (mirrors a user who pinned that language via `/language`). Usually `null`.

`cases.json` and `corpus/expected/*.txt` are tracked in git; source images are
git-ignored by default (see [`.gitignore`](.gitignore)) since they can be large.

## Running

```bash
python qa/run_ocr.py                  # every case
python qa/run_ocr.py --limit 5        # first 5 (cost control)
python qa/run_ocr.py --case uk-note   # one case
python qa/run_ocr.py --filter photo   # only cases whose id contains "photo"
python qa/run_ocr.py --save-text      # also store extracted text (for analyze.py)
python qa/run_ocr.py --dry-run        # validate manifest, no Azure calls

python qa/report.py                   # markdown report from the latest run
python qa/report.py qa/results/run-YYYYMMDD-HHMMSS.json
```

Each run writes `qa/results/run-<timestamp>.json` (git-ignored). `report.py`
renders it to a markdown table next to the JSON.

## Generating a synthetic corpus

`generate_corpus.py` renders embedded multilingual text to images — clean,
mildly degraded, and harshly degraded (warp + heavy blur/noise/low-res, to find
where OCR breaks) — plus a few PDFs and mixed-language cases, each with exact
ground truth. Output goes under `corpus/gen/` and `cases.gen.json` (both
git-ignored, reproducible from the script); `run_ocr.py` merges them in.

```bash
python qa/generate_corpus.py                      # ~140 cases, seed 42
python qa/run_ocr.py --filter harsh --save-text   # run just the harsh variants
```

Note: clean rendered text is read near-perfectly by Azure — the **harsh** variants
are where the signal is. Still no substitute for real photos of physical pages.

## TTS voice smoke test

`run_tts.py` synthesizes a short sample per language through the bot's real
`synthesize_with_tier()` and checks Azure returns completed audio — catching a
broken voice id / wrong locale / region-key problem. It prints which Speech
resource answered (free, paid, or fallback). It does not judge quality.

```bash
python qa/run_tts.py                  # all sampled languages
python qa/run_tts.py --lang uk,el     # only these
```

## Comparing OCR engines

`bench_engines.py` sends the same pages to Azure Read, Claude vision models
(Sonnet 5.6 is the bot's fallback reader) and gpt-4.1-mini (the fallback before
it), with the bot's own prompt, and keeps
every answer with its time, token counts and cost. `bench_score.py` turns the
answers into tables: letter and word error, words misread, invented and left
out per 1000, calls with no usable answer, seconds, and dollars per 1000 pages.

```bash
python qa/bench_engines.py prepare               # page set: real pages, JPEG re-encodes, ka/hy renders
python qa/bench_engines.py run --engines read,haiku
AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/ \
  python qa/bench_engines.py run --engines gpt   # uses the `az login` token, no key
python qa/bench_engines.py status                # answers collected, money spent

python qa/bench_score.py refs                    # reference drafts for the real pages
python qa/bench_score.py finalize                # write corpus/expected.local/<page>.txt
python qa/bench_score.py score --per-page        # tables -> results/m1/report.md
python qa/bench_score.py stability               # the same page asked several times
```

These calls are paid. Claude spend is counted from each response and a run stops
before `CLAUDE_CAP_USD`; answers are cached, so repeating a run is free.

Engines: `read` (Azure Read), `haiku`, `haiku_think`, `haiku_high`, `sonnet`, `opus`
(Claude), `bot` (the bot's own fallback reader, as deployed), and the Azure OpenAI
ones in `AZURE_GPT`: `gpt` (gpt-4.1-mini, the old fallback) and deployments made
for a comparison (`gpt41`, `gpt5mini`, `luna`, `terra`, each also with low
reasoning). The bot's Azure OpenAI resource was deleted on 2026-12-30, after the
switch to Claude; to run these engines again, create a resource and a deployment
of your own and put the deployment's name in `AZURE_GPT`.

A real page has no exact reference text. `refs` drafts one from the engines:
where they agree the text is taken as is, and every place where they differ is
listed in `results/m1/refs/<page>.open.txt` with a crop of that line in
`results/m1/refs/sheets/`. A person looks at the crops and writes the decisions
to `results/m1/refs/<page>.decisions.json` (`{"<place number>": "<engine whose
reading is right>"}`, or the right words as a string). Reference texts of the
real pages stay on this machine (`corpus/expected.local/` is git-ignored): the
photos carry personal data.

## Claude-assisted analysis

`analyze.py` takes a `--save-text` results file, picks the cases that went wrong
(errors, language mismatches, high CER), pairs expected vs extracted text, and
asks Claude to cluster the failure modes by language and suggest fixes. Needs
`ANTHROPIC_API_KEY` in `.env`.

```bash
python qa/analyze.py qa/results/run-YYYYMMDD-HHMMSS.json
```

## What it measures

| Metric | Meaning |
|--------|---------|
| Language accuracy | detected `locale2` vs `expected_lang` |
| CER / WER | character / word error rate vs ground truth (normalized) |
| Confidence / coverage | the detector's own scores |
| Auto-detect would fire | would the bot skip the language menu? (thresholds in `app.py`) |
| Duration | wall-clock per case |

## Files

- `run_ocr.py` — corpus runner; imports `extract_text` from the bot.
- `run_tts.py` — TTS voice smoke test; calls `synthesize_with_tier`.
- `ink_bench.py` — replays the "send this page to the LLM engine?" decision over
  `corpus/images/` from cached Azure Read results; `--label`/`--compare` give a
  before/after table for any change to the rescue triggers.
- `test_*.py` — offline tests, no Azure calls: `test_extract_rescue.py` (rescue
  triggers and page language), `test_segment.py` and `test_llm_ocr.py` (which
  language switches get their own voice), `test_ink_scan.py` (the pixel scan on
  drawn pages), `test_normalize.py` (text clean-up), `test_speech_tier.py` (the free
  Speech resource first, the paid one when it refuses), `test_log_filter.py` (no
  Telegram token in the logs), `test_prod_stats.py` (the reports of
  `tools/prod_stats.py`), `test_redact.py` (`tools/redact.py`: no token or key in
  what a tool prints into a chat), `test_limits.py` (what a person hears at the
  daily limit, the request for more and its approval, and that every interface
  text exists in all 8 languages), `test_ui_lang.py` (the interface language:
  `/interface`, what is stored, the command menus). Run each with
  `python qa/<name>.py`.
- `bench_engines.py`, `bench_score.py` — side-by-side comparison of OCR engines
  (see "Comparing OCR engines").
- `generate_corpus.py` — synthetic multilingual corpus generator (Pillow).
- `metrics.py` — CER/WER via Levenshtein (no dependencies).
- `report.py` — results JSON → markdown.
- `analyze.py` — Claude-assisted failure analysis (needs `ANTHROPIC_API_KEY`).
- `cases.json` — hand-authored corpus manifest (+ `cases.gen.json`, generated).
- `corpus/` — `images/` + `expected/` (manual); `gen/` (generated, git-ignored).
- `results/` — generated run outputs (git-ignored).

WER is skipped for no-space scripts (zh/ja/th), where it is not meaningful; CER
covers those.
