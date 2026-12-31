"""A person who runs out of free requests is told so in their language and can
ask the author for more with one button.

Why this test exists: the old message sent people to "support the project", and
behind it were packs with no price and the words "payment simulation". It also
existed only in English and Russian, so a Ukrainian or Polish screen reader read
it in English. The limit is the only thing between the bot and its bill, so it
stays; what a refused person hears has to be true and has to lead somewhere.

The whole path is driven here with Telegram, the store and the telemetry
replaced: refusal -> button -> request in the admin's chat -> approval -> the
next page is read.

Buttons are the other half of it. A tap that has to wake the container up is
answered half a minute later, and Telegram then refuses the bot's answer to the
tap ("Query is too old"). That refusal used to end the handler in its first
line: the owner pressed Approve on dev on 2026-12-31 and nothing happened, with
no word about it. And a button that shows nothing for half a minute gets tapped
again, so every tap must be safe to repeat. Run:  python qa/test_limits.py
"""
import asyncio
import inspect
import os
import string
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
# Empty before the import: app.py reads the local .env, and with these two set it
# would open the shared storage account and send the test's log lines to the
# shared telemetry. A value that is already there, even an empty one, wins.
os.environ["AZURE_STORAGE_CONNECTION_STRING"] = ""
os.environ["APPINSIGHTS_INSTRUMENTATIONKEY"] = ""
sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402
from telegram.error import BadRequest  # noqa: E402

ADMIN = 900
PERSON = 7
LANGS = ("en", "ru", "uk", "es", "de", "fr", "pl", "pt")

# Texts of the first screen that six languages still take from English. Listed
# here so that the gap is written down: a new missing key fails the test, and so
# does a key from this list once it is translated (then delete it here).
FIRST_SCREEN_GAPS = {
    "mission_intro", "mission_short_audio", "mission_audio_error",
    "onboarding_start_button", "onboarding_listen_button", "onboarding_started",
}


class _Bot:
    username = "qa_bot"

    def __init__(self):
        self.sent = []       # (chat_id, text, reply_markup), in order
        self.menus = []      # (commands, scope)
        self.unreachable = set()   # chats that blocked the bot or never opened it

    async def send_message(self, chat_id, text, reply_markup=None, **_):
        if chat_id in self.unreachable:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text, reply_markup))

    async def set_my_commands(self, commands, scope=None):
        self.menus.append(([c.command for c in commands], scope))

    async def set_my_description(self, *_, **__):
        pass

    async def set_my_short_description(self, *_, **__):
        pass

    def to(self, chat_id):
        return [(text, markup) for cid, text, markup in self.sent if cid == chat_id]


class _Who:
    def __init__(self, uid, lang="en"):
        self.id = uid
        self.language_code = lang
        self.type = "private"


class _Photo:
    file_id = "qa-file"
    file_size = 200 * 1024


class _Pdf:
    file_id = "qa-pdf"
    file_name = "book.pdf"
    mime_type = "application/pdf"
    file_size = 2000 * 1024     # 2 requests, so the bot asks before it reads


class _Message:
    media_group_id = None
    date = None

    def __init__(self, bot, chat_id, file):
        self._bot, self._chat_id = bot, chat_id
        self.document = file if getattr(file, "file_name", None) else None
        self.photo = [] if self.document else [file]

    async def reply_text(self, text, reply_markup=None, **_):
        await self._bot.send_message(self._chat_id, text, reply_markup)


class _Query:
    def __init__(self, data, chat_id, message_id, too_old):
        self.data = data
        self.edited = []
        self.too_old = too_old      # the tap woke the container up
        self.message = _Who(message_id)
        self.message.message_id = message_id
        self.message.chat = _Who(chat_id)

    async def answer(self, *_, **__):
        if self.too_old:
            raise BadRequest("Query is too old and response timeout expired or query id is invalid")

    async def edit_message_text(self, text, **_):
        self.edited.append(text)


