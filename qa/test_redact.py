"""Secrets must not reach a chat: tools/redact.py is what stands in the way.

Why this test exists: on 2026-12-30 a log line of the dev bot was printed into a
chat with Claude. The mask written for that one command hid the bot id and left
the secret half of the token readable, because the line carried the token as
`<id>%3A<secret>`. The token had to be revoked. The first test repeats that line.
Most of the others come from a review that attacked the first version and got
real values through: each of them failed before the fix.

No network, and no real secret: every token-shaped text is built at run time,
so that nothing in the repository looks like one. Run:  python qa/test_redact.py
"""
import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "tools" / "redact.py"
sys.path.insert(0, str(REPO_ROOT / "tools"))

import redact  # noqa: E402

BOT_ID = "8" + "123456789"
SECRET = "AA" + "Hq7" + "x_Yz-" * 6            # 35 characters, as Telegram makes them
TOKEN = BOT_ID + ":" + SECRET
ENCODED = BOT_ID + "%3A" + SECRET
HEX_KEY = "0f1e2d3c4b5a6978" * 2                # an Azure key of the old kind: 32 hex digits
STORAGE_KEY = "Qw7+" * 21 + "Zx" + "=="         # 88 characters of base64
ODD_SECRET = "plain-words-no-digits-here"       # a shape no pattern can know
MIXED = "Ab3xY9qL" * 4                          # random-looking, no telling name


def no_env():
    return redact.Redactor(env_files=[])


def with_env(text):
    folder = tempfile.mkdtemp(prefix="redact-test-")
    path = os.path.join(folder, "sample.env")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return redact.Redactor(env_files=[path])


def run_script(args, stdin, cwd=None):
    env = dict(os.environ)
    env.pop("CLAUDE_PROJECT_DIR", None)
    run = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin.encode("utf-8"),
                         capture_output=True, cwd=cwd or tempfile.gettempdir(), env=env)
    return run.returncode, run.stdout.decode("utf-8"), run.stderr.decode("utf-8")


# --- the case that happened ---------------------------------------------------

def test_the_line_that_leaked_on_2026_12_30():
    line = ('INFO:httpx:HTTP Request: GET https://api.telegram.org/file/bot' + ENCODED
            + '/photos/file_1.jpg "HTTP/1.1 200 OK"')
    # What the hand-written mask of that day did: it knew only the digits.
    half_masked = re.sub(r"\d{6,}", "#", line)
    assert SECRET in half_masked, "the old mask is expected to leave the secret half"
    for text in (line, half_masked):
        out = no_env().text(text)
        assert SECRET not in out, out
        assert "<hidden:telegram-token>" in out and "/photos/file_1.jpg" in out, out


def test_every_spelling_of_a_bot_token():
    for text in ("/bot" + TOKEN + "/sendMessage", "/file/bot" + ENCODED + "/a.jpg",
                 "/file/bot" + ENCODED.replace("%3A", "%3a") + "/a.jpg",
                 "/file/bot" + BOT_ID + "%253A" + SECRET + "/a.jpg",        # encoded twice
                 "POST /" + TOKEN + " HTTP/1.1", "token is " + SECRET + ".", "#:" + SECRET,
                 "\x1b[32m" + SECRET + "\x1b[0m",                           # coloured output
                 json.dumps({"log": "line one\n" + SECRET}),                # \n written out as two characters
                 json.dumps("#:" + SECRET).replace(":", "\\u003A")):
        out = no_env().text(text)
        assert SECRET not in out and BOT_ID not in out, (text[:30], out)


# --- shapes ---------------------------------------------------------------------

def test_keys_that_are_secrets_by_their_shape():
    samples = {
        "api-key": "sk-" + "ant-api03-" + "Ab3" * 12,
        "github-token": "gh" + "p_" + "a1B2" * 9,
        "jwt": "ey" + "JhbGciOiJIUzI1NiJ9" + "." + "ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "abcDEF123456",
        "azure-key": STORAGE_KEY,
    }
    for kind, value in samples.items():
        r = no_env()
        out = r.text("value: " + value + " end")
        assert value not in out and kind in r.found, (kind, out, r.found)


def test_connection_strings_keep_their_harmless_fields():
    text = ("DefaultEndpointsProtocol=https;AccountName=examplestore;AccountKey=" + STORAGE_KEY
            + ";EndpointSuffix=core.windows.net")
    out = no_env().text(text)
    assert STORAGE_KEY not in out and "AccountName=examplestore" in out and "core.windows.net" in out, out
    url = "https://x.blob.core.windows.net/c/f.png?sv=2026&sig=" + quote("aB1+" * 8 + "=") + "&se=2027"
    out = no_env().text(url)
    assert "sig=<hidden:sas-signature>" in out and "sv=2026" in out and "se=2027" in out, out
    out = no_env().text("Authorization: Bearer " + "aB1." * 10)
    assert "Bearer <hidden:bearer-token>" in out, out


