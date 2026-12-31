# Yonchee bot: working notes for Claude

A Telegram bot that reads documents aloud. A person sends a photo or a PDF, the bot
recognises the text and answers with a voice message. It was built for a blind user, so
the audio is the whole product: the listener cannot check it against the page. Text that
is invented, dropped or read in the wrong language is the worst kind of bug here.

The local file `HANDOFF.md` (not in git) holds the current state, open questions and the
names of the test bots. Read it first.

## How a request flows

1. `app.py` gets the update through a webhook (python-telegram-bot).
2. Azure Document Intelligence (`prebuilt-read`) reads the page. It is the main reader.
3. `_rescue_reason` decides whether the page needs the second reader. The second reader
   is Claude (`run_llm_ocr`, model in `LLM_OCR_MODEL`); it exists for scripts Azure Read
   cannot read (Georgian, Armenian). Its text is used only when `_llm_text_accepted` agrees.
4. The text is split by language (`_tidy_segments`), cleaned for listening
   (`normalize_ocr_text`, `prepare_tts_text`) and sent to Azure Speech, which returns
   Ogg/Opus, the format of Telegram voice messages. There is no ffmpeg step.
   `synthesize_with_tier` asks the free Speech resource first when there is one and
   repeats the request on the paid resource if it fails.
5. `log_usage` writes one `UsageMetrics` trace to App Insights per request.

## Layout

- `app.py`: the whole bot. `feedback_ai.py`: the feedback digest (Claude).
- `qa/`: tests and measuring tools. Not part of the image.
- `tools/prod_stats.py`: read-only numbers from prod and dev (needs `az login`).
- `.github/workflows/main.yml`: tests, image, deploy.
- `docs/`: older design notes; `docs/DEPLOY.md` describes the first manual setup.

## Branches and deploy

- Work goes to `dev`. A push to `dev` runs the tests and deploys the dev bot.
- Prod changes only through a pull request `dev -> main`, and only the owner merges it.
  Never push to `main`, never merge the PR.
- Dev and prod are two Container Apps (`yonchee-bot-dev`, `yonchee-bot-prod`) that scale
  to zero. They share the Azure Read and Speech resources, the storage account (rows are
  split by `PartitionKey` = environment) and App Insights (filter by `bot_env`).

## Commands

```
.venv/Scripts/python.exe qa/test_normalize.py        # each test file runs on its own
.venv/Scripts/python.exe qa/test_segment.py
.venv/Scripts/python.exe qa/test_ink_scan.py
.venv/Scripts/python.exe qa/test_extract_rescue.py
.venv/Scripts/python.exe qa/test_llm_ocr.py
.venv/Scripts/python.exe qa/test_speech_tier.py
.venv/Scripts/python.exe qa/test_redact.py
.venv/Scripts/python.exe qa/test_limits.py           # the daily limit, the request for more, the 8 languages
.venv/Scripts/python.exe qa/test_ui_lang.py          # the interface language: /interface, menus, what is stored
python tools/prod_stats.py engine  --days 3          # Azure Read vs Claude, per day
python tools/prod_stats.py latency --days 3          # processing time and waiting time
python tools/prod_stats.py errors  --env dev
python tools/prod_stats.py starts                    # cold starts: image size, pull time
python tools/prod_stats.py warm                      # replica hours against the free grant
python tools/prod_stats.py cost                      # the bill by meter
python tools/prod_stats.py logs --env dev --grep "is up"   # the container log, secrets masked
python tools/redact.py --count <folder>              # how many secrets a folder holds, no values
```

The tests are offline: they import `app.py` and replace every outside call.

## Checking a change

1. Offline tests.
2. Push to `dev`, wait for the run (`gh run watch`), check the revision and the log line
   `Bot @... is up (env=dev)`. The skill `deploy-check` has the steps.
3. Send real pages to the dev bot from the test Telegram account (skill `telegram-e2e`)
   and compare with the last run: language label, voice length, number of messages, time.
4. `python tools/prod_stats.py errors --env dev`.
5. Before a pull request: the `code-critic` agent on the diff, then fix or reject each
   finding.

## Rules

- **Secrets.** Never open, print or search inside `.env`. Name variables, never values.
  Say the same in every prompt for a subagent: one critic once printed a key into its
  transcript after a repo-wide search.
  Every tool result passes through `tools/redact.py` before Claude sees it (`hooks` in
  `.claude/settings.json`): the values of `.env` and anything shaped like a token or a
  key come out as `<hidden:...>`. It is a net, not a licence. It cannot hide the output
  of a command that fails (it only reports it), and it cannot know a secret that is
  neither in `.env` nor of a known shape. So: read a container log only with
  `python tools/prod_stats.py logs`, move a secret with a pipe that never prints it,
  and never write a mask by hand for one command.