class _Update:
    def __init__(self, bot, uid, lang="en", file=None, data=None, message_id=1, too_old=False):
        self.effective_user = _Who(uid, lang)
        self.effective_chat = _Who(uid, lang)
        self.message = _Message(bot, uid, file) if file else None
        self.edited_message = None
        self.callback_query = _Query(data, uid, message_id, too_old) if data is not None else None


class _Context:
    def __init__(self, bot):
        self.bot = bot
        self.user_data = {}
        self.args = []


class _ForgetfulStore(app._MemoryStore):
    """The table store when Azure refuses a write: it logs the failure and goes
    on, so the caller sees no error."""
    refuses_writes = True

    def set_quota_state(self, *args):
        if not self.refuses_writes:
            super().set_quota_state(*args)


class _World:
    """app.py with an empty store, one admin and a daily limit of 2. Nothing
    leaves the process: the store is in memory, the telemetry is a list, and a
    page that is let through is only written down."""

    def __init__(self, admins=(ADMIN,), mode="admin_stub", limit=2):
        self.new = {
            "user_store": app._MemoryStore(),
            "ADMIN_USER_IDS": {str(a) for a in admins},
            "UNLIMITED_USER_IDS": set(),
            "SUPPORT_PAYMENT_MODE": mode,
            "FREE_DAILY_LIMIT": limit,
            "log_usage": lambda user_id, **fields: self.usage.append(fields),
            "log_growth_event": lambda user_id, **fields: self.growth.append(fields),
            "_process_file_payload": self._read,
        }
        self.bot = _Bot()
        self.usage, self.growth, self.read = [], [], []
        self.taps = 0

    async def _read(self, update, context, **fields):
        self.read.append(fields)

    def __enter__(self):
        self.saved = {name: getattr(app, name) for name in self.new}
        for name, value in self.new.items():
            setattr(app, name, value)
        app._closed_requests.clear()
        app._waiting_requests.clear()
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(app, name, value)

    def use_up_the_day(self, uid=PERSON, leave=0):
        app.user_store.set_quota_state(uid, app._utc_today(), app.FREE_DAILY_LIMIT - leave, 0, "")

    def send(self, uid=PERSON, lang="en", file=None):
        context = _Context(self.bot)
        asyncio.run(app.handle_file(_Update(self.bot, uid, lang, file=file or _Photo()), context))
        return context

    def press(self, handler, data, uid=PERSON, lang="en", context=None, message_id=None, too_old=False):
        """A tap on a button. Each tap is on a message of its own unless
        message_id says that it is the same message again."""
        if message_id is None:
            self.taps += 1
            message_id = 1000 + self.taps
        update = _Update(self.bot, uid, lang, data=data, message_id=message_id, too_old=too_old)
        asyncio.run(handler(update, context or _Context(self.bot)))
        return update.callback_query


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def _fields(text):
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


# --- the texts ---------------------------------------------------------------

def test_every_language_has_every_text_except_the_listed_first_screen_gaps():
    english = set(app.MESSAGES["en"])
    assert set(app.MESSAGES) == set(LANGS), sorted(app.MESSAGES)
    for lang in LANGS:
        missing = english - set(app.MESSAGES[lang])
        expected = set() if lang in ("en", "ru") else FIRST_SCREEN_GAPS
        assert missing == expected, (lang, sorted(missing ^ expected))
        assert not set(app.MESSAGES[lang]) - english, (lang, "a key English does not have")


def test_a_translation_takes_the_same_values_as_the_english_text():
    # A translation with another placeholder raises KeyError when the person is
    # being answered, and they get nothing at all.
    for lang in LANGS:
        for key, text in app.MESSAGES[lang].items():
            assert _fields(text) == _fields(app.MESSAGES["en"][key]), (lang, key)