def test_hashes_of_a_package_lock_are_not_keys():
    lock = '"integrity": "sha512-' + "Qw7+" * 21 + "Zx" + '=="\n"integrity": "sha256-' + "Qw7+" * 10 + "abc" + '="'
    assert redact.Redactor(env_files=[], loose=False).text(lock) == lock
    assert no_env().text(lock) == lock


# --- the values of .env ---------------------------------------------------------

def test_values_of_env_are_hidden_whatever_they_look_like():
    r = with_env("\n".join([
        "# comment",
        "AZURE_SPEECH_API_KEY=" + HEX_KEY,
        'WEBHOOK_SECRET="' + ODD_SECRET + '"',
        "TELEGRAM_API_TOKEN=" + TOKEN,
        "AZURE_STORAGE_CONNECTION_STRING=AccountName=examplestore;AccountKey=" + STORAGE_KEY,
        "AZURE_FORM_RECOGNIZER_ENDPOINT=https://example-resource.cognitiveservices.azure.com/",
        "LLM_OCR_MODEL=claude-sonnet-5-6",
        "MAX_TOKENS=4096",
    ]))
    out = r.text("speech " + HEX_KEY + " hook " + ODD_SECRET + " store examplestore model claude-sonnet-5-6 "
                 "at https://example-resource.cognitiveservices.azure.com/ limit 4096")
    assert HEX_KEY not in out and ODD_SECRET not in out, out
    assert "<hidden:AZURE_SPEECH_API_KEY>" in out and "<hidden:WEBHOOK_SECRET>" in out, out
    # Not secrets: an endpoint, an account name, a model name, a number.
    for plain in ("examplestore", "example-resource.cognitiveservices", "claude-sonnet-5-6", "4096"):
        assert plain in out, (plain, out)


def test_env_is_read_the_way_the_bot_reads_it():
    """python-dotenv drops a trailing comment and joins a quoted value over lines.
    A parser that keeps the comment looks for a string that is never printed."""
    r = with_env("\r\n".join([
        "WEBHOOK_SECRET=" + ODD_SECRET + " # prod hook",
        'ADMIN_PASSWORD="' + ODD_SECRET.upper() + '" # c',
        "export  API_TOKEN = " + MIXED,
        'SIGNING_KEY="first-part-of-the-key-0001',
        'second-part-of-the-key-0002"',
        'DB_PASSWORD="quote\\"and\\\\slash-000"',
    ]) + "\r\n")
    printed = " ".join([ODD_SECRET, ODD_SECRET.upper(), MIXED, "first-part-of-the-key-0001",
                        "second-part-of-the-key-0002", 'quote"and\\slash-000'])
    out = r.text(printed)
    for value in printed.split(" "):
        assert value not in out, (value, out)


def test_env_names_that_do_not_say_key_or_token():
    r = with_env("\n".join([
        "WEBHOOK_PASSPHRASE=" + ODD_SECRET,
        "SECRET_WEBHOOK_PATH=/hook/" + ODD_SECRET,
        "WEBHOOK_SECRET_FORMAT=" + ODD_SECRET.upper(),
        "SOMETHING_ELSE=" + MIXED,                                      # no telling name, looks random
        "CALLBACK_ADDRESS=https://user:" + "pw-" + "Zz9" * 5 + "@example.com/in/" + "Kk7" * 8 + "?t=" + "Qq5" * 7,
        "SHORT_PASSWORD=abc12345",
        "TELEGRAM_API_TOKEN=changeme",                                  # a placeholder, an ordinary word
    ]))
    assert r.text("please changeme later") == "please changeme later", "a short plain word is not a secret"
    for value in (ODD_SECRET, "/hook/" + ODD_SECRET, ODD_SECRET.upper(), MIXED,
                  "pw-" + "Zz9" * 5, "Kk7" * 8, "Qq5" * 7, "abc12345"):
        assert value not in r.text("seen: " + value + " end"), value


