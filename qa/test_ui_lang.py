"""The interface language: taken from Telegram, chosen with /interface, kept.

Why this test exists: the bot is used by ear. A button in a language the person
does not speak is a button they cannot use, and until /interface the only way to
change it was to change the language of the whole Telegram client. The choice
has to survive the container (it is replaced after every idle spell), has to be
heard also in the messages that go out on their own (the automatic approval, the
admin's answer), and a guess from Telegram must never turn into a choice.

Offline, on the fakes of qa/test_limits.py. Run:  python qa/test_ui_lang.py
"""
import asyncio
import base64
import inspect
import time

import requests
from azure.core.pipeline.transport import RequestsTransport
from azure.data.tables import TableServiceClient

from test_limits import (ADMIN, LANGS, PERSON, _Bot, _Context, _Message, _Photo, _Update, _World,
                         _buttons, app, ResourceNotFoundError, BadRequest)


def _arrive(w, uid=PERSON, lang="en", update=None):
    """One update passes the step that runs ahead of every handler, and the
    menu it may have started to set is given its turn."""
    async def go():
        arrived = update or _Update(w.bot, uid, lang)
        await app._before_update(arrived, _Context(w.bot))
        await asyncio.sleep(0)
        return arrived

    return asyncio.run(go())


def _choose(w, code, uid=PERSON, lang="en", message_id=None):
    return w.press(app.on_interface_callback, f"uilang:{code}", uid=uid, lang=lang, message_id=message_id)


def _row(uid=PERSON):
    return app.user_store.get_user(uid)


def _heard(w, uid=PERSON, lang="en"):
    """A text of the bot as this person would hear it now."""
    return app.t(_Update(w.bot, uid, lang), "onboarding_started")


def _said(lang):
    return app.MESSAGES[lang]["onboarding_started"]


def _keyboard(w, uid=PERSON, lang="en"):
    update = _Update(w.bot, uid, lang, file=_Photo())
    update.effective_message = update.message
    asyncio.run(app.interface_command(update, _Context(w.bot)))
    text, markup = w.bot.to(uid)[-1]
    return text, markup


def _start_bot(w):
    class _Application:
        bot = w.bot

    async def start_up():
        await app._post_init(_Application())
        await asyncio.sleep(0)

    asyncio.run(start_up())


class _Table:
    """Azure Table Storage as a dict: rows merge, as the real default mode does."""

    def __init__(self):
        self.rows, self.writes, self.reads, self.options = {}, [], [], []

    def get_entity(self, partition, row_key, **options):
        self.reads.append(options)
        if (partition, row_key) not in self.rows:
            raise ResourceNotFoundError("no such row")
        return dict(self.rows[(partition, row_key)])

    def upsert_entity(self, entity, **options):
        self.options.append(options)
        self.writes.append(dict(entity))
        self.rows.setdefault((entity["PartitionKey"], entity["RowKey"]), {}).update(entity)


def _container(table):
    store = object.__new__(app._TableStore)        # without the connection that __init__ opens
    store._client = table
    return store


class _Deaf(app._MemoryStore):
    """A store that stops answering (deaf) or loses writes of the choice (dumb),
    without an error either way, the way _TableStore does."""
    deaf = False
    dumb = False
    reads = 0

    def get_user(self, user_id):
        self.reads += 1
        self.last_read_ok = not self.deaf
        return {} if self.deaf else super().get_user(user_id)

    def set_ui_lang(self, user_id, code):
        if not self.dumb:
            super().set_ui_lang(user_id, code)


# --- which language ------------------------------------------------------------

def test_the_choice_comes_first_then_telegram_then_english():
    assert app._pick_ui_lang("pl", "de") == "pl"
    assert app._pick_ui_lang("", "de") == "de"
    assert app._pick_ui_lang(None, "PT-br") == "pt"
    assert app._pick_ui_lang("xx", "de") == "de", "a choice with no texts must fall through"
    assert app._pick_ui_lang("", "ka") == "en"
    assert app._pick_ui_lang(None, None) == "en"
    assert app._stored_ui_lang({}, "uk") == "uk"
    assert app._stored_ui_lang({}, "xx") == "en"
    assert app._stored_ui_lang({"tg_lang": "fr"}, "uk") == "fr"
    assert app._stored_ui_lang({"ui_lang": "es", "tg_lang": "fr"}, "uk") == "es"


def test_following_telegram_never_writes_a_choice():
    # Each step is a fresh person in a fresh process: nothing is remembered from
    # the step before.
    for lang, heard in (("de", "de"), ("fr", "fr"), ("ka", "en"), (None, "en")):
        with _World() as w:
            _arrive(w, lang=lang)
            assert _heard(w, lang=lang) == _said(heard), lang
            assert not _row().get("ui_lang"), (lang, _row())
            assert w.bot.menus == [] and w.bot.deleted == [], "a menu of its own for someone who chose nothing"


def test_only_two_letters_count_as_a_telegram_language():
    for junk in ("", None, "1x", "e", "12", "-"):
        assert app._tg_code(junk) == "", junk
    assert app._tg_code("EN-us") == "en"