def test_no_text_about_the_limit_speaks_of_paying_for_something():
    # There is no payment. "Payment simulation" and "support the project" were
    # what a person at the limit used to read.
    for lang in LANGS:
        for key in ("limit_reached", "limit_not_enough", "limit_more_hint", "limit_more_button",
                    "support_payment_pending", "support_request_rejected"):
            text = app.MESSAGES[lang][key].lower()
            for word in ("simul", "имитац", "імітац", "symulac", "donat", "донат", "admin", "админ", "адмін"):
                assert word not in text, (lang, key, word)


# --- the refusal -------------------------------------------------------------

def test_a_refused_page_gets_one_message_in_the_persons_language_with_the_button():
    for lang in LANGS:
        with _World() as w:
            w.use_up_the_day()
            w.send(lang=lang)
            ((text, markup),) = w.bot.to(PERSON)
            said = app.MESSAGES[lang]
            assert text == (said["limit_reached"].format(free_total=2) + "\n\n" + said["limit_more_hint"]), (lang, text)
            assert _buttons(markup) == [(said["limit_more_button"], "sup:pack:coffee1")], lang
            assert w.read == [], "a refused page was read"
            (record,) = w.usage
            assert record["status"] == "failure" and record["reason"] == "quota_exceeded", record


def test_a_page_inside_the_limit_is_read_and_nothing_is_said_about_limits():
    with _World() as w:
        w.send()
        assert len(w.read) == 1 and w.bot.sent == [], (w.read, w.bot.sent)


def test_a_large_file_refused_after_the_question_gets_the_same_message():
    with _World() as w:
        w.use_up_the_day()
        context = w.send(file=_Pdf())
        ((question, _),) = w.bot.to(PERSON)
        assert question == app.MESSAGES["en"]["precost_prompt"].format(cost=2), question
        w.press(app.on_precost_callback, "pre:ok", context=context)
        text, markup = w.bot.to(PERSON)[-1]
        assert text.startswith(app.MESSAGES["en"]["limit_reached"].format(free_total=2)), text
        assert _buttons(markup) == [(app.MESSAGES["en"]["limit_more_button"], "sup:pack:coffee1")]
        assert len(w.bot.to(PERSON)) == 2 and w.read == [], w.bot.sent


def test_a_large_file_with_one_request_left_is_not_told_that_the_day_is_used_up():
    # A 2 MB PDF costs 2. With 1 left it is refused, but a photo would still be
    # read: "used up" here would be false and would stop the person until tomorrow.
    with _World() as w:
        w.use_up_the_day(leave=1)
        context = w.send(lang="ru", file=_Pdf())
        w.press(app.on_precost_callback, "pre:ok", lang="ru", context=context)
        text, markup = w.bot.to(PERSON)[-1]
        said = app.MESSAGES["ru"]
        assert text == said["limit_not_enough"].format(cost=2, left=1) + "\n\n" + said["limit_more_hint"], text
        assert _buttons(markup) == [(said["limit_more_button"], "sup:pack:coffee1")]
        assert w.read == []
        w.send(lang="ru")
        assert len(w.read) == 1, "the photo that still fits was not read"


def test_nobody_is_promised_an_answer_when_no_one_would_get_the_request():
    # No admin: the request has no reader. "instant": the bonus needs no one's
    # yes, so a button would switch the limit off.
    for world in (_World(admins=()), _World(mode="instant")):
        with world as w:
            w.use_up_the_day()
            w.send()
            ((text, markup),) = w.bot.to(PERSON)
            assert text == app.MESSAGES["en"]["limit_reached"].format(free_total=2), text
            assert markup is None


# --- the request and the approval ---------------------------------------------