def test_values_of_env_in_other_spellings():
    odd = "p@ss/word+with=signs&more"
    tricky = 'quote"and\\slash-000'
    r = with_env("ADMIN_PASSWORD=" + odd + "\nTELEGRAM_API_TOKEN=" + TOKEN + "\nDB_PASSWORD='" + tricky + "'\n")
    once = quote(odd, safe="")
    for spelled in (once, once.lower(), quote(once, safe=""),       # %2F, %2f, %252F
                    base64.b64encode(odd.encode()).decode().rstrip("="),
                    base64.b64encode(b"user:" + odd.encode()).decode(),   # inside a longer base64
                    base64.b64encode(b"u:" + odd.encode() + b":x").decode(),
                    odd.encode().hex(), odd.encode().hex().upper(),
                    json.dumps(tricky), ENCODED, SECRET):
        out = r.text("got " + spelled + " here")
        assert r.found, spelled
        core = spelled.strip('"').rstrip("=")
        assert core[4:-4] not in out, (spelled, out)
        r.reset()


def test_the_project_env_is_found_from_the_folder():
    folder = tempfile.mkdtemp(prefix="redact-test-")
    with open(os.path.join(folder, ".env"), "w", encoding="utf-8") as f:
        f.write("SOME_API_KEY=" + ODD_SECRET + "\n")
    code, out, err = run_script([], "the key is " + ODD_SECRET + "\n", cwd=folder)
    assert code == 0 and ODD_SECRET not in out and "<hidden:SOME_API_KEY>" in out, (code, out, err)


# --- guesses: on for command output, off for the files of the project ----------

def test_named_values_in_command_output():
    r = no_env()
    out = r.text(json.dumps({"key1": HEX_KEY, "primaryKey": MIXED, "api_key_id": "apikey_01Example0Id",
                             "partial_key_hint": "sk-ant-api03-Abc...xyZZ", "secretRef": "example-api-token-prod",
                             "name": "speech-example-free", "RowKey": "prod-20261230-0001",
                             "partitionKey": "environment-dev"}, indent=2))
    assert HEX_KEY not in out and MIXED not in out, out
    for kept in ("apikey_01Example0Id", "sk-ant-api03-Abc...xyZZ", "example-api-token-prod", "speech-example-free",
                 "prod-20261230-0001", "environment-dev"):
        assert kept in out, (kept, out)
    for line in ("AZURE_SPEECH_API_KEY=" + MIXED, "export SOME_TOKEN='" + MIXED + "'",
                 "x-api-key: " + MIXED, "AZURE_SPEECH_API_KEY             " + MIXED,
                 HEX_KEY + "\t" + HEX_KEY,                              # `az ... keys list -o tsv`
                 "Key1" + " " * 30 + "Key2\n" + "-" * 32 + "  " + "-" * 32 + "\n" + HEX_KEY + "  " + HEX_KEY):
        out = no_env().text(line)
        assert MIXED not in out and HEX_KEY not in out, (line, out)


def test_name_and_value_side_by_side():
    """How Azure prints a secret: the telling name is in one field, the value in the next."""
    for text in (json.dumps([{"name": "AZURE_SPEECH_API_KEY", "value": ODD_SECRET}], indent=2),
                 json.dumps({"name": "webhook-secret", "value": ODD_SECRET}),
                 json.dumps({"name": "webhook-secret", "value": ODD_SECRET}, separators=(",", ":")),
                 "- name: WEBHOOK_SECRET\n  value: " + ODD_SECRET + "\n- name: OCR_FALLBACK\n  value: llm"):
        out = no_env().text(text)
        assert ODD_SECRET not in out, (text, out)
    plain = json.dumps([{"name": "OCR_FALLBACK", "value": "llm-reader-v2"}, {"name": "BOT_ENV", "value": "development"}])
    assert no_env().text(plain) == plain


def test_compact_json_longer_than_a_picture_threshold():
    text = json.dumps({"pad": "x" * 5000, "primaryKey": MIXED}, separators=(",", ":"))
    out = no_env().walk({"stdout": text})["stdout"]
    assert MIXED not in out and "x" * 5000 in out, out[-120:]


def test_text_about_secrets_is_left_alone():
    for line in ('AZURE_SPEECH_FREE_API_KEY = os.getenv("AZURE_SPEECH_FREE_API_KEY")',
                 "          AZURE_SPEECH_API_KEY: ${{ secrets.AZURE_SPEECH_API_KEY }}",
                 "speech_key = settings.speech_key_2",
                 "row_key = page_hash_v2_final",
                 "gh secret set ANTHROPIC_API_KEY --repo owner/repository",
                 "the partition key: environment",
                 "commit 0123456789abcdef0123456789abcdef01234567",
                 "compartment 01234567-89ab-cdef-0123-456789abcdef",
                 "plans/quiet-walking-example-of-01234567-89ab-4cde-8f01-23456789abcd.md",
                 "C:/Users/someone/AppData/Local/Temp/claude/s/123456789012/scratchpad/docs/hooks.md",
                 "Определён язык: Українська. ქართული ენა",
                 "wrkspc_01ExampleWorkspaceId00000 and apikey_01ExampleKeyIdentifier000"):
        r = no_env()
        assert r.text(line) == line, (line, r.text(line), r.found)


