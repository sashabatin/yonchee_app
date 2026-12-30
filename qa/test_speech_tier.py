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
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402
from azure.cognitiveservices.speech import ResultReason  # noqa: E402

FREE = object()          # stands for the config of the free resource
PAID = app.speech_config


class _Result:
    def __init__(self, ok):
        self.reason = ResultReason.SynthesizingAudioCompleted if ok else ResultReason.Canceled
        self.cancellation_details = None


class _Speech:
    """Replaces app._speak. `free` and `paid` say what each resource does:
    True answers with audio, False refuses, an exception is raised."""

    def __init__(self, free=True, paid=True):
        self.behaviour = {id(FREE): free, id(PAID): paid}
        self.calls = []          # "free" / "paid", in order
        self.ssml = []
        self.file_was_there = []  # did a file wait at out_path when the call began

    def __call__(self, config, ssml, out_path):
        self.calls.append("free" if config is FREE else "paid")
        self.ssml.append(ssml)
        self.file_was_there.append(os.path.exists(out_path))
        what = self.behaviour[id(config)]
        if isinstance(what, Exception):
            raise what
        with open(out_path, "wb") as f:      # a refusal can leave a stub behind too
            f.write(b"audio" if what else b"")
        return _Result(what)


def _run(speech, with_free=True, text="Привіт, світе.", locale2="uk"):
    """One synthesis with app._speak replaced; returns (result, tier)."""
    saved = (app._speak, app.free_speech_config)
    app._speak = speech
    app.free_speech_config = FREE if with_free else None
    out_path = os.path.join(tempfile.mkdtemp(), "voice.ogg")
    try:
        return app.synthesize_with_tier(text, locale2, out_path)
    finally:
        app._speak, app.free_speech_config = saved
        if os.path.exists(out_path):
            os.remove(out_path)
        os.rmdir(os.path.dirname(out_path))


def _fresh():
    app._free_speech_paused_until = 0.0


def test_without_a_free_resource_the_paid_one_reads():
    _fresh()
    speech = _Speech()
    result, tier = _run(speech, with_free=False)
    assert tier == "paid" and speech.calls == ["paid"], speech.calls
    assert result.reason == ResultReason.SynthesizingAudioCompleted


def test_the_free_resource_is_asked_first_and_alone_when_it_answers():
    _fresh()
    speech = _Speech()
    result, tier = _run(speech)
    assert tier == "free" and speech.calls == ["free"], speech.calls
    assert result.reason == ResultReason.SynthesizingAudioCompleted
    assert app._free_speech_paused_until == 0.0


def test_a_refusal_of_the_free_resource_goes_to_the_paid_one_with_the_same_text():
    _fresh()
    speech = _Speech(free=False)
    result, tier = _run(speech)
    assert tier == "paid" and speech.calls == ["free", "paid"], speech.calls
    assert result.reason == ResultReason.SynthesizingAudioCompleted
    assert speech.ssml[0] == speech.ssml[1] and "Привіт" in speech.ssml[0]
    # what the refused attempt left on disk is gone before the second attempt
    assert speech.file_was_there == [False, False], speech.file_was_there


def test_an_exception_from_the_free_resource_goes_to_the_paid_one():
    _fresh()
    speech = _Speech(free=RuntimeError("connection reset"))
    result, tier = _run(speech)
    assert tier == "paid" and speech.calls == ["free", "paid"], speech.calls
    assert result.reason == ResultReason.SynthesizingAudioCompleted


def test_after_a_refusal_the_free_resource_rests_and_then_is_asked_again():
    _fresh()
    _run(_Speech(free=False))
    assert app._free_speech_paused_until > 0.0

    resting = _Speech()
    _, tier = _run(resting)
    assert tier == "paid" and resting.calls == ["paid"], resting.calls

    app._free_speech_paused_until = 0.0      # the pause is over
    again = _Speech()
    _, tier = _run(again)
    assert tier == "free" and again.calls == ["free"], again.calls


def test_when_both_refuse_the_caller_sees_the_failure_and_nothing_is_paused():
    # Both refusing means the text or the service is at fault, not the free
    # resource: a pause would only send the next pages to the paid one.
    _fresh()
    speech = _Speech(free=False, paid=False)
    result, tier = _run(speech)
    assert tier == "paid" and speech.calls == ["free", "paid"], speech.calls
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


def test_synthesize_to_file_returns_only_the_result():
    _fresh()
    saved = (app._speak, app.free_speech_config)
    app._speak, app.free_speech_config = _Speech(), FREE
    out_path = os.path.join(tempfile.mkdtemp(), "voice.ogg")
    try:
        result = app.synthesize_to_file("Hello.", "en", out_path)
    finally:
        app._speak, app.free_speech_config = saved
        os.remove(out_path)
        os.rmdir(os.path.dirname(out_path))
    assert result.reason == ResultReason.SynthesizingAudioCompleted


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


def test_the_configuration_of_this_run():
    # CI and the other tests run without the optional key: the bot must then
    # behave exactly as before, with one resource.
    if not os.environ.get("AZURE_SPEECH_FREE_API_KEY", "").strip():
        assert app.free_speech_config is None
    assert app.speech_config is not None
    assert app.FREE_SPEECH_PAUSE_S >= 60


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All speech tier tests passed.")