def test_a_choice_made_in_one_container_is_heard_in_another():
    table = _Table()
    with _World() as w:
        app.user_store = _container(table)
        _arrive(w, lang="de")
        _choose(w, "uk", lang="de")
        w.restart()
        app.user_store = _container(table)
        assert _heard(w, lang="de") == _said("de"), "nothing is known before the update is noted"
        _arrive(w, lang="de")
        assert _heard(w, lang="de") == _said("uk")
        row = _row()
        assert row["ui_lang"] == "uk" and row["tg_lang"] == "de" and row["menu_sig"], row


def test_the_telegram_language_is_written_when_it_changes_and_not_on_every_update():
    table = _Table()
    with _World() as w:
        app.user_store = _container(table)
        for _ in range(3):
            _arrive(w, lang="pl")
        assert [e.get("tg_lang") for e in table.writes] == ["pl"], table.writes
        _arrive(w, lang=None)                      # a client that names none erases nothing
        assert len(table.writes) == 1, table.writes
        _arrive(w, lang="es")
        assert [e.get("tg_lang") for e in table.writes] == ["pl", "es"], table.writes


def test_automatic_clears_the_choice_and_deletes_the_menu_of_the_chat():
    with _World() as w:
        _arrive(w, lang="de")
        _choose(w, "uk", lang="de")
        query = _choose(w, "auto", lang="de")
        assert _row()["ui_lang"] == "" and _row()["menu_sig"] == "", _row()
        assert [s.chat_id for s in w.bot.deleted] == [PERSON], w.bot.deleted
        german = app.MESSAGES["de"]
        assert query.edited == [german["interface_auto_set"].format(lang=german["lang_name"])], query.edited
        assert _heard(w, lang="de") == _said("de")
        _arrive(w, lang="fr")
        assert _heard(w, lang="fr") == _said("fr"), "the interface does not follow Telegram again"
        assert {"event_type": "ui_lang_set", "source": "auto"} in w.growth, w.growth


def test_the_choice_is_confirmed_in_the_chosen_language():
    with _World() as w:
        query = _choose(w, "pl", lang="de")
        polish = app.MESSAGES["pl"]
        assert query.edited == [polish["interface_set"].format(lang=polish["lang_name"])], query.edited
        assert _heard(w, lang="de") == _said("pl")
        assert {"event_type": "ui_lang_set", "source": "pl"} in w.growth, w.growth
        assert _choose(w, "xx").edited == [] and _row()["ui_lang"] == "pl", "made-up button data"


# --- messages without the person's update ---------------------------------------

def test_the_automatic_approval_speaks_the_stored_language():
    for stored, given, heard in (({"ui_lang": "uk", "tg_lang": "de"}, "fr", "uk"),
                                 ({"tg_lang": "es"}, "fr", "es"),
                                 ({}, "fr", "fr")):
        with _World() as w:
            w.use_up_the_day()
            w.ask(lang="fr")
            app.user_store._d[PERSON].update(stored)      # chosen after the timer was started
            w.wait(11)
            assert _timer_settles(w, given) is True
            text = w.bot.to(PERSON)[-1][0]
            assert text.startswith(app.MESSAGES[heard]["support_bonus_activated"].split("{")[0]), (stored, text)


def _timer_settles(w, lang):
    return asyncio.run(app._settle_due_request(w.bot, PERSON, lang, stored_lang=True))


def test_the_timer_of_a_request_asks_the_row_for_the_language():
    class _NoWait:
        async def sleep(self, seconds):
            pass

        def __getattr__(self, name):
            return getattr(asyncio, name)

    with _World() as w:
        w.use_up_the_day()
        w.ask(lang="fr")
        app.user_store.set_ui_lang(PERSON, "de")
        w.wait(11)

        async def fire():
            app._start_auto_approval(w.bot, PERSON, "fr")
            await asyncio.gather(*app._auto_approval_tasks)

        saved, app.asyncio = app.asyncio, _NoWait()
        try:
            asyncio.run(fire())
        finally:
            app.asyncio = saved
        text = w.bot.to(PERSON)[-1][0]
        assert text.startswith(app.MESSAGES["de"]["support_bonus_activated"].split("{")[0]), text


def test_a_bonus_that_arrives_with_an_update_speaks_the_language_of_that_update():
    # The write of tg_lang was lost: the row still says German.
    with _World() as w:
        app.user_store.set_tg_lang(PERSON, "de")
        app.user_store.set_tg_lang = lambda *_: None
        w.use_up_the_day()
        w.ask(lang="fr")
        w.wait(11)
        before = len(w.bot.to(PERSON))
        update = _Update(w.bot, PERSON, "fr", file=_Photo())
        _arrive(w, update=update)
        asyncio.run(app.limits_command(update, _Context(w.bot)))
        bonus, limits = [text for text, _ in w.bot.to(PERSON)[before:]]
        french = app.MESSAGES["fr"]
        assert bonus.startswith(french["support_bonus_activated"].split("{")[0]), bonus
        assert limits.startswith(french["limits_status"].split("{")[0]), limits