- **Private data.** The repository is public. Template photos and their reference texts
  stay on the owner's machine (`qa/corpus/images/`, `qa/corpus/expected.local/`).
  Telegram ids, the dev bot's name and the test account's name never go into git.
- **Money.** Calls to paid APIs for measurements need a cost estimate and the owner's yes.
  Prices and limits for Claude models come from the docs, not from memory.
- **Azure.** Prod resources and anything shared change only after the owner agrees to the
  exact command. Settings that the workflow sets travel with the pull request.

## Things that have gone wrong before

- **A mask written by hand let a bot token into a chat.** On 2026-12-30 a line of the
  dev bot's log was printed with a `sed` mask that knew the token as `<id>:<secret>`.
  The line had it URL-encoded (`<id>%3A<secret>`), so the id was hidden and the secret
  half was not; the token had to be revoked. The bot also should not have logged it
  (`SensitiveDataFilter` in `app.py` knew only the first form). Masking now lives in
  one tested place, `tools/redact.py` (`qa/test_redact.py`); a new kind of secret goes
  there with a test, not into a one-off command.

- **A button pressed while the container slept did nothing.** Every button handler
  began with `await query.answer()`. Telegram refuses that answer when the tap is some
  seconds old ("Query is too old"), and a tap that wakes the container up always is.
  The exception ended the handler in its first line: on 2026-12-31 the owner pressed
  Approve on dev and got neither the bonus nor a word; prod lost two taps the same way
  on 2026-12-23. `prod_stats errors` showed nothing, because the library's line about
  an uncaught exception never left the container log. Now a tap is answered through
  `_answer_callback`, which cannot raise, and `_on_error` writes any uncaught exception
  where the report looks and tells the person. A button that shows nothing for half a
  minute gets tapped again, and every tap is its own update: a tap that gives or sends
  something has to be safe to repeat. The approval and the request for more are;
  "Listen to mission" sends its audio once per tap.

- **A check that looked at pixels sent good pages to the second reader for six months.**
  Any change to `_rescue_reason`, `_page_text_cells` or `_llm_text_accepted` must be run on
  real photos (`qa/ink_bench.py`), not only on clean scans.
- **Russian and Ukrainian** share an alphabet. Letters decide (`_cyrillic_evidence`), and
  one stray fragment must not switch the voice.
- **Handlers are async, the SDKs are not.** A blocking call inside a handler stalls the
  bot and Telegram sends the update again. Use `asyncio.to_thread` (not for the store,
  see below).
- **Interface texts exist in 8 languages** (`MESSAGES`). A new key goes into each;
  `qa/test_limits.py` fails on a key that a language lacks. The message about the daily
  limit lived only in English and Russian for half a year, and six texts of the first
  screen were English in six languages until 2026-12-31: an English sentence was read
  by, for one, a Polish voice. `interface_hint` belongs to /start and /help and not to
  `help`, which follows every page.
- **The interface language is chosen or followed, and the two must not mix**
  (`/interface`). `ui_lang` in the person's row holds only an explicit choice; the
  language of their Telegram goes to `tg_lang` and is never written to `ui_lang`, or a
  guess would turn into a choice. For the language, the row is read once per update (once more if that fails at once)
  (`_before_update`, the one handler of group -1: a second one there would never run)
  and `t()` uses what was found; the language_code of the update in hand wins over an
  older one. A message that goes out without the person's update (the automatic
  approval, the admin's answer) takes the language from the stored row
  (`_stored_ui_lang`); the closure or the button is the fallback for a row with
  neither field.
- **The command menu is four rows, the same for everybody** (`MENU_COMMANDS`).
  Telegram on Android opens it about four rows high, and a name that does not fit its
  row takes a second one: on 2026-12-31 the owner's phone showed ten rows (six commands,
  four more for an admin, one name wrapped) and the list had to be dragged up. A new
  command answers when typed and is named in a text; it enters the menu only in place of
  another, with a `cmd_*` name of a few words in all languages (`qa/test_ui_lang.py`
  holds four rows and 25 characters). The admin's commands are listed by `/help` for an
  admin (`ADMIN_HELP`), not in the menu.
- **Calls to the store stay on the event-loop thread**, without `asyncio.to_thread`:
  `last_read_ok` is one flag for everybody, and a read in another thread could flip it
  between another caller's `get_user` and its check.
