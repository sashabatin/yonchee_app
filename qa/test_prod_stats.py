"""The cold-start report of tools/prod_stats.py reads its numbers out of log text.

Why this test exists: the report decides whether prod can move to another image
registry, and a pull that took longer than a minute ("1m2.5s") was once shown as
"cached" and left out of the median, which hides exactly the bad cases.

No network and no `az`: the log query is replaced. Run:  python qa/test_prod_stats.py
"""
import contextlib
import io
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import prod_stats  # noqa: E402


def pulled(image, took, size=151856573):
    return f'Successfully pulled image "{image}" in {took}. Image size: {size} bytes.'


def rows_for(replica, scheduled, took, started, image="ghcr.io/owner/yonchee-bot:dev-7", schedule_row=True,
             pull_log=None):
    rows = []
    if schedule_row:
        rows.append([scheduled, "AssigningReplica", f"Replica '{replica}' has been scheduled to run on a node.", ""])
    rows.append([started, "PulledImage", pull_log or pulled(image, took), replica])
    rows.append([started, "ContainerStarted", "Started container 'yonchee-bot-dev'", replica])
    return rows


def with_rows(rows):
    prod_stats.logs_kql = lambda query: rows


def test_usage_counts_pages_without_a_tier_as_paid():
    # Records written before the free Speech resource existed carry no tier, and
    # they were all paid. The rule lives in the query, so the query is checked.
    assert prod_stats.PAID_TIER == "tostring(d.speech_tier) != 'free'"
    asked = []
    saved = prod_stats.kql
    prod_stats.kql = lambda query: asked.append(query) or [
        ["2026-12-29", 4, 4, 0, 1, 9000, 9000, 0],
        ["2026-12-30", 6, 5, 1, 1, 21000, 1000, 2],
    ]
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            prod_stats.cmd_usage("prod", 2)
    finally:
        prod_stats.kql = saved
    (query,) = asked
    assert f"paid=sumif(toint(d.tts_chars), {prod_stats.PAID_TIER})" in query, query
    assert "countif(tostring(d.speech_tier) == 'fallback')" in query, query
    text = out.getvalue()
    assert "paid_chars" in text and "free_refused" in text, text
    assert "10 requests, 30000 characters" in text and "10000 of them on the paid resource" in text, text
    assert "at least $0.15" in text, text
    assert "refused 2 requests" in text, text


def test_durations():
    cases = {"850ms": 0.85, "12.4s": 12.4, "7s": 7.0, "1m2.5s": 62.5, "2m0s": 120.0, "1h0m3s": 3603.0}
    for text, want in cases.items():
        got = prod_stats._go_seconds(text)
        assert got is not None and abs(got - want) < 1e-6, (text, got)
    for text in ("", "fast", "12", "12.4s.", "s", "1m2.5"):
        assert prod_stats._go_seconds(text) is None, text


def test_a_pull_longer_than_a_minute_is_counted():
    with_rows(rows_for("yonchee-bot-dev--run-7-1-abc123def-xyz12", "2026-12-30T07:53:23Z", "1m2.5s",
                       "2026-12-30T07:54:40Z"))
    (start,) = prod_stats.cold_starts("dev", 1)
    assert abs(start["pull_s"] - 62.5) < 1e-6, start
    assert round(start["image_mb"]) == 152, start
    assert start["image"].startswith("ghcr.io/"), start


def test_report_names_registry_and_revision():
    with_rows(rows_for("yonchee-bot-dev--run-7-1-abc123def-xyz12", "2026-12-30T07:53:23Z", "7.76s",
                       "2026-12-30T07:54:04Z")
              + rows_for("yonchee-bot-dev--run-6-1-abc123def-qq111", "2026-12-29T07:53:23Z", "13.2s",
                         "2026-12-29T07:53:44Z", image="example.azurecr.io/yonchee-bot:dev-6"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        prod_stats.cmd_starts("dev", 2)
    text = out.getvalue()
    assert "run-7-1" in text and "ghcr" in text and "7.8" in text, text
    assert "run-6-1" in text and "acr" in text and "13.2" in text, text
    assert "ghcr: 1 starts, image pull median 7.8 s" in text, text


def test_a_line_it_cannot_read_is_called_unparsed_not_cached():
    with_rows(rows_for("yonchee-bot-dev--run-8-1-abc123def-aaaaa", "2026-12-30T07:53:23Z", "",
                       "2026-12-30T07:54:04Z", pull_log="Image already present, pull skipped in a new wording"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        prod_stats.cmd_starts("dev", 1)
    text = out.getvalue()
    assert "unparsed" in text and "cached" not in text.split("node_to_start =")[0], text
    assert "not understood" in text, text


def test_missing_schedule_row_does_not_crash():
    # The --days boundary can cut the "scheduled" row off and keep the rest.
    with_rows(rows_for("yonchee-bot-dev--run-9-1-abc123def-bbbbb", None, "9.2s", "2026-12-30T07:54:04Z",
                       schedule_row=False))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        prod_stats.cmd_starts("dev", 1)
    assert "node to container start median unknown" in out.getvalue(), out.getvalue()


def test_log_lines_are_printed_without_a_token_or_an_id():
    """A bot token in a log line: the first mask hid the digits and printed the rest."""
    secret = "AA" + "Hq7" + "x_Yz-" * 6
    log = ("2026-12-30T07:54:10.3422850Z stdout F INFO:httpx:HTTP Request: GET https://api.telegram.org/file/bot"
           + "8123456789" + "%3A" + secret + '/photos/file_1.jpg "HTTP/1.1 200 OK"\n'
           "2026-12-30T07:54:11.1000000Z stdout F INFO:__main__:user 5550001234 sent a photo\n"
           "2026-12-30T07:54:12.2000000Z stdout F INFO:__main__:Bot @example_bot is up (env=dev)\n")
    saved = prod_stats.az_text
    saved_cache = dict(prod_stats._cache)
    prod_stats.az_text = lambda *args: (1, log)          # masked even when az fails
    prod_stats._cache["redactor"] = prod_stats.redact.Redactor(env_files=[])   # not the local .env
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            try:
                prod_stats.cmd_logs("dev", 80, None)
            except SystemExit:
                pass
        text = out.getvalue()
        assert secret not in text and "8123456789" not in text and "5550001234" not in text, text
        assert "<hidden:telegram-token>/photos/file_1.jpg" in text and "07:54:10.3422850Z" in text, text
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                prod_stats.cmd_logs("dev", 80, r"is up \(env=")
            except SystemExit:
                pass
        assert out.getvalue().strip().endswith("Bot @example_bot is up (env=dev)"), out.getvalue()
        assert prod_stats._mask("url /bot8123456789:" + secret + "/getMe") == "url /bot<hidden:telegram-token>/getMe"
        # --grep sees the masked text: it cannot be used to find out what a secret holds.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                prod_stats.cmd_logs("dev", 80, secret[:12])
            except SystemExit:
                pass
        assert out.getvalue().strip() == "(no lines)", out.getvalue()
    finally:
        prod_stats.az_text = saved
        prod_stats._cache.clear()
        prod_stats._cache.update(saved_cache)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All prod_stats tests passed.")