def test_the_admins_answer_speaks_the_stored_language():
    for verdict, key in (("approve", "support_bonus_activated"), ("reject", "support_request_rejected")):
        for stored, heard in (({"ui_lang": "uk", "tg_lang": "de"}, "uk"), ({"tg_lang": "es"}, "es"), ({}, "pl")):
            with _World() as w:
                w.use_up_the_day()
                request = w.ask(lang="pl")                # the button's data says "pl"
                app.user_store._d[PERSON].update(stored)
                before = len(w.bot.to(PERSON))
                w.answer(verdict, request)
                text = w.bot.to(PERSON)[before][0]
                assert text.startswith(app.MESSAGES[heard][key].split("{")[0]), (verdict, stored, text)


# --- the command menus ----------------------------------------------------------

def test_the_default_menu_and_one_menu_per_language_are_registered():
    with _World(admins=()) as w:
        _start_bot(w)
        by_language = {language: commands for commands, scope, language in w.bot.menu_calls if scope is None}
        assert set(by_language) == {None, *LANGS}, sorted(map(str, by_language))
        for language, commands in by_language.items():
            names = [c.command for c in commands]
            assert names == ["help", "language", "interface", "feedback"], (language, names)
            said = app.MESSAGES[language or "en"]
            assert [c.description for c in commands] == [said[f"cmd_{n}"] for n in names], language


def test_the_menu_fits_the_window_it_opens_in():
    # Telegram on Android opens the menu about four rows high and gives a name
    # that does not fit a second row. On 2026-12-31 the owner's phone showed ten
    # rows, one of them wrapped ("Idioma do áudio (ou detecção automática)", 40
    # characters), and the list had to be dragged up to be seen whole. 25 leaves
    # room for a larger font: people with low vision set one.
    for language in LANGS:
        commands = app._public_commands(language)
        assert len(commands) <= 4, (language, [c.command for c in commands])
        names = [c.description for c in commands]
        assert len(set(names)) == len(names), (language, names)
        for name in names:
            assert len(name) <= 25, (language, name, len(name))
            assert not set(name) & set("/()"), (language, name)
    # Every text that names a command is used: one left behind by a command
    # that went out of the menu would be translated eight times for nobody.
    for language in LANGS:
        left = {k for k in app.MESSAGES[language] if k.startswith("cmd_")}
        assert left == {f"cmd_{n}" for n in app.MENU_COMMANDS}, (language, sorted(left))


ADMIN_COMMANDS = ("unlimited", "feedback_recent", "feedback_stats", "feedback_digest")


def test_what_left_the_menu_still_answers_and_is_named_somewhere():
    wired = inspect.getsource(app.main)
    admins = ADMIN_COMMANDS
    for name in ("start", "limits", "donate", *admins, *app.MENU_COMMANDS):
        assert f'CommandHandler("{name}",' in wired, name
    for name in admins:
        assert f"/{name}" in app.ADMIN_HELP, name
    # /limits: on the first screen, which is seen once, and in /help, which is
    # in the menu. Not in the text that follows every page.
    for language in LANGS:
        for handler in (app.start, app.help_command):
            with _World() as w:
                update = _Update(w.bot, PERSON, language, file=_Photo())
                asyncio.run(handler(update, _Context(w.bot)))
                (text, _), = w.bot.to(PERSON)
                assert "/limits" in text, (language, handler.__name__, text)
        assert "/limits" not in app.MESSAGES[language]["help"], language


def test_help_names_the_admins_commands_to_an_admin_in_their_own_chat_only():
    with _World() as w:
        for uid, chat, named in ((ADMIN, "private", True), (PERSON, "private", False),
                                 (ADMIN, "group", False), (ADMIN, "supergroup", False)):
            update = _Update(w.bot, uid, "uk", file=_Photo())
            update.effective_chat.type = chat
            asyncio.run(app.help_command(update, _Context(w.bot)))
            text = w.bot.to(uid)[-1][0]
            assert text.startswith(app.MESSAGES["uk"]["help"]), text
            for name in ADMIN_COMMANDS:
                assert (f"/{name}" in text) is named, (uid, chat, name, text)


def test_one_refused_menu_does_not_stop_the_others():
    with _World(admins=()) as w:
        real = w.bot.set_my_commands

        async def refusing(commands, scope=None, language_code=None):
            if language_code == "ru":
                raise RuntimeError("flood control")
            await real(commands, scope=scope, language_code=language_code)

        w.bot.set_my_commands = refusing
        _start_bot(w)
        assert [lang for _, _, lang in w.bot.menu_calls] == [None] + [c for c in app.MESSAGES if c != "ru"]


