"""The free Speech resource is asked first, and the paid one reads the page
whenever the free one cannot.

Why this test exists: a free (F0) Speech resource stops answering when its
month's allowance is used up (0.5 million characters) or when more than 20
requests arrive in a minute. The listener of this bot is blind and gets nothing
but the audio, so a refusal there must never reach them: the same text goes to
the paid resource.

No network: app._speak, the one function that talks to Azure Speech, is
replaced. Run:  python qa/test_speech_tier.py
"""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
# Set before the import, so that app.py builds its free config from this value.
FREE_KEY = "qa-free-key"
os.environ["AZURE_SPEECH_FREE_API_KEY"] = "  " + FREE_KEY + "\n"
sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402
from azure.cognitiveservices.speech import CancellationReason, ResultReason  # noqa: E402

FREE = object()          # stands for the config of the free resource
PAID = app.speech_config


class _Cancelled:
    reason = CancellationReason.Error
    error_details = "WebSocket upgrade failed: Too many requests (429)"


class _Result:
    def __init__(self, ok):
        self.reason = ResultReason.SynthesizingAudioCompleted if ok else ResultReason.Canceled
        self.cancellation_details = None if ok else _Cancelled()


class _Speech:
    """Replaces app._speak. `free` and `paid` say what each resource does:
    True answers with audio, False refuses, an exception is raised."""

    def __init__(self, free=True, paid=True):
        self.behaviour = {id(FREE): free, id(PAID): paid}
        self.calls = []          # "free" / "paid", in order
        self.ssml = []
        self.file_was_there = []  # did a file wait at out_path when the call began

    def __call__(self, config, ssml, out_path):
        name = "free" if config is FREE else "paid"
        self.calls.append(name)
        self.ssml.append(ssml)
        self.file_was_there.append(os.path.exists(out_path))
        what = self.behaviour[id(config)]
        if isinstance(what, Exception):
            raise what
        with open(out_path, "wb") as f:      # a refusal can leave a stub behind too
            f.write(f"audio from the {name} resource".encode() if what else b"")
        return _Result(what)


