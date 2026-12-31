"""A person who runs out of free requests is told so in their language and can
ask the author for more with one button.

Why this test exists: the old message sent people to "support the project", and
behind it were packs with no price and the words "payment simulation". It also
existed only in English and Russian, so a Ukrainian or Polish screen reader read
it in English. The limit is the only thing between the bot and its bill, so it
stays; what a refused person hears has to be true and has to lead somewhere.

The whole path is driven here with Telegram, the store and the telemetry
replaced: refusal -> button -> request in the admin's chat -> approval -> the
next page is read. Run:  python qa/test_limits.py
"""
import asyncio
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
    def __init__(self, data):
        self.data = data
        self.edited = []

    async def answer(self):
        pass

    async def edit_message_text(self, text, **_):
        self.edited.append(text)


class _Update:
    def __init__(self, bot, uid, lang="en", file=None, data=None):
        self.effective_user = _Who(uid, lang)
        self.effective_chat = _Who(uid, lang)
        self.message = _Message(bot, uid, file) if file else None
        self.callback_query = _Query(data) if data is not None else None


class _Context:
    def __init__(self, bot):
        self.bot = bot
        self.user_data = {}
        self.args = []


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

    async def _read(self, update, context, **fields):
        self.read.append(fields)

    def __enter__(self):
        self.saved = {name: getattr(app, name) for name in self.new}
        for name, value in self.new.items():
            setattr(app, name, value)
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

    def press(self, handler, data, uid=PERSON, lang="en", context=None):
        update = _Update(self.bot, uid, lang, data=data)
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