def test_an_admin_who_chose_a_language_has_the_menu_everybody_has_in_it():
    with _World() as w:
        app.user_store.set_ui_lang(ADMIN, "ru")
        _start_bot(w)
        (commands, scope, _), = [c for c in w.bot.menu_calls if c[1] is not None]
        assert scope.chat_id == ADMIN and w.bot.deleted == []
        assert [c.command for c in commands] == list(app.MENU_COMMANDS)
        assert [c.description for c in commands] == [c.description for c in app._public_commands("ru")]
        assert _row(ADMIN)["menu_sig"] == app._menu_signature(commands), _row(ADMIN)
        _choose(w, "de", uid=ADMIN, lang="fr")
        commands, scope, _ = w.bot.menu_calls[-1]
        assert scope.chat_id == ADMIN and w.bot.deleted == []
        assert [c.description for c in commands] == [c.description for c in app._public_commands("de")]
        _choose(w, "auto", uid=ADMIN, lang="fr")
        assert [scope.chat_id for scope in w.bot.deleted] == [ADMIN], "the chat kept a menu of its own"
        assert _row(ADMIN)["menu_sig"] == ""


def test_the_menu_an_older_release_gave_an_admins_chat_is_taken_away_at_start():
    # Until 2026-12-31 an admin's chat had its own menu with the admin's
    # commands. The release before /interface stored no signature of it (prod),
    # the first one with /interface did (dev): neither may keep it. A chat's
    # menu wins over the menu of the language, so it would stay for good.
    for stored in ({}, {"menu_sig": "ten-rows"}, {"menu_sig": "ten-rows", "tg_lang": "pt"}):
        with _World() as w:
            if stored.get("menu_sig"):
                app.user_store.set_menu_sig(ADMIN, stored["menu_sig"])
            if stored.get("tg_lang"):
                app.user_store.set_tg_lang(ADMIN, stored["tg_lang"])
            _start_bot(w)
            assert [c for c in w.bot.menu_calls if c[1] is not None] == [], stored
            assert [scope.chat_id for scope in w.bot.deleted] == [ADMIN], stored
            assert _row(ADMIN).get("menu_sig", "") == "", (stored, _row(ADMIN))
            before = len(w.bot.menus), len(w.bot.deleted)
            _arrive(w, uid=ADMIN, lang="pt")
            assert (len(w.bot.menus), len(w.bot.deleted)) == before, "the next update touched the menu again"


def test_an_admins_menu_is_left_alone_when_the_store_does_not_answer_at_start():
    with _World() as w:
        app.user_store = _Deaf()
        app.user_store.deaf = True
        _start_bot(w)
        assert [c for c in w.bot.menu_calls if c[1] is not None] == []
        assert w.bot.deleted == [], "a chosen language would have lost its menu"


def test_a_choice_sets_the_menu_of_the_chat_in_that_language():
    with _World() as w:
        _choose(w, "es")
        (commands, scope, language), = w.bot.menu_calls
        assert scope.chat_id == PERSON and language is None
        assert [c.description for c in commands][0] == app.MESSAGES["es"]["cmd_help"]
        assert [c.command for c in commands] == list(app.MENU_COMMANDS)
        assert _row()["menu_sig"] == app._menu_signature(commands)


def test_a_stale_menu_is_set_again_and_a_current_one_is_not():
    with _World() as w:
        _choose(w, "es")
        _arrive(w)
        assert len(w.bot.menus) == 1, "the menu that is already there was set again"
        app.user_store.set_menu_sig(PERSON, "last-release")
        _arrive(w)
        assert len(w.bot.menus) == 2 and _row()["menu_sig"] != "last-release"
        _arrive(w)
        assert len(w.bot.menus) == 2


def test_a_menu_that_telegram_refused_is_tried_again_with_the_next_update():
    for code, method in (("es", "set_my_commands"), ("auto", "delete_my_commands")):
        with _World() as w:
            _choose(w, "uk")
            real = getattr(w.bot, method)

            async def refusing(*_, **__):
                raise RuntimeError("flood control")

            setattr(w.bot, method, refusing)
            before = _row()["menu_sig"]
            _choose(w, code)
            assert _row()["menu_sig"] == before, "a refused menu was recorded as set"
            setattr(w.bot, method, real)
            _arrive(w)
            assert _row()["menu_sig"] != before, code
            assert (len(w.bot.deleted) == 1) is (code == "auto"), w.bot.deleted


# --- a store that does not answer -----------------------------------------------

def test_a_silent_store_gets_no_write_and_the_language_is_what_is_known():
    with _World() as w:
        store = app.user_store = _Deaf()
        store.deaf = True
        _arrive(w, lang="de")
        assert store._d == {} and _heard(w, lang="de") == _said("de")
        store.deaf = False
        _choose(w, "uk", lang="de")
        _arrive(w, lang="de")
        store.deaf = True
        before = dict(store._d[PERSON])
        _arrive(w, lang="fr")
        assert store._d[PERSON] == before, "written on a read that failed"
        assert _heard(w, lang="fr") == _said("uk"), "the choice learned earlier was forgotten"


def test_a_choice_that_was_not_saved_or_checked_is_not_confirmed():
    for fault in ("dumb", "deaf"):
        with _World() as w:
            store = app.user_store = _Deaf()
            _arrive(w, lang="de")
            setattr(store, fault, True)
            query = _choose(w, "uk", lang="de")
            assert query.edited == [] and w.bot.to(PERSON) == [(app.MESSAGES["de"]["generic_error"], None)], fault
            assert w.bot.menus == [] and w.bot.deleted == [] and w.growth == [], fault
            assert _heard(w, lang="de") == _said("de"), fault