def test_a_long_random_string_is_a_guess():
    value = "Zk3" + "pQ9vL2mX7" * 5
    r = no_env()
    assert value not in r.text("continuation " + value)
    assert r.found == {"random-string": 1} and not r.certain(), r.found


def test_file_contents_get_only_the_sure_rules():
    strict = redact.Redactor(env_files=[], loose=False)
    code = 'password = make_password_2("abc")\nAPI_KEY=' + HEX_KEY + "\nurl = '/bot" + TOKEN + "/getMe'\n"
    out = strict.text(code)
    assert HEX_KEY in out, "a guess must not rewrite source code"
    assert SECRET not in out and "/bot<hidden:telegram-token>/getMe" in out, out


# --- the shape of a tool result -------------------------------------------------

def test_walk_keeps_the_shape():
    r = no_env()
    result = {"stdout": "a\n/file/bot" + ENCODED + "/x.jpg\n", "stderr": "", "interrupted": False,
              "isImage": False, "lines": ["ok", "sk-" + "ant-" + "Qq1" * 10], "n": 3, "none": None}
    clean = r.walk(result)
    assert list(clean) == list(result) and clean["interrupted"] is False and clean["n"] == 3
    assert SECRET not in json.dumps(clean) and "Qq1Qq1" not in json.dumps(clean)
    assert result["stdout"].count(SECRET) == 1, "the input must not be changed"


def test_pictures_keep_their_data_but_not_a_token():
    data = "iVBORw0KGgo" + "Ab1+" * 3000
    picture = {"type": "image", "source": {"data": data}}
    assert no_env().walk(picture) == picture
    assert no_env().walk({"stdout": data, "isImage": True}) == {"stdout": data, "isImage": True}
    # Base64 of a picture that is not marked as one: a run that only looks like
    # the secret half of a token (found three times in real screenshots).
    lookalike = "Qm9/" * 300 + "x/" + "AA" + "b3Q" * 11 + "+" + "Zm8/" * 300
    assert no_env().walk({"stdout": lookalike}) == {"stdout": lookalike}
    # A result marked as a picture is still read for the sure shapes.
    r = no_env()
    out = r.walk({"stdout": "bot" + TOKEN, "isImage": True, "note": MIXED * 2})
    assert SECRET not in out["stdout"] and out["note"] == MIXED * 2, out
    # A long unbroken run inside text: the sure rules apply, the guesses do not.
    r = no_env()
    out = r.walk({"content": "Ab1_" * 2000 + ":" + SECRET})
    assert SECRET not in out["content"] and "random-string" not in r.found, r.found


# --- as Claude Code runs it -----------------------------------------------------

def hook(event):
    code, out, err = run_script(["--hook"], json.dumps(event))
    assert code == 0, (code, err)
    return json.loads(out) if out.strip() else None


def test_hook_replaces_the_result_of_a_call():
    answer = hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": tempfile.gettempdir(),
                   "tool_response": {"stdout": "Привіт\nGET /file/bot" + ENCODED + "/p.jpg", "stderr": "",
                                     "interrupted": False, "isImage": False}})
    new = answer["hookSpecificOutput"]["updatedToolOutput"]
    assert set(new) == {"stdout", "stderr", "interrupted", "isImage"}, new
    assert SECRET not in json.dumps(answer) and "Привіт" in new["stdout"], answer
    assert "telegram-token" in answer["systemMessage"], answer