def test_the_button_puts_the_request_into_the_admins_chat_and_tells_the_person():
    with _World() as w:
        w.use_up_the_day()
        w.press(app.on_support_callback, "sup:pack:coffee1", lang="pl")
        assert w.bot.to(PERSON) == [(app.MESSAGES["pl"]["support_payment_pending"], None)]
        ((alert, markup),) = w.bot.to(ADMIN)
        assert str(PERSON) in alert and "+50" in alert, alert
        assert [data for _, data in _buttons(markup)] == [
            f"supadm:approve:{PERSON}:coffee1:pl", f"supadm:reject:{PERSON}:coffee1:pl"]
        assert app._load_quota(PERSON)["bonus_credits"] == 0, "a bonus before anyone approved"
        assert {"event_type": "support_request_created", "source": "coffee1"} in w.growth, w.growth


def test_the_person_is_not_told_sent_when_the_request_reached_no_admin():
    # The admin has never opened a chat with this bot, so Telegram refuses the message.
    with _World() as w:
        w.use_up_the_day()
        w.bot.unreachable.add(ADMIN)
        w.press(app.on_support_callback, "sup:pack:coffee1", lang="fr")
        assert w.bot.to(PERSON) == [(app.MESSAGES["fr"]["generic_error"], None)], w.bot.sent
        assert not [e for e in w.growth if e["event_type"] == "support_request_created"], w.growth


def test_an_approval_closes_the_request_even_when_the_person_cannot_be_written_to():
    # Otherwise the buttons stay, nothing seems to happen, and each further tap
    # on Approve adds another 50 requests.
    with _World() as w:
        w.use_up_the_day()
        w.bot.unreachable.add(PERSON)
        query = w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:en", uid=ADMIN)
        assert query.edited == [f"Approved: user {PERSON}, pack coffee1."], query.edited
        assert app._load_quota(PERSON)["bonus_credits"] == 50
        query = w.press(app.on_support_admin_callback, f"supadm:reject:{PERSON}:coffee1:en", uid=ADMIN)
        assert query.edited == [f"Rejected: user {PERSON}, pack coffee1."], query.edited


def test_after_the_approval_the_person_is_told_in_their_language_and_the_next_page_is_read():
    with _World() as w:
        w.use_up_the_day()
        query = w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:uk", uid=ADMIN)
        snap = app._load_quota(PERSON)
        assert snap["bonus_credits"] == 50, snap
        (activated, _), (status, _) = w.bot.to(PERSON)
        said = app.MESSAGES["uk"]
        assert activated == said["support_bonus_activated"].format(bonus=50, bonus_until=snap["bonus_until"])
        assert status == said["limits_status"].format(free_left=0, free_total=2, bonus_left=50,
                                                      bonus_until=snap["bonus_until"]), status
        assert query.edited and str(PERSON) in query.edited[0], query.edited
        w.send(lang="uk")
        assert len(w.read) == 1, "the page after the approval was not read"
        assert app._load_quota(PERSON)["bonus_credits"] == 49


def test_a_rejection_tells_the_person_and_gives_nothing():
    with _World() as w:
        w.use_up_the_day()
        w.press(app.on_support_admin_callback, f"supadm:reject:{PERSON}:coffee1:de", uid=ADMIN)
        assert w.bot.to(PERSON) == [(app.MESSAGES["de"]["support_request_rejected"], None)]
        assert app._load_quota(PERSON)["bonus_credits"] == 0


def test_only_the_admin_can_approve():
    with _World() as w:
        w.use_up_the_day()
        w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:en", uid=PERSON)
        assert app._load_quota(PERSON)["bonus_credits"] == 0, "a person approved their own request"


# --- a button pressed while the bot sleeps -------------------------------------

def test_a_tap_that_woke_the_bot_up_is_handled_though_telegram_refuses_the_answer():
    with _World() as w:
        w.use_up_the_day()
        w.press(app.on_support_callback, "sup:pack:coffee1", too_old=True)
        assert w.bot.to(PERSON) == [(app.MESSAGES["en"]["support_payment_pending"], None)], w.bot.sent
        assert len(w.bot.to(ADMIN)) == 1
        query = w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:en",
                        uid=ADMIN, too_old=True)
        assert app._load_quota(PERSON)["bonus_credits"] == 50, "the tap on Approve was lost"
        assert query.edited == [f"Approved: user {PERSON}, pack coffee1."], query.edited
        assert app.MESSAGES["en"]["support_bonus_activated"].split(":")[0] in w.bot.to(PERSON)[1][0]