def test_automatic_is_not_confirmed_when_it_was_not_saved_or_checked():
    # An empty row, which a failed read also is, looks just like "no choice".
    for fault in ("dumb", "deaf"):
        with _World() as w:
            store = app.user_store = _Deaf()
            _choose(w, "uk", lang="de")
            menus, growth = len(w.bot.menus), len(w.growth)
            setattr(store, fault, True)
            query = _choose(w, "auto", lang="de")
            assert query.edited == [] and w.bot.to(PERSON) == [(app.MESSAGES["uk"]["generic_error"], None)], fault
            assert len(w.bot.menus) == menus and w.bot.deleted == [] and len(w.growth) == growth, fault
            assert _heard(w, lang="de") == _said("uk"), fault


def test_the_step_before_the_handlers_never_stops_an_update():
    class _Broken(app._MemoryStore):
        def get_user(self, user_id):
            raise RuntimeError("boom")

    with _World() as w:
        app.user_store = _Broken()
        _arrive(w, lang="de")                                  # must not raise
        assert _heard(w, lang="de") == _said("de")


def test_a_duplicate_update_is_dropped_before_the_store_is_read():
    with _World() as w:
        store = app.user_store = _Deaf()
        update = _Update(w.bot, PERSON)
        update.update_id = 424242
        app._seen_update_set.discard(424242)
        _arrive(w, update=update)
        assert store.reads == 1
        try:
            _arrive(w, update=update)
        except app.ApplicationHandlerStop:
            pass
        else:
            raise AssertionError("the duplicate went on to the handlers")
        assert store.reads == 1


# --- the keyboard and its buttons -----------------------------------------------

def _is_picture(char):
    code = ord(char)
    return 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF or code == 0xFE0F


def test_every_language_is_offered_by_its_own_name_without_flags_and_the_current_one_is_marked():
    with _World() as w:
        _arrive(w, lang="pl")          # following Telegram: Polish is followed, not chosen
        for chosen in (None, "uk"):
            if chosen:
                _choose(w, chosen)
            text, markup = _keyboard(w, lang="pl")
            shown = chosen or "pl"
            said = app.MESSAGES[shown]
            assert text == said["interface_menu"], chosen
            assert all(len(row) == 1 for row in markup.inline_keyboard)
            buttons = _buttons(markup)
            assert [d for _, d in buttons] == ["uilang:auto"] + [f"uilang:{c}" for c in app.MESSAGES]
            names = [said["interface_auto_button"]] + [app.MESSAGES[c]["lang_name"] for c in app.MESSAGES]
            current = f"uilang:{chosen or 'auto'}"
            for (label, data), name in zip(buttons, names):
                assert label == (said["interface_current"].format(lang=name) if data == current else name), label
                assert not any(_is_picture(char) for char in label), label


def test_a_repeated_tap_says_nothing_twice():
    with _World() as w:
        _choose(w, "fr", message_id=55)
        update = _Update(w.bot, PERSON, data="uilang:fr", message_id=55)

        async def not_modified(*_, **__):
            raise BadRequest("Message is not modified: specified new message content and reply "
                             "markup are exactly the same")

        update.callback_query.edit_message_text = not_modified
        asyncio.run(app.on_interface_callback(update, _Context(w.bot)))       # must not raise
        assert w.bot.sent == [], w.bot.sent


def test_a_menu_that_cannot_be_edited_is_answered_with_a_new_message_and_never_raises():
    with _World() as w:
        update = _Update(w.bot, PERSON, data="uilang:fr", too_old=True)

        async def gone(*_, **__):
            raise BadRequest("Message to edit not found")

        update.callback_query.edit_message_text = gone
        asyncio.run(app.on_interface_callback(update, _Context(w.bot)))
        french = app.MESSAGES["fr"]
        assert w.bot.to(PERSON) == [(french["interface_set"].format(lang=french["lang_name"]), None)]
        w.bot.unreachable.add(PERSON)
        asyncio.run(app.on_interface_callback(update, _Context(w.bot)))       # must not raise


# --- the mission read aloud -----------------------------------------------------

def _listen(lang):
    """(text, voice) that "Listen to mission" sends to the synthesizer."""
    spoken = []

    def synthesize(text, locale2, out_path):
        spoken.append((text, locale2))
        with open(out_path, "wb") as out:
            out.write(b"qa")

    async def send_voice(**_):
        pass

    w = _World()
    w.new["synthesize_to_file"] = synthesize
    w.new["_audio_seconds"] = lambda result: 1
    with w:
        w.bot.send_voice = send_voice
        w.press(app.on_onboarding_callback, "onb:listen", lang=lang)
    (said,) = spoken
    return said


def test_the_mission_is_read_by_the_voice_of_its_own_language():
    english = app.MESSAGES["en"]["mission_short_audio"]
    for lang in LANGS:
        own = app.MESSAGES[lang]["mission_short_audio"]
        assert lang == "en" or own != english, (lang, "English words for a voice of another language")
        assert _listen(lang) == (own, lang), lang