class _Clock:
    """Stands in for the `time` module inside app.py, so that a test can move
    the clock. Everything but monotonic() is the real module."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _Patched:
    """app._speak, the free config and (optionally) the clock, replaced for a block."""

    def __init__(self, speech, with_free=True, clock=None):
        self.new = {"_speak": speech, "free_speech_config": FREE if with_free else None}
        if clock is not None:
            self.new["time"] = clock

    def __enter__(self):
        self.old = {k: getattr(app, k) for k in self.new}
        for k, v in self.new.items():
            setattr(app, k, v)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(app, k, v)


def _run(speech, with_free=True, clock=None, text="Привіт, світе.", locale2="uk"):
    """One synthesis with app._speak replaced; returns (result, tier)."""
    out_path = os.path.join(tempfile.mkdtemp(), "voice.ogg")
    try:
        with _Patched(speech, with_free, clock):
            return app.synthesize_with_tier(text, locale2, out_path)
    finally:
        if os.path.exists(out_path):
            os.remove(out_path)
        os.rmdir(os.path.dirname(out_path))


def _fresh():
    app._free_speech_paused_until = 0.0


def test_without_a_free_resource_the_paid_one_reads():
    _fresh()
    speech = _Speech()
    result, tier = _run(speech, with_free=False)
    assert tier == "paid" and speech.calls == ["paid"], (tier, speech.calls)
    assert result.reason == ResultReason.SynthesizingAudioCompleted


def test_the_free_resource_is_asked_first_and_alone_when_it_answers():
    _fresh()
    speech = _Speech()
    result, tier = _run(speech)
    assert tier == "free" and speech.calls == ["free"], (tier, speech.calls)
    assert result.reason == ResultReason.SynthesizingAudioCompleted
    assert app._free_speech_paused_until == 0.0


def test_a_refusal_of_the_free_resource_goes_to_the_paid_one_with_the_same_text():
    _fresh()
    speech = _Speech(free=False)
    result, tier = _run(speech)
    assert tier == "fallback" and speech.calls == ["free", "paid"], (tier, speech.calls)
    assert result.reason == ResultReason.SynthesizingAudioCompleted
    assert speech.ssml[0] == speech.ssml[1] and "Привіт" in speech.ssml[0]
    # what the refused attempt left on disk is gone before the second attempt
    assert speech.file_was_there == [False, False], speech.file_was_there


def test_an_exception_from_the_free_resource_goes_to_the_paid_one_and_starts_the_pause():
    _fresh()
    speech = _Speech(free=RuntimeError("connection reset"))
    result, tier = _run(speech, clock=_Clock(1000.0))
    assert tier == "fallback" and speech.calls == ["free", "paid"], (tier, speech.calls)
    assert result.reason == ResultReason.SynthesizingAudioCompleted
    assert app._free_speech_paused_until == 1000.0 + app.FREE_SPEECH_PAUSE_S


def test_the_pause_lasts_as_long_as_it_says_and_not_longer():
    _fresh()
    clock = _Clock(5000.0)
    _run(_Speech(free=False), clock=clock)
    assert app._free_speech_paused_until == 5000.0 + app.FREE_SPEECH_PAUSE_S

    clock.now = 5000.0 + app.FREE_SPEECH_PAUSE_S - 1      # one second before the end
    resting = _Speech()
    _, tier = _run(resting, clock=clock)
    assert tier == "paid" and resting.calls == ["paid"], (tier, resting.calls)

    clock.now = 5000.0 + app.FREE_SPEECH_PAUSE_S          # the pause is over
    again = _Speech()
    _, tier = _run(again, clock=clock)
    assert tier == "free" and again.calls == ["free"], (tier, again.calls)


def test_when_both_refuse_the_caller_sees_the_failure_and_nothing_is_paused():
    # Both refusing means the text or the service is at fault, not the free
    # resource: a pause would only send the next pages to the paid one.
    _fresh()
    speech = _Speech(free=False, paid=False)
    result, tier = _run(speech)
    assert tier == "fallback" and speech.calls == ["free", "paid"], (tier, speech.calls)
    assert result.reason == ResultReason.Canceled
    assert app._free_speech_paused_until == 0.0


def test_an_exception_from_the_paid_resource_still_reaches_the_caller():
    _fresh()
    speech = _Speech(free=False, paid=RuntimeError("no network"))
    try:
        _run(speech)
    except RuntimeError as ex:
        assert "no network" in str(ex)
    else:
        raise AssertionError("the caller did not see the failure")
    assert speech.calls == ["free", "paid"], speech.calls
    assert app._free_speech_paused_until == 0.0


def test_synthesize_to_file_returns_only_the_result():
    _fresh()
    out_path = os.path.join(tempfile.mkdtemp(), "voice.ogg")
    try:
        with _Patched(_Speech()):
            result = app.synthesize_to_file("Hello.", "en", out_path)
    finally:
        os.remove(out_path)
        os.rmdir(os.path.dirname(out_path))
    assert result.reason == ResultReason.SynthesizingAudioCompleted


# --- the whole handler: what the listener receives and what the record says ---

class _Status:
    async def edit_text(self, text, **kwargs):
        pass

    async def delete(self):
        pass


class _Bot:
    def __init__(self):
        self.messages, self.voices = [], []

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append(text)
        return _Status()

    async def send_voice(self, chat_id, voice, duration=None, **kwargs):
        self.voices.append(voice.read())

    async def send_chat_action(self, **kwargs):
        pass


class _Who:
    id = 7
    language_code = "uk"


class _Update:
    effective_user = _Who()
    effective_chat = _Who()


class _Context:
    def __init__(self):
        self.bot = _Bot()
        self.user_data = {"ocr_job": {
            "text": "Привіт, світе.", "ocr_pages": 1, "ocr_ms": 0, "file_type": "image",
            "file_size_kb": 10, "cost_credits": 1, "telemetry": {"ocr_engine": "read"}}}


def _send_a_page(speech):
    """Runs app.synthesize_and_send with Telegram and Speech replaced; returns
    (bot, usage records)."""
    records = []
    context = _Context()
    saved = app.log_usage
    app.log_usage = lambda user_id, **fields: records.append(fields)
    try:
        with _Patched(speech):
            asyncio.run(app.synthesize_and_send(_Update(), context, "uk"))
    finally:
        app.log_usage = saved
    return context.bot, records


def test_the_listener_gets_the_voice_message_when_the_free_resource_refuses():
    _fresh()
    bot, records = _send_a_page(_Speech(free=False))
    assert bot.voices == [b"audio from the paid resource"], bot.voices
    error_texts = {app.MESSAGES[lang][key] for lang in app.MESSAGES
                   for key in ("synthesis_error", "generic_error") if key in app.MESSAGES[lang]}
    assert not error_texts & set(bot.messages), bot.messages
    (record,) = records
    assert record["status"] == "success" and record["speech_tier"] == "fallback", record
    assert record["tts_chars"] == len("Привіт, світе."), record


def test_the_record_says_free_when_the_free_resource_read_the_page():
    _fresh()
    bot, records = _send_a_page(_Speech())
    assert bot.voices == [b"audio from the free resource"], bot.voices
    (record,) = records
    assert record["status"] == "success" and record["speech_tier"] == "free", record


def test_when_both_refuse_the_listener_is_told_and_the_record_is_a_failure():
    _fresh()
    bot, records = _send_a_page(_Speech(free=False, paid=False))
    assert bot.voices == [], bot.voices
    assert app.MESSAGES["uk"]["synthesis_error"] in bot.messages, bot.messages
    (record,) = records
    assert record["status"] == "failure" and record["reason"] == "synthesis_error", record
    assert record["speech_tier"] == "fallback", record


def test_the_usage_record_carries_the_tier():
    seen = []

    class _Catch:
        def info(self, message, extra=None):
            seen.append((message, extra))

    saved = app.logger
    app.logger = _Catch()
    try:
        app.log_usage(1, status="success", tts_chars=10, speech_tier="free")
        app.log_usage(1, status="success", tts_chars=10)
    finally:
        app.logger = saved
    with_tier, without = (extra["custom_dimensions"] for _, extra in seen)
    assert with_tier["speech_tier"] == "free", with_tier
    assert "speech_tier" not in without, without


def test_the_free_config_is_built_from_the_free_key():
    # If the free config were built from the paid key, every page would be
    # billed while the records said "free" and the report said $0.
    # No values in the messages: on the owner's machine the paid key is real.
    assert app.free_speech_config is not None
    assert app.free_speech_config.subscription_key == FREE_KEY, "the free config has another key"
    assert app.speech_config.subscription_key != FREE_KEY, "the paid config has the free key"
    assert app.speech_config is not app.free_speech_config
    assert app.FREE_SPEECH_PAUSE_S >= 60


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All speech tier tests passed.")