def test_every_button_handler_survives_a_refused_answer():
    # The same first line stood in all of them.
    taps = [
        (app.on_onboarding_callback, "onb:start", PERSON),
        (app.on_precost_callback, "pre:cancel", PERSON),
        (app.on_support_callback, "sup:custom", PERSON),
        (app.on_support_admin_callback, f"supadm:reject:{PERSON}:coffee1:en", ADMIN),
        (app.on_unlimited_admin_callback, f"unlim:grant:{PERSON}", ADMIN),
        (app.on_setlang_callback, "setlang:auto", PERSON),
        (app.on_language_callback, "lang:en", PERSON),
    ]
    for handler, data, uid in taps:
        with _World() as w:
            query = w.press(handler, data, uid=uid, too_old=True)      # must not raise
            # Each of them goes on to do its work: a message, or its own message edited.
            assert w.bot.sent or query.edited, (handler.__name__, "the tap did nothing")


def test_taps_repeated_while_the_bot_wakes_up_give_the_bonus_once():
    with _World() as w:
        w.use_up_the_day()
        verdict = f"Approved: user {PERSON}, pack coffee1."
        for _ in range(3):
            query = w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:en",
                            uid=ADMIN, message_id=77, too_old=True)
            # A repeat writes the verdict again: if the first edit had failed,
            # the buttons would still be there and the tap would show nothing.
            assert query.edited == [verdict], query.edited
        assert app._load_quota(PERSON)["bonus_credits"] == 50, app._load_quota(PERSON)
        assert len(w.bot.to(PERSON)) == 2, "the person was told about the bonus more than once"


def test_two_requests_are_two_approvals():
    # The guard is one message of the admin, not the admin's whole chat.
    with _World() as w:
        w.use_up_the_day()
        w.use_up_the_day(uid=8)
        w.press(app.on_support_admin_callback, f"supadm:approve:{PERSON}:coffee1:en", uid=ADMIN, message_id=77)
        w.press(app.on_support_admin_callback, "supadm:approve:8:coffee1:en", uid=ADMIN, message_id=78)
        assert app._load_quota(PERSON)["bonus_credits"] == 50 and app._load_quota(8)["bonus_credits"] == 50


def test_approved_is_not_written_over_a_bonus_that_was_not_saved():
    with _World() as w:
        store = app.user_store = _ForgetfulStore()
        store.refuses_writes = False
        w.use_up_the_day()
        store.refuses_writes = True
        data = f"supadm:approve:{PERSON}:coffee1:en"
        query = w.press(app.on_support_admin_callback, data, uid=ADMIN, message_id=77)
        assert query.edited == [], "the request was closed though nothing was saved"
        assert w.bot.to(PERSON) == [], "the person was told about a bonus they do not have"
        ((note, _),) = w.bot.to(ADMIN)
        assert "Not saved" in note, note
        assert not [e for e in w.growth if e["event_type"] == "support_bonus_granted"], w.growth
        # The buttons are still there, and the next tap works.
        store.refuses_writes = False
        query = w.press(app.on_support_admin_callback, data, uid=ADMIN, message_id=77)
        assert query.edited == [f"Approved: user {PERSON}, pack coffee1."], query.edited
        assert app._load_quota(PERSON)["bonus_credits"] == 50