def test_a_language_without_its_own_mission_is_read_in_english_by_the_english_voice():
    saved = app.MESSAGES["pl"].pop("mission_short_audio")
    try:
        assert _listen("pl") == (app.MESSAGES["en"]["mission_short_audio"], "en")
    finally:
        app.MESSAGES["pl"]["mission_short_audio"] = saved


def test_the_step_the_command_and_the_buttons_are_installed():
    # Read from the source of main(), which cannot be run here. Weak, but it
    # fails when a line is deleted or a second handler appears in group -1.
    source = inspect.getsource(app.main)
    assert source.count("add_handler(TypeHandler(") == 1 and "TypeHandler(Update, _before_update), group=-1)" in source
    assert 'CommandHandler("interface", interface_command)' in source
    assert 'CallbackQueryHandler(on_interface_callback, pattern=r"^uilang:")' in source


# --- the language of the update in hand ------------------------------------------

def test_a_failed_read_does_not_answer_in_the_telegram_language_of_before():
    with _World() as w:
        store = app.user_store = _Deaf()
        _arrive(w, lang="de")
        store.deaf = True
        _arrive(w, lang="fr")                  # Telegram switched, the store is silent
        assert _heard(w, lang="fr") == _said("fr")


def test_a_client_that_names_no_language_gets_one_language_in_every_message():
    with _World() as w:
        app.user_store.set_tg_lang(PERSON, "pl")
        w.use_up_the_day()
        w.ask(lang=None)
        w.wait(11)
        before = len(w.bot.to(PERSON))
        update = _Update(w.bot, PERSON, None, file=_Photo())
        _arrive(w, update=update)
        asyncio.run(app.limits_command(update, _Context(w.bot)))     # the bonus, then the limits
        bonus, limits = [text for text, _ in w.bot.to(PERSON)[before:]]
        polish = app.MESSAGES["pl"]
        assert bonus.startswith(polish["support_bonus_activated"].split("{")[0]), bonus
        assert limits.startswith(polish["limits_status"].split("{")[0]), limits
        query = _choose(w, "auto", lang=None)
        assert query.edited == [polish["interface_auto_set"].format(lang=polish["lang_name"])], query.edited


def test_feedback_is_saved_with_the_chosen_language():
    with _World() as w:
        _choose(w, "uk", lang="de")
        w.restart()
        update = _Update(w.bot, PERSON, "de", file=_Photo())
        _arrive(w, update=update)
        update.effective_user.username = "qa"
        asyncio.run(app._save_feedback(update, _Context(w.bot), "qa"))
        assert app.user_store.list_recent_feedback()[0]["ui_lang"] == "uk"


# --- the hint about /interface --------------------------------------------------

def test_start_and_help_name_the_command_and_the_text_after_a_page_does_not():
    for lang in LANGS:
        for handler in (app.start, app.help_command):
            with _World() as w:
                update = _Update(w.bot, PERSON, lang, file=_Photo())
                asyncio.run(handler(update, _Context(w.bot)))
                (text, _), = w.bot.to(PERSON)
                assert text.endswith("\n\n" + app.MESSAGES[lang]["interface_hint"]), (handler.__name__, text)
                assert "/interface" in text
        assert "/interface" not in app.MESSAGES[lang]["help"], lang
    with _World() as w:
        w.press(app.on_onboarding_callback, "onb:start")
        assert w.bot.sent and not any("/interface" in text for _, text, _ in w.bot.sent)


def test_nothing_said_about_a_page_names_the_command():
    # A page that is read and a page with no text on it, through the real path:
    # what follows either is heard after every page.
    for found in ("Hello page", ""):
        said, voices = [], []

        def extract_text(path, file_type, hint):
            return app.OcrResult(found, 1, "en", 1.0, 1.0, None, False)

        def synthesize(text, locale2, out_path, segments):
            with open(out_path, "wb") as out:
                out.write(b"qa")
            return _Result(), "free"

        class _Result:
            reason = app.ResultReason.SynthesizingAudioCompleted

        class _File:
            async def download_to_drive(self, path):
                with open(path, "wb") as out:
                    out.write(b"qa")

        class _Status:
            message_id = 1

            async def edit_text(self, text, **_):
                said.append(text)

            async def delete(self):
                pass

        async def send_message(chat_id, text, reply_markup=None, **_):
            said.append(text)
            return _Status()

        async def send_voice(**_):
            voices.append(1)

        async def get_file(file_id):
            return _File()

        w = _World()
        w.new["_process_file_payload"] = app._process_file_payload      # the real one
        w.new["extract_text"] = extract_text
        w.new["synthesize_with_tier"] = synthesize
        w.new["_audio_seconds"] = lambda result: 1
        with w:
            w.bot.send_message, w.bot.send_voice, w.bot.get_file = send_message, send_voice, get_file
            w.send()
        assert app.MESSAGES["en"]["help"] in said and len(voices) == (1 if found else 0), (found, said)
        assert not [text for text in said if "/interface" in text], said


# --- the limit on the read that everything waits for ----------------------------

