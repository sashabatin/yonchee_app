---
name: telegram-e2e
description: Send real pages to the Yonchee bot from the test Telegram account in the browser and read what the bot answers (language label, voice message and its length, number of messages, seconds to answer). Use after a deploy to dev, before a pull request into main, and for the short check of prod after a merge.
allowed-tools:
  - Read
  - Bash(python tools/prod_stats.py *)
  - mcp__playwright__browser_navigate
  - mcp__playwright__browser_evaluate
  - mcp__playwright__browser_run_code_unsafe
  - mcp__playwright__browser_file_upload
  - mcp__playwright__browser_close
---

# Pages through the real bot

The offline tests replace Azure and Telegram. This run does not: a real photo goes through
Telegram's compression, the deployed container, Azure Read, the second reader and Azure
Speech. It is the only check that sees what the listener gets.

## What you need

- The Playwright browser profile of this folder, signed in to Telegram Web as the test
  account. If it shows a login screen, stop and ask the owner to sign in.
- The names of the dev and prod bots and the titles of their chats: `HANDOFF.md` (local).
  They are not in git on purpose.
- Pages: `qa/corpus/images/` (local copies of the owner's templates, not in git).

## Steps

1. Open the chat: `browser_navigate` to `https://web.telegram.org/k/#@<bot name>`.
2. Name the expected chat, so that nothing is ever sent to another one:
   `browser_evaluate` with `() => { window.__botTitle = '<chat title>'; }`.
3. For each page: `browser_run_code_unsafe` with
   `filename: .claude/skills/telegram-e2e/scripts/send_wait_next.js` (the first call only
   opens the file chooser), then `browser_file_upload` with the absolute path, then the
   script again. The second call sends the page, waits for the voice message and opens
   the chooser for the next page. The tool shows no return value while a chooser is open,
   so the script keeps every answer in the page.
   - A PDF goes through the "Document" chooser: before the script call that opens the
     chooser for it, run `browser_evaluate` with `() => { window.__nextKind = 'doc'; }`,
     and set it back to `'photo'` afterwards.
   - Several photos in one `browser_file_upload` are sent as an album; the bot answers
     them one after another.
4. After the last page cancel the open chooser (`browser_file_upload` without paths),
   read the answers with `browser_evaluate`: `() => window.__results` (seconds until the
   voice message, the bot's messages, buttons; one entry per page), and close the
   browser. Open the browser once per run, not once per page.
5. Read the server side: `python tools/prod_stats.py engine --env dev --days 1` and
   `errors --env dev --days 1`.

## Commands and buttons

Everything that is not a page (`/start`, `/interface`, `/limits`, a button under a
message) goes through `scripts/say_or_tap.js`. Say what to do with `browser_evaluate`:
`() => { window.__act = [ { say: '/interface' }, { tap: 'Deutsch' } ]; }`, then call the
script with `browser_run_code_unsafe` (`filename`). It returns one entry per step: what the
bot sent, the buttons, and for a tap the text the tapped message was edited into. Put
several steps into one call: the tool prints the whole script every time.

- `first` is the seconds until the answer was seen, `sec` until the message stopped
  changing (Telegram Web redraws it), so compare `first`.
- The seconds measured here include the way through Telegram in both directions. What
  the bot itself took is in its log: a line `The read ahead of the handlers took`
  appears when the storage was slow, and the lines of one handler show how long it ran.
- The interface language of the test account is left on "Automatic" at the end of a
  run, or the next run starts in another language.

## Sets

- Short (after every deploy): `ukr2.png`, `rus.png`, one phone photo
  (`photo_2026-06-13_23-21-12.jpg`), `ka1.png`, `en-ge1.png`, `basic-text.pdf`.
- Full (before a pull request that touches reading or speech): every file in the folder.
- Prod after a merge: one Ukrainian page and one Georgian page, nothing more.

## What to compare

- One status message that turns into the language label; one voice message per page.
- Language label and voice length against the previous run (kept in `HANDOFF.md`).
- Engine: Ukrainian, Russian and English pages by Azure Read; Georgian and Armenian by
  the second reader (`rescue_reason` in the `engine` report).
- A first answer after idle minutes includes a cold start. Time the second page.
- The dev bot has a daily limit per user (`FREE_DAILY_LIMIT`); `/limits` shows what is left.