def test_hook_is_silent_when_there_is_nothing_to_hide():
    assert hook({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_response": {"stdout": "On branch dev\nnothing to commit", "stderr": ""}}) is None


def test_hook_leaves_project_source_alone_but_not_a_token_in_it():
    project = tempfile.mkdtemp(prefix="redact-test-")
    code_text = "API_KEY=" + HEX_KEY + "\n"
    event = {"hook_event_name": "PostToolUse", "tool_name": "Read", "cwd": project,
             "tool_input": {"file_path": os.path.join(project, "src", "a.py")},
             "tool_response": {"type": "text", "file": {"filePath": "a.py", "content": code_text}}}
    assert hook(event) is None
    event["tool_response"]["file"]["content"] = code_text + "t = '" + TOKEN + "'\n"
    answer = hook(event)
    assert SECRET not in json.dumps(answer) and HEX_KEY in json.dumps(answer), answer
    # The same text in a file outside the project (a saved command output, a log)
    # is not source code: every rule applies.
    event["tool_input"]["file_path"] = os.path.join(tempfile.mkdtemp(prefix="redact-other-"), "output.txt")
    answer = hook(event)
    assert HEX_KEY not in json.dumps(answer), answer


def test_hook_reports_a_failed_call_that_carried_a_secret():
    answer = hook({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                   "error": "Exit code 1\nConnectError for url /bot" + TOKEN + "/getMe"})
    assert "FAILED" in answer["systemMessage"] and SECRET not in json.dumps(answer), answer
    assert hook({"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "error": "Exit code 1"}) is None


def test_hook_survives_input_it_cannot_read():
    for garbage in ("this is not JSON " + SECRET, json.dumps([SECRET]), json.dumps("text")):
        code, out, err = run_script(["--hook"], garbage)
        assert code == 0 and "NOT checked" in json.loads(out)["systemMessage"] and SECRET not in out + err, (out, err)
    # Fields of the wrong kind must not stop the check.
    answer = hook({"hook_event_name": "PostToolUse", "tool_name": 7, "cwd": 5, "tool_input": "x",
                   "tool_response": "GET /bot" + TOKEN + "/getMe"})
    assert SECRET not in json.dumps(answer) and "hidden:telegram-token" in json.dumps(answer), answer


def test_when_the_check_breaks_the_result_is_withheld():
    """Not passed on unchecked. The `type` field stays: Claude Code takes a
    replacement only when it has the shape of the tool's own result."""
    blank = redact._blank({"type": "text", "file": {"filePath": "a.py", "content": "x " + SECRET, "numLines": 3},
                           "empty": ""}, "[withheld]")
    assert blank == {"type": "text", "file": {"filePath": "[withheld]", "content": "[withheld]", "numLines": 3},
                     "empty": ""}, blank
    event = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
             "tool_response": {"stdout": "GET /bot" + TOKEN + "/getMe", "stderr": "", "interrupted": False}}
    printed = []
    saved = redact._read_stdin, redact._print, redact.Redactor.walk

    def broken(self, node, picture=False):
        raise RuntimeError("the check broke on " + SECRET)
    redact._read_stdin, redact._print, redact.Redactor.walk = (lambda: json.dumps(event)), printed.append, broken
    try:
        assert redact.main(["--hook"]) == 0
    finally:
        redact._read_stdin, redact._print, redact.Redactor.walk = saved
    answer = json.loads(printed[0])
    new = answer["hookSpecificOutput"]["updatedToolOutput"]
    assert SECRET not in printed[0] and "withheld" in new["stdout"] and new["interrupted"] is False, answer


def test_a_crash_prints_no_input():
    saved = redact.run_filter
    redact.run_filter = lambda: (_ for _ in ()).throw(RuntimeError("input was " + SECRET))
    stderr, sys.stderr = sys.stderr, io.StringIO()
    try:
        code, text = redact.main([]), sys.stderr.getvalue()
    finally:
        sys.stderr, redact.run_filter = stderr, saved
    assert code == 1 and SECRET not in text and "RuntimeError" in text, text


def test_count_prints_no_secret():
    folder = tempfile.mkdtemp(prefix="redact-test-")
    with open(os.path.join(folder, "session.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"text": "a /bot" + TOKEN + " b " + ENCODED + " c " + SECRET}) + "\n")
    code, out, err = run_script(["--count", folder], "")
    assert code == 0 and SECRET not in out + err and BOT_ID not in out, (out, err)
    assert "telegram-token: 3 found, 1 distinct" in out, out


def test_the_project_settings_run_the_hook_on_every_result():
    settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    for event in ("PostToolUse", "PostToolUseFailure"):
        groups = settings["hooks"][event]
        assert len(groups) == 1 and "matcher" not in groups[0], f"{event}: the hook must see every tool"
        handler = groups[0]["hooks"][0]
        assert handler["type"] == "command" and handler["args"][-1] == "--hook", handler
        script = handler["args"][0].replace("${CLAUDE_PROJECT_DIR}", str(REPO_ROOT))
        assert Path(script).resolve() == SCRIPT.resolve(), script
    deny = settings["permissions"]["deny"]
    assert "Bash(az containerapp logs*)" in deny and "PowerShell(az containerapp logs*)" in deny, \
        "a raw container log must not be readable: tools/prod_stats.py logs masks it"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok ", t.__name__)
    print("All redact tests passed.")
