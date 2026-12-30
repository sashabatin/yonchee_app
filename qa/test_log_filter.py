"""The bot must never write its Telegram token to a log.

Why this test exists: the filter knew the address of API calls
(.../bot<id>:<secret>/sendMessage) but not the address of file downloads
(.../file/bot<id>%3A<secret>/photos/file_1.jpg, where the HTTP library writes
the colon as %3A), so every downloaded page put the token into the container
log. Found on 2026-12-30 while reading a cold start in the dev log.

No network. Run:  python qa/test_log_filter.py
"""
import logging
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TELEGRAM_API_TOKEN", "qa-dummy-token")
os.environ.setdefault("BOT_ENV", "qa")
sys.path.insert(0, str(REPO_ROOT))

import app  # noqa: E402

# Built at run time so that no token-shaped text sits in the repository.
BOT_ID = "12345678"
SECRET = "A" * 20 + "b_c-D" * 3
TOKEN = BOT_ID + ":" + SECRET
ENCODED = BOT_ID + "%3A" + SECRET


def line_after_filter(msg, *args):
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, args, None)
    assert app._log_filter.filter(record) is True
    return record.getMessage()


def test_api_call_url():
    out = line_after_filter('HTTP Request: POST https://api.telegram.org/bot%s/sendMessage "HTTP/1.1 200 OK"', TOKEN)
    assert SECRET not in out and BOT_ID not in out, out
    assert "/bot<REDACTED>/sendMessage" in out, out


def test_file_download_url_with_encoded_colon():
    for encoded in (ENCODED, ENCODED.replace("%3A", "%3a")):
        out = line_after_filter(
            'HTTP Request: GET https://api.telegram.org/file/bot%s/photos/file_141.jpg "HTTP/1.1 200 OK"', encoded)
        assert SECRET not in out and BOT_ID not in out, out
        assert "/file/bot<REDACTED>/photos/file_141.jpg" in out, out


def test_token_inside_the_message_itself_and_in_a_non_string_argument():
    out = line_after_filter("failed: https://api.telegram.org/file/bot" + ENCODED + "/x.pdf")
    assert SECRET not in out, out

    class Url:                       # httpx hands the logger a URL object, not a string
        def __str__(self):
            return "https://api.telegram.org/bot" + TOKEN + "/getFile"
    out = line_after_filter("HTTP Request: %s %s", "POST", Url())
    assert SECRET not in out, out


def test_bytes_are_covered():
    out = app._log_filter._redact(("GET /file/bot" + ENCODED + "/a.jpg").encode())
    assert SECRET.encode() not in out, out


def test_ordinary_text_is_left_alone():
    for text in ("robot 12345: ready", "Bot @some_bot is up (env=dev)",
                 "user 123456789 sent a file", "bottle 1234567:short"):
        assert line_after_filter(text) == text, text


def test_traceback_text_is_masked_by_the_formatter():
    try:
        raise RuntimeError("404 for url https://api.telegram.org/file/bot" + ENCODED + "/x.jpg")
    except RuntimeError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "download failed", (), sys.exc_info())
    line = app._RedactingFormatter(logging.BASIC_FORMAT).format(record)
    assert "RuntimeError" in line and SECRET not in line, line


def test_the_console_handler_uses_the_filter_and_the_formatter():
    handlers = logging.getLogger().handlers
    assert handlers, "no console handler"
    for handler in handlers:
        assert app._log_filter in handler.filters, handler
        assert isinstance(handler.formatter, app._RedactingFormatter), handler
    assert app._log_filter in app.logger.filters


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All log filter tests passed.")