def test_the_reads_ahead_of_the_handlers_are_limited_and_the_others_are_not():
    limits = app.QUICK_CALL_LIMITS
    assert limits == {"connection_timeout": 3, "read_timeout": 5, "retry_total": 1,
                      "retry_connect": 1, "retry_read": 1, "retry_status": 0}
    table = _Table()
    with _World() as w:
        app.user_store = _container(table)
        _arrive(w)
        assert table.reads == [limits], table.reads
        del table.reads[:]
        _start_bot(w)
        assert table.reads == [limits], table.reads
        del table.reads[:]
        app._load_quota(PERSON)
        w.settle()
        assert table.reads and all(options == {} for options in table.reads), table.reads

        def no_answer(*_, **__):
            raise RuntimeError("timeout")

        table.get_entity = no_answer
        assert app.user_store.get_user_quick(PERSON) == {} and app.user_store.last_read_ok is False


def test_the_writes_of_the_language_and_the_menu_are_limited_and_the_others_are_not():
    table = _Table()
    store = _container(table)
    limits = app.QUICK_CALL_LIMITS
    store.set_ui_lang(PERSON, "uk")
    store.set_tg_lang(PERSON, "pl")
    store.set_menu_sig(PERSON, "abc")
    assert table.options == [limits] * 3, table.options
    del table.options[:]
    store.set_quota_state(PERSON, "2027-01-01", 1, 50, "2027-02-01")
    store.set_request(PERSON, "coffee1", 1, True, "")
    store.set_auto_approved(PERSON, 1)
    store.set_unlimited(PERSON, True)
    store.set_default_lang(PERSON, "de")
    store.add_recent_lang(PERSON, "de")
    store.set_awaiting_feedback(PERSON, True)
    assert table.options == [{}] * 7 and all(options == {} for options in table.reads), table.options


def test_the_read_back_of_a_choice_is_limited():
    table = _Table()
    with _World() as w:
        app.user_store = _container(table)
        _choose(w, "uk")
        assert table.reads and table.reads[0] == app.QUICK_CALL_LIMITS, table.reads


def test_the_installed_library_obeys_the_limits():
    # The tests above show that the options are passed; azure-core is not pinned,
    # and an option it stops knowing is dropped without a word. So the real
    # client, with a network that only fails. The default path is left out: its
    # retries sleep for seconds.
    slept = []

    class _Transport(RequestsTransport):
        def sleep(self, duration):
            slept.append(duration)

    class _Session:
        def __init__(self, error):
            self.error, self.calls = error, []

        def request(self, method, url, **kwargs):
            self.calls.append((method, kwargs.get("timeout")))
            raise self.error("qa: no answer")

        def close(self):
            pass

    key = base64.b64encode(b"qa" * 16).decode()
    connection = f"DefaultEndpointsProtocol=https;AccountName=qa;AccountKey={key};EndpointSuffix=core.windows.net"
    for error in (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout):
        for call, attempts in ((lambda store: store.get_user_quick(PERSON), ["GET", "GET"]),
                               (lambda store: store.set_tg_lang(PERSON, "pl"), ["PATCH"])):
            session = _Session(error)
            service = TableServiceClient.from_connection_string(connection,
                                                                transport=_Transport(session=session))
            store = _container(service.get_table_client("users"))
            saved, app.logger = app.logger, _Quiet()
            try:
                call(store)
            finally:
                app.logger = saved
            assert session.calls == [(method, (3, 5)) for method in attempts], (error.__name__, session.calls)
            assert not [s for s in slept if s], slept


# --- one storage error, and a slow read -----------------------------------------

def test_a_read_that_failed_at_once_is_made_once_more():
    class _Once(_Deaf):
        fail = 0

        def get_user(self, user_id):
            self.reads += 1
            self.last_read_ok = self.fail <= 0
            self.fail -= 1
            return app._MemoryStore.get_user(self, user_id) if self.last_read_ok else {}

    with _World() as w:
        store = app.user_store = _Once()
        store.set_ui_lang(PERSON, "uk")
        store.fail = 1
        _arrive(w, lang="pl")
        assert store.reads == 2 and _heard(w, lang="pl") == _said("uk"), store.reads
        _, markup = _keyboard(w, lang="pl")
        marked = app.MESSAGES["uk"]["interface_current"].format(lang=app.MESSAGES["uk"]["lang_name"])
        assert [(label, data) for label, data in _buttons(markup) if label == marked] == [(marked, "uilang:uk")]
        w.restart()
        store.reads, store.fail = 0, 2
        _arrive(w, lang="pl")
        assert store.reads == 2, "asked a third time"


class _Clock:
    """app's `time`, with a monotonic() that only the test moves. The real module
    is left alone: asyncio reads it."""
    now = 1000.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _Quiet:
    """A logger that keeps the warnings and says nothing."""

    def __init__(self):
        self.warnings = []

    def warning(self, message):
        self.warnings.append(message)

    def __getattr__(self, name):
        return lambda *a, **k: None