def test_taps_repeated_on_ask_for_more_put_one_request_into_the_admins_chat():
    with _World() as w:
        w.use_up_the_day()
        for _ in range(3):
            w.press(app.on_support_callback, "sup:pack:coffee1", too_old=True)
        assert len(w.bot.to(ADMIN)) == 1, w.bot.to(ADMIN)
        pending = app.MESSAGES["en"]["support_payment_pending"]
        assert [text for text, _ in w.bot.to(PERSON)] == [pending] * 3, "a tap got no answer"
        # Once the admin has answered, the person can ask again the same day.
        w.press(app.on_support_admin_callback, f"supadm:reject:{PERSON}:coffee1:en", uid=ADMIN)
        w.press(app.on_support_callback, "sup:pack:coffee1")
        assert len(w.bot.to(ADMIN)) == 2, w.bot.to(ADMIN)


def test_an_exception_nobody_caught_is_told_to_the_person_and_written_down():
    with _World() as w:
        seen = []

        class _Log:
            def error(self, message):
                seen.append(message)

            def warning(self, message):
                seen.append(message)

        context = _Context(w.bot)
        context.error = RuntimeError("boom")
        saved, app.logger = app.logger, _Log()
        try:
            asyncio.run(app._on_error(_Update(w.bot, PERSON, "uk", data="x"), context))
            assert w.bot.to(PERSON) == [(app.MESSAGES["uk"]["generic_error"], None)], w.bot.sent
            assert seen and "RuntimeError" in seen[0] and "boom" in seen[0], seen
            # No chat to answer in (an error outside an update), or the person
            # cannot be written to: nothing is raised from the last net itself.
            asyncio.run(app._on_error(None, context))
            w.bot.unreachable.add(PERSON)
            asyncio.run(app._on_error(_Update(w.bot, PERSON, data="x"), context))
        finally:
            app.logger = saved
        assert len(w.bot.to(PERSON)) == 1


def test_the_person_is_not_told_error_when_nothing_went_wrong_for_them():
    with _World() as w:

        class _Log:
            def __init__(self):
                self.errors = []

            def error(self, message):
                self.errors.append(message)

            def info(self, message):
                pass

            warning = info

        context = _Context(w.bot)
        saved, app.logger = app.logger, _Log()
        try:
            # A second tap on a choice that the first tap has already saved:
            # Telegram refuses to edit a message into the text it already has.
            context.error = BadRequest("Message is not modified: specified new message content and "
                                       "reply markup are exactly the same")
            asyncio.run(app._on_error(_Update(w.bot, PERSON, data="setlang:auto"), context))
            assert w.bot.sent == [] and app.logger.errors == [], (w.bot.sent, app.logger.errors)
            # The person corrected a message they sent earlier; a handler tripped over it.
            context.error = AttributeError("'NoneType' object has no attribute 'reply_text'")
            edited = _Update(w.bot, PERSON)
            edited.edited_message = object()
            asyncio.run(app._on_error(edited, context))
            assert w.bot.sent == [], w.bot.sent
            assert len(app.logger.errors) == 1, "the exception itself must still be written down"
        finally:
            app.logger = saved


def test_the_last_net_is_installed_and_an_edited_message_is_not_a_new_page():
    # Read from the source of main(): it builds the real application and cannot
    # be run here. Weak, but it fails when either line is deleted.
    source = inspect.getsource(app.main)
    assert "add_error_handler(_on_error)" in source
    assert source.count("MessageHandler(new_message & ") == 2 and "filters.UpdateType.MESSAGE" in source


# --- what is not advertised while there is no way to pay -----------------------

def test_the_first_screen_and_the_command_menu_do_not_offer_a_donation():
    with _World() as w:
        update = _Update(w.bot, PERSON)
        assert [data for _, data in _buttons(app.build_onboarding_keyboard(update))] == ["onb:start", "onb:listen"]

        class _Application:
            bot = w.bot

        async def start_up():
            await app._post_init(_Application())
            await asyncio.sleep(0)      # lets the background description task finish

        asyncio.run(start_up())
        (public, scope), (admin, admin_scope) = w.bot.menus
        assert scope is None and admin_scope is not None
        assert "donate" not in public and "donate" not in admin, (public, admin)
        assert {"start", "help", "limits", "language", "feedback"} <= set(public), public


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All limit tests passed.")