- **The calls this release added have their own short limit** (`QUICK_CALL_LIMITS`):
  the read ahead of every handler and the read-back of a choice (`get_user_quick`),
  and the writes of `ui_lang`, `tg_lang` and `menu_sig`. With the SDK's defaults a
  silent storage holds the whole bot for about 20 minutes on one read. Writes that
  give or take a bonus keep the defaults: a write that lands after the read-back said
  "not there" gives twice. The reads of the page path keep them only because
  shortening them is the owner's decision: after a failed read `_consume_quota` lets
  the page through uncounted, so a shorter read cannot give twice, it only reads pages
  for free while the storage is down. `prod_stats errors` shows errors only; a failed
  read and a slow one are warnings, found with `prod_stats logs --grep`.
- **The command menus live at Telegram**, one per language and one per chat of a person
  who chose a language. A chat's menu wins over the menu of a language, so a menu left
  in a chat stays until it is deleted for that chat: every start takes away the one
  that older code gave each admin's chat. Code from before `/interface` overwrites only
  the default menu and the admins', so after going back past that release people still
  see `/interface` and get silence; see "Going back" in the `deploy-check` skill.
- **There is no payment.** A person at the daily limit gets a button that sends a
  request to the admin's chat with the bot (Approve gives +50 requests for 30 days).
  `/donate` and its packs are not advertised until a real way to pay exists.
- **The smallest pack approves itself after 10 minutes, once a person in 30 days**
  (`AUTO_APPROVE_MINUTES`, `AUTO_APPROVE_EVERY_DAYS`; both have defaults in the code and
  are set nowhere; 0 minutes switches it off). Without the 30 days the daily limit would
  limit nothing. The request that waits lives in the person's row of the store, not in
  memory: the timer started with a request dies with the container (five idle minutes
  on dev, an hour on prod), so the same approval also happens when the person comes
  back (a refused page, `/limits`, one more tap). An admin's Approve gives the bonus
  only while that stored request waits. A rejection, and an Approve by hand of a request
  that would have approved itself, both count as that person's automatic pack for the
  30 days.
- **The store never raises.** `_TableStore` logs a failed write and goes on, and a
  failed read comes back as an empty row. An empty row used to be taken for "a new
  day" and written back, which wiped the person's bonus. Now `user_store.last_read_ok`
  says whether the last read was answered: after a failed read nothing is written,
  and every step that gives or refuses something reads back what it wrote and treats
  "no answer" as unknown, never as "not there".
- **Some settings are set by hand on the Container Apps and are not in the workflow:**
  `ADMIN_USER_IDS`, `OCR_FALLBACK`, `FREE_DAILY_LIMIT` (dev). A deploy keeps them. A
  variable that exists only on dev does not exist on prod.
- **`az containerapp update` cannot set the cooldown** but keeps the value it finds. A
  direct change to the app template needs a new `revisionSuffix`, or it fails.
- **A container that starts pulls its image tag again.** With a moving tag (`:prod`) an
  old revision silently got new code, and a failed deploy did not leave prod on the old
  one. Images are tagged per run (`prod-<run>`), and each revision keeps its own tag.
- **The image lives only in GitHub's registry, and the package must stay public.** The
  Container Apps pull it without a password. A deploy checks that first and stops, but a
  package made private between deploys shows only as a bot that does not wake up: a
  cold start cannot pull its image (it may still work while a node has the image
  cached). A deleted image version or an outage of the registry looks the same; there
  is no second registry to fall back to.
- **The image has one system package**, `libasound2`, for the Speech library. The
  workflow creates the bot and a synthesizer inside the image before it pushes it; that
  catches a missing library, not a bad key or network. Only a page sent to the deployed
  bot proves that speech works.
- **The first answer after idle takes about half a minute, sometimes a minute** (the
  container has to start). The help text promises "up to a minute"; keep the two in step.
- **Azure allows one free Speech resource per subscription.** It refuses requests once
  the month's 0.5 million characters are used up, or when more than 20 arrive in a
  minute, and it does not start charging instead. So the bot never depends on it alone:
  the paid resource stays and reads whatever the free one refuses. The free key
  (`AZURE_SPEECH_FREE_API_KEY`) is optional; without it only the paid resource is used.
  Dev and prod use the same free resource, so its allowance is one for both: template
  runs on dev, `qa/run_tts.py` and a local bot with that key all spend it, and prod then
  pays for what is over. The free resource must be in the region of `AZURE_REGION`. A wrong key or region does
  not break anything you can see: the paid resource reads everything. Check
  `python tools/prod_stats.py usage`: the columns `paid_chars` and `free_refused`.