def _arrive_with_a_read_of(seconds, answered=True):
    """(reads made, warnings) for one update whose read takes that long."""
    clock, log = _Clock(), _Quiet()

    class _Slow(_Deaf):
        def get_user_quick(self, user_id):
            clock.now += seconds
            return self.get_user(user_id)

    w = _World()
    w.new["time"], w.new["logger"] = clock, log
    with w:
        store = app.user_store = _Slow()
        store.deaf = not answered
        _arrive(w)
        return store.reads, [m for m in log.warnings if "read ahead of the handlers" in m]


def test_a_slow_read_ahead_of_the_handlers_is_written_down():
    # Every handler waits for this read, and the person sees the same pause
    # whether the storage or Telegram is slow: only this line tells them apart.
    assert _arrive_with_a_read_of(2.5) == (1, ["The read ahead of the handlers took 2.5 s"])
    assert _arrive_with_a_read_of(0.2) == (1, [])


def test_a_read_that_was_slow_to_fail_is_not_repeated():
    assert _arrive_with_a_read_of(2.5, answered=False)[0] == 1
    reads, said = _arrive_with_a_read_of(0.6, answered=False)
    assert reads == 2 and said == ["The read ahead of the handlers took 1.2 s"], (reads, said)


# --- menus: order, groups, start-up ---------------------------------------------

def test_one_menu_at_a_time_per_person_and_the_new_choice_lands_last():
    with _World() as w:
        _choose(w, "es")
        app.user_store.set_menu_sig(PERSON, "last-release")

        async def go():
            gate, started, landed = asyncio.Event(), [], []

            async def slow(commands, scope=None, language_code=None):
                started.append(commands[0].description)
                if len(started) == 1:
                    await gate.wait()
                landed.append(commands[0].description)

            async def turns():
                for _ in range(5):
                    await asyncio.sleep(0)

            w.bot.set_my_commands = slow
            for _ in range(2):
                await app._before_update(_Update(w.bot, PERSON), _Context(w.bot))
                await turns()
            assert len(started) == 1, "a second heal started while one was running"
            choice = asyncio.create_task(app.on_interface_callback(
                _Update(w.bot, PERSON, data="uilang:uk"), _Context(w.bot)))
            await turns()
            assert len(started) == 1, "the new menu did not wait for the running one"
            gate.set()
            await choice
            assert landed == [app.MESSAGES[c]["cmd_help"] for c in ("es", "uk")], landed

        asyncio.run(go())


def test_a_finished_menu_task_is_not_kept():
    with _World() as w:
        _choose(w, "es")
        app.user_store.set_menu_sig(PERSON, "last-release")

        async def go():
            await app._before_update(_Update(w.bot, PERSON), _Context(w.bot))
            assert PERSON in app._menu_tasks, "no heal was started"
            for _ in range(5):
                await asyncio.sleep(0)
            assert app._menu_tasks == {}, app._menu_tasks

        asyncio.run(go())


def test_a_group_gets_no_menu_of_its_own():
    with _World() as w:
        update = _Update(w.bot, PERSON, data="uilang:es")
        update.effective_chat.type = "group"
        asyncio.run(app.on_interface_callback(update, _Context(w.bot)))
        assert _row()["ui_lang"] == "es" and w.bot.menus == [] and w.bot.deleted == []
        update = _Update(w.bot, PERSON)
        update.effective_chat.type = "group"
        _arrive(w, update=update)
        assert w.bot.menus == [] and w.bot.deleted == []


def test_a_choice_without_a_chat_that_was_not_saved_is_still_answered():
    with _World() as w:
        store = app.user_store = _Deaf()
        store.dumb = True
        update = _Update(w.bot, PERSON, data="uilang:es")
        update.effective_chat = None
        asyncio.run(app.on_interface_callback(update, _Context(w.bot)))
        assert w.bot.to(PERSON) == [(app.MESSAGES["en"]["generic_error"], None)], w.bot.sent


def test_the_bot_serves_before_the_menus_of_the_languages_are_set():
    with _World(admins=()) as w:
        class _Application:
            bot = w.bot

        async def start_up():
            await app._post_init(_Application())
            assert [lang for _, _, lang in w.bot.menu_calls] == [None], "start-up waited for them"
            await asyncio.sleep(0)
            assert [lang for _, _, lang in w.bot.menu_calls] == [None, *app.MESSAGES]

        asyncio.run(start_up())


# --- what the process keeps -----------------------------------------------------

def test_the_languages_kept_in_memory_are_capped_and_the_longest_idle_goes_first():
    w = _World()
    w.new["_UI_LANGS_MAX"] = 3
    with w:
        for uid in (1, 2, 1, 3, 4):
            _arrive(w, uid=uid)
        assert list(app._ui_langs) == [1, 3, 4], list(app._ui_langs)


def test_an_update_without_a_user_touches_nothing():
    errors = []

    class _Log:
        def error(self, message):
            errors.append(message)

    w = _World()
    w.new["logger"] = _Log()
    with w:
        store = app.user_store = _Deaf()
        update = _Update(w.bot, PERSON)
        update.effective_user = None
        _arrive(w, update=update)
        assert store.reads == 0 and errors == [] and app._ui_langs == {}, errors


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All interface language tests passed.")
