"""Hide secrets in text before it reaches a chat, a report or a log.

Why it exists: on 2026-12-30 a line of the dev bot's container log was printed
into a chat with Claude. A mask written by hand for that one command hid the bot
id and left the secret half of the token readable, because the line carried the
token in its URL-encoded form (`<id>%3A<secret>`). A mask that somebody has to
remember and get right for every command fails sooner or later, so the masking
lives here, in one tested place, and Claude Code calls it on every tool result
(see `hooks` in `.claude/settings.json`).

Three ways to run it:

    some-command | python tools/redact.py
        filter: stdin to stdout with the secrets masked

    python tools/redact.py --count PATH [PATH ...]
        how many secrets each file holds (folders are walked), by kind, with a
        short fingerprint of each distinct value; never prints a value.
        `-` reads stdin. `--loose` adds the guesses (see below).

    python tools/redact.py --hook
        Claude Code hook for PostToolUse and PostToolUseFailure: the event comes
        as JSON on stdin, the answer goes as JSON to stdout.

What counts as a secret:

    exact   the values of the project's `.env`: every variable whose name says
            key, token, secret, password and the like, and any other value that
            looks random. Also URL-encoded, JSON-escaped, in hex and inside
            base64, and by their secret parts. This program reads `.env` itself
            and never prints a value from it.
    strict  things that are secrets by their shape: a Telegram bot token (whole
            or only its secret half), `sk-...` API keys, GitHub tokens, JWTs,
            storage keys, SAS signatures, bearer tokens.
    loose   guesses, used for command and web output but not for the files of
            the project, where they would garble source code:
            `"somethingKey": "value"`, `{"name": "X_TOKEN", "value": ...}`,
            `SOME_TOKEN=value`, 32 hex digits, long random-looking strings.

What it cannot do, so that nobody trusts it too far:

  * A secret of an unknown shape that is not in `.env` and is printed bare
    passes. Do not print such a value: pipe it to where it goes.
  * A value of `.env` shorter than 8 characters is not hidden, and one shorter
    than 12 only if it has both letters and digits (it would hide ordinary
    words too).
  * A token broken by a line break, or glued to other letters, is not seen.
  * As a hook it replaces the result of a call that succeeded. Claude Code does
    not let a hook replace the output of a call that failed; that case is only
    reported, and the secret then has to be replaced.
"""
import base64
import hashlib
import json
import os
import re
import sys
from urllib.parse import quote, urlsplit

MARK = "<hidden:{}>"

# Field names in command output that hold a secret.
SECRET_NAME = re.compile(r"key|token|secret|password|passwd|passphrase|pwd|credential|connection|signature", re.I)
# Variable names in .env: wider, because hiding one value too many costs nothing there.
ENV_SECRET_NAME = re.compile(
    r"key|token|secret|pass|pwd|credential|connection|signature|auth|sas|dsn|private|salt|cookie|cert|webhook", re.I)
# A field that has "key" or "token" in its name and still holds no secret.
PLAIN_NAME = re.compile(
    r"(?:id|ids|name|names|hint|type|ref|refs|url|uri|endpoint|path|version|count|status|source|"
    r"file|files|enabled|usage|expiry|expires|limit|tokens|keywords|board|"
    r"(?:created|updated|expires|deleted|modified|used)_?at|"
    r"(?:row|partition|sort|foreign|cache|idempotency|dedup|public)_?key|publickeytoken)$", re.I)
MIN_EXACT = 8           # shorter values would also hide ordinary words
MIN_ANY = 12            # from this length on a value is hidden whatever it consists of
BLOB = 4096             # one unbroken run of base64 this long is data (a picture), not text

# Tools whose result is the content of a file. For a file of the project the
# loose rules stay off: `api_key = settings.speech_key_2` is code, not a secret.
FILE_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit", "Grep", "Glob"}


def _keep_first(kind):
    return lambda m: m.group(1) + MARK.format(kind)


STRICT = [
    # API calls (/bot123:AA...), file downloads (/file/bot123%3AAA..., also
    # encoded twice as %253A) and the webhook path (/123:AA...). Same shape as
    # the bot's own log filter in app.py.
    ("telegram-token", re.compile(r"(bot)?\d{6,}(?::|%(?:25)*3A)[A-Za-z0-9_-]{30,}", re.I),
     lambda m: (m.group(1) or "") + MARK.format("telegram-token")),
    # The secret half alone: what was left on 2026-12-30 after the id was masked
    # ("bot#%3AAA..."). The A of %3A is a letter, so that case needs its own
    # look-behind; so do the escapes of JSON text (\n, \u003A).
    # Not after "/" or "+": inside the base64 of a picture a run of this length
    # between two such characters is common (three in one session's screenshots).
    ("telegram-token", re.compile(
        r"(?:(?<=%3A)|(?<=%3a)|(?<=%253A)|(?<=%253a)|(?<=\\n)|(?<=\\r)|(?<=\\t)|(?<=\\u003A)|(?<=\\u003a)"
        r"|(?<![A-Za-z0-9_+/-]))AA[A-Za-z0-9_-]{33}(?![A-Za-z0-9_-])"),
     lambda m: MARK.format("telegram-token")),
    ("api-key", re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),
     lambda m: MARK.format("api-key")),
    ("github-token", re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"),
     lambda m: MARK.format("github-token")),
    ("jwt", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
     lambda m: MARK.format("jwt")),
    ("connection-key", re.compile(
        r"\b((?:AccountKey|SharedAccessKey|SharedAccessSignature|SharedSecretValue)=)[A-Za-z0-9+/_%=-]{16,}", re.I),
     _keep_first("connection-key")),
    ("sas-signature", re.compile(r"([?&]sig=)[A-Za-z0-9%+/_=-]{16,}", re.I), _keep_first("sas-signature")),
    ("instrumentation-key", re.compile(r"\b((?:InstrumentationKey|IngestionKey)=)[0-9a-fA-F-]{32,36}"),
     _keep_first("instrumentation-key")),
    ("bearer-token", re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]{24,}", re.I), _keep_first("bearer-token")),
    # 64 random bytes in base64: Azure storage, Service Bus and Cosmos keys.
    # A package lock file holds hashes of the same shape (sha512-...): not those.
    ("azure-key", re.compile(r"(?<![A-Za-z0-9+/])(?<!sha512-)(?<!sha384-)[A-Za-z0-9+/]{86}==(?![A-Za-z0-9+/=])"),
     lambda m: MARK.format("azure-key")),
]

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_JSON_NAMED = re.compile(r'("([^"\n]{0,60})"\s*:\s*")([^"\n]{12,})(")')
# What `az containerapp secret show` and a list of environment variables look
# like: the name of the secret sits in a field next to the value, not on it.
_NAME_VALUE_JSON = re.compile(r'("name"\s*:\s*"([^"\n]{1,80})"\s*,\s*"value"\s*:\s*")([^"\n]{8,})(")', re.I)
_NAME_VALUE_YAML = re.compile(
    r"((?:^|\n)[ \t-]*name:[ \t]*[\"']?([^\s\"']{1,80})[\"']?[ \t]*\r?\n[ \t]*value:[ \t]*[\"']?)([^\s\"']{8,})", re.I)
_ASSIGNED = re.compile(
    r"(?i)(?<![A-Za-z0-9_])((?:[A-Za-z0-9_.-]{0,48}?)(?:key|token|secret|password|passwd|passphrase|pwd|"
    r"credential|connection_?string)[A-Za-z0-9_]*[ \t]*[=:][ \t]*[\"']?)([^\s\"',;]{12,})")
# A table of variables, as PowerShell prints it: the name, spaces, the value.
_TABLE_ROW = re.compile(
    r"(?im)^([ \t]*[A-Za-z0-9_]*(?:key|token|secret|password|passwd|passphrase|pwd|credential|"
    r"connection_?string)[A-Za-z0-9_]*[ \t]{2,})(\S{12,})[ \t]*$")
_LONG = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{40,}(?![A-Za-z0-9_-])")
_BASE64_32 = re.compile(r"(?<![A-Za-z0-9+/])(?<!sha256-)[A-Za-z0-9+/]{43}=(?![A-Za-z0-9+/=])")
# An Azure key of the older kind (Speech, Document Intelligence): 32 hex digits.
# An MD5 or a trace id looks the same and gets hidden with it.
_HEX_32 = re.compile(r"(?<![0-9a-fA-F-])[0-9a-fA-F]{32}(?![0-9a-fA-F-])")
_HEX_LIKE = re.compile(r"[0-9a-fA-F-]+")
_DOTTED_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
_BASE64_ONLY = re.compile(r"(?:data:[\w/+.-]+;base64,)?[A-Za-z0-9+/=_-]+")


def _looks_random(value):
    return (any(c.isdigit() for c in value) and any(c.islower() for c in value)
            and any(c.isupper() for c in value) and not _HEX_LIKE.fullmatch(value))


def _is_code_or_reference(value):
    """`os.getenv("X")`, `${{ secrets.X }}`, `settings.token`: text about a secret."""
    return (any(c in value for c in "()[]{}<>$*|") or not any(c.isdigit() for c in value)
            or _DOTTED_NAME.fullmatch(value) is not None or value.startswith(("http://", "https://")))


# --- the values of .env -----------------------------------------------------

def _closing_quote(text, quote_char):
    position = 0
    while position < len(text):
        if text[position] == "\\":
            position += 2
            continue
        if text[position] == quote_char:
            return position
        position += 1
    return None


def _parse_env(text):
    """(name, value) pairs of a .env file. Where the file can be read in two ways
    (a trailing comment, an escape in quotes) both readings are returned: hiding
    one string too many costs nothing, missing the real value costs a secret."""
    pairs = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, rest = line.split("=", 1)
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export "):].strip()
        rest = rest.strip()
        if rest[:1] in ("\"", "'"):
            quote_char, body = rest[0], rest[1:]
            end = _closing_quote(body, quote_char)
            while end is None and index < len(lines):      # the value goes on to the next line
                body += "\n" + lines[index]
                index += 1
                end = _closing_quote(body, quote_char)
            value = body if end is None else body[:end]
            unescaped = value.replace("\\n", "\n").replace("\\" + quote_char, quote_char).replace("\\\\", "\\")
            pairs += [(name, value), (name, unescaped)]
            pairs += [(name, part.strip()) for part in unescaped.splitlines()]
        else:
            pairs.append((name, rest))                                      # as written
            pairs.append((name, re.split(r"\s+#", rest, maxsplit=1)[0].strip()))   # without a comment
    return pairs


def _env_values(path):
    """{value or secret part of a value: variable name} for one .env file."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            pairs = _parse_env(f.read())
    except OSError:
        return {}
    try:    # the reading of the library the bot itself uses, when it is installed
        from dotenv import dotenv_values
        pairs += [(name, value) for name, value in dotenv_values(path).items() if value]
    except Exception:
        pass
    found = {}
    for name, value in pairs:
        for piece in _secret_parts(name, value):
            found.setdefault(piece, name)
    return found


def _secret_parts(name, value):
    """The strings to hide for one variable: the value, and what is secret inside it."""
    parts = set()
    if ENV_SECRET_NAME.search(name):
        parts.add(value)
    for segment in value.split(";"):            # a connection string: only its secret fields
        key, sep, val = segment.partition("=")
        if sep and ENV_SECRET_NAME.search(key):
            parts.add(val)
    token = re.fullmatch(r"\d{6,}:([A-Za-z0-9_-]{30,})", value)
    if token:                                   # a bot token is also secret without its id
        parts |= {value, token.group(1)}
    if re.match(r"[a-z][a-z0-9+.-]*://", value, re.I):
        try:                                    # an address: a password or a random part in it
            url = urlsplit(value)
            if url.password:
                parts.add(url.password)
            pieces = [p for p in url.path.split("/")] + [p.partition("=")[2] for p in url.query.split("&")]
            parts |= {p for p in pieces if len(p) >= 16 and _mixed(p)}
        except ValueError:
            pass
    elif _mixed(value) and (len(value) >= 32 or (len(value) >= 20 and _looks_random(value))
                            or (len(value) >= 24 and _HEX_LIKE.fullmatch(value))):
        parts.add(value)                        # no telling name, but it looks random
    # A short value counts only with letters and digits in it: a placeholder such
    # as `changeme` under TELEGRAM_API_TOKEN would hide an ordinary word everywhere
    # (132 times in one project's session files, when this rule was missing).
    return {p for p in parts if not p.isdigit() and (len(p) >= MIN_ANY or (len(p) >= MIN_EXACT and _mixed(p)))}


def _mixed(value):
    return (any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
            and not any(c.isspace() for c in value))


def _base64_inside(piece):
    """How the value looks inside a longer base64 text (`user:password` and the
    like): the characters that do not depend on what stands before and after."""
    fragments = set()
    data = piece.encode("utf-8", "replace")
    for shift, skip in ((0, 0), (1, 2), (2, 3)):
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            encoded = encode(b"\0" * shift + data).decode().rstrip("=")
            whole = (shift + len(data)) * 8 // 6
            fragment = encoded[skip:whole]
            if len(fragment) >= 12:
                fragments.add(fragment)
    return fragments


def _spellings(piece):
    """The value as it is, URL-encoded (once and twice, both letter cases of %3A),
    as JSON text, in hex and in base64."""
    lower_hex = lambda text: re.sub(r"%[0-9A-F]{2}", lambda m: m.group(0).lower(), text)
    once = quote(piece, safe="")
    twice = quote(once, safe="")
    spellings = {piece, once, lower_hex(once), twice, lower_hex(twice),
                 json.dumps(piece)[1:-1], json.dumps(piece, ensure_ascii=False)[1:-1]}
    data = piece.encode("utf-8", "replace")
    spellings |= {data.hex(), data.hex().upper()}
    if len(piece) >= 12:
        spellings |= _base64_inside(piece)
    return {s for s in spellings if len(s) >= MIN_EXACT}


class Redactor:
    def __init__(self, project_dir=None, loose=True, env_files=None):
        self.loose = loose
        self.found = {}                         # kind -> how many were hidden
        self.fingerprints = {}                  # kind -> {fingerprint of each distinct value}
        if env_files is None:
            folders = [project_dir, os.environ.get("CLAUDE_PROJECT_DIR"), os.getcwd()]
            env_files = [os.path.join(f, ".env") for f in dict.fromkeys(folders) if isinstance(f, str) and f]
        exact = {}
        for path in env_files:
            for piece, name in _env_values(path).items():
                for spelling in _spellings(piece):
                    exact.setdefault(spelling, name)
        self.exact = sorted(exact.items(), key=lambda item: -len(item[0]))

    def _note(self, kind, value):
        self.found[kind] = self.found.get(kind, 0) + 1
        # The secret half identifies a bot token, with or without the id before it.
        core = re.sub(r"^(?:bot)?\d{6,}(?::|%(?:25)*3[Aa])", "", value)
        self.fingerprints.setdefault(kind, set()).add(hashlib.sha256(core.encode("utf-8", "replace")).hexdigest()[:8])

    def text(self, text):
        """The text with every secret replaced by `<hidden:kind>`."""
        if not isinstance(text, str) or len(text) < MIN_EXACT:
            return text
        if self.loose and "\x1b" in text:       # a colour code right before a secret hides its start
            text = _ANSI.sub("", text)
        for value, name in self.exact:
            if value in text:
                kind = "env " + name
                for _ in range(text.count(value)):
                    self._note(kind, value)
                text = text.replace(value, MARK.format(name))
        for kind, pattern, replacement in STRICT:
            text = pattern.sub(self._counting(kind, replacement), text)
        if self.loose:
            text = _NAME_VALUE_JSON.sub(self._name_value, text)
            text = _NAME_VALUE_YAML.sub(self._name_value, text)
            text = _JSON_NAMED.sub(self._json_named, text)
            text = _ASSIGNED.sub(self._assigned, text)
            text = _TABLE_ROW.sub(self._assigned, text)
            text = _LONG.sub(self._long, text)
            guess = self._counting("random-string", lambda m: MARK.format("random-string"))
            text = _BASE64_32.sub(guess, text)
            text = _HEX_32.sub(guess, text)
        return text

    def _counting(self, kind, replacement):
        def swap(match):
            self._note(kind, match.group(0))
            return replacement(match)
        return swap

    def _name_value(self, m):
        name, value = m.group(2), m.group(3)
        if not SECRET_NAME.search(name) or PLAIN_NAME.search(name) or value.startswith("<hidden:"):
            return m.group(0)
        self._note("named-value", value)
        return m.group(1) + MARK.format("named-value") + (m.group(4) if m.lastindex >= 4 else "")

    def _json_named(self, m):
        name, value = m.group(2), m.group(3)
        if (not SECRET_NAME.search(name) or PLAIN_NAME.search(name) or " " in value
                or value.startswith(("<hidden:", "$", "***", "http://", "https://"))):
            return m.group(0)
        self._note("named-value", value)
        return m.group(1) + MARK.format("named-value") + m.group(4)

    def _assigned(self, m):
        head, value = m.group(1), m.group(2)
        name = re.split(r"[ \t]*[=:]", head.strip().rstrip("\"'"))[0].strip()
        if PLAIN_NAME.search(name) or value.startswith("<hidden:") or _is_code_or_reference(value):
            return m.group(0)
        self._note("named-value", value)
        return head + MARK.format("named-value")

    def _long(self, m):
        value = m.group(0)
        if not _looks_random(value):
            return value
        self._note("random-string", value)
        return MARK.format("random-string")

    def _without_guesses(self, node):
        was, self.loose = self.loose, False
        try:
            return self.walk(node)
        finally:
            self.loose = was

    def walk(self, node, picture=False):
        """A JSON value of any shape with the same shape and every string masked."""
        if isinstance(node, str):
            data = len(node) > BLOB and _BASE64_ONLY.fullmatch(node[:BLOB]) is not None
            if (picture or data) and self.loose:        # data: no guessing inside it
                return self._without_guesses(node)
            return self.text(node)
        if isinstance(node, list):
            return [self.walk(item, picture) for item in node]
        if isinstance(node, dict):
            picture = picture or node.get("type") == "image" or node.get("isImage") is True
            return {key: self.walk(value, picture) for key, value in node.items()}
        return node

    def reset(self):
        self.found, self.fingerprints = {}, {}

    def summary(self):
        return ", ".join(f"{kind} x{count}" for kind, count in sorted(self.found.items()))

    def certain(self):
        """Kinds that are secrets for sure, as opposed to guesses."""
        return {k: v for k, v in self.found.items() if k not in ("named-value", "random-string")}


# --- command line -----------------------------------------------------------

def _read_stdin():
    return sys.stdin.buffer.read().decode("utf-8", errors="replace")


def _print(text):
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
    sys.stdout.buffer.flush()


def run_filter():
    _print(Redactor().text(_read_stdin()))


def run_count(paths, loose):
    files = []
    for path in paths:
        if path == "-" or os.path.isfile(path):
            files.append(path)
        else:
            for folder, _, names in os.walk(path):
                files.extend(os.path.join(folder, n) for n in names)
    total = {}
    redactor = Redactor(loose=loose)
    for path in files:
        redactor.reset()
        try:
            if path == "-":
                redactor.text(_read_stdin())
            else:
                with open(path, encoding="utf-8", errors="replace") as f:
                    redactor.text(f.read())
        except OSError:
            _print(f"cannot read: {path}\n")
            continue
        if not redactor.found:
            continue
        _print(f"{path}\n")
        for kind, count in sorted(redactor.found.items()):
            prints = sorted(redactor.fingerprints[kind])
            shown = " ".join(prints[:6]) + (" ..." if len(prints) > 6 else "")
            _print(f"    {kind}: {count} found, {len(prints)} distinct ({shown})\n")
            entry = total.setdefault(kind, [0, set()])
            entry[0] += count
            entry[1] |= redactor.fingerprints[kind]
    _print(f"\n{len(files)} files read.\n")
    if not total:
        _print("No secrets found.\n")
    for kind, (count, prints) in sorted(total.items()):
        _print(f"total {kind}: {count} found, {len(prints)} distinct ({' '.join(sorted(prints)[:8])})\n")


def _blank(node, notice, key=None):
    """The same shape with every text replaced by the notice. A `type` field is
    kept: Claude Code tells the kinds of a result apart by it, and drops a
    replacement of another shape in favour of the original."""
    if isinstance(node, str):
        return node if key == "type" or not node else notice
    if isinstance(node, list):
        return [_blank(item, notice) for item in node]
    if isinstance(node, dict):
        return {k: _blank(value, notice, k) for k, value in node.items()}
    return node


def _inside(path, folder):
    try:
        path, folder = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(folder))
        return os.path.commonpath([path, folder]) == folder
    except (ValueError, TypeError):
        return False


def _is_project_file(event):
    """True when the result is the content of a file of the project (source code).
    A saved command output or a log somewhere else gets all the rules."""
    if event.get("tool_name") not in FILE_TOOLS:
        return False
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    project = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd")
    if not isinstance(project, str) or not project:
        return False
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if not isinstance(path, str) or not path:
        return True                              # a search with no path runs in the project
    return _inside(path if os.path.isabs(path) else os.path.join(project, path), project)


def run_hook():
    try:
        event = json.loads(_read_stdin())
        if not isinstance(event, dict):
            raise ValueError("not an object")
    except ValueError:
        _print(json.dumps({"systemMessage": "redact.py: could not read the hook input; "
                                            "this tool result was NOT checked for secrets."}))
        return
    tool = str(event.get("tool_name") or "")
    if event.get("hook_event_name") == "PostToolUse":
        try:
            cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None
            redactor = Redactor(project_dir=cwd, loose=not _is_project_file(event))
            clean = redactor.walk(event.get("tool_response"))
        except Exception as error:
            # If the check itself breaks, the result is withheld, not passed on unchecked.
            notice = f"[redact.py failed ({type(error).__name__}); this result was withheld]"
            _print(json.dumps({
                "systemMessage": f"redact.py failed on the result of {tool}; the result was withheld from the chat.",
                "hookSpecificOutput": {"hookEventName": "PostToolUse",
                                       "updatedToolOutput": _blank(event.get("tool_response"), notice)}}))
            return
        if not redactor.found:
            return
        answer = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": clean}}
        if redactor.certain():
            note = f"redact.py hid secrets in the result of {tool}: {redactor.summary()}."
            answer["hookSpecificOutput"]["additionalContext"] = (
                note + " They did not reach the conversation. Do not try to get them another way.")
            answer["systemMessage"] = note + " They did not reach the chat."
        _print(json.dumps(answer))
    elif event.get("hook_event_name") == "PostToolUseFailure":
        # The text of a failed call cannot be replaced by a hook: it has already
        # reached the conversation. All that is left is to say so at once.
        try:
            cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None
            redactor = Redactor(project_dir=cwd)
            redactor.text(str(event.get("error") or ""))
        except Exception:
            _print(json.dumps({"systemMessage": f"redact.py failed on the output of a FAILED {tool} call; "
                                                "that output was NOT checked for secrets."}))
            return
        if redactor.certain():
            note = (f"redact.py: the output of a FAILED {tool} call held secrets ({redactor.summary()}). "
                    "A hook cannot hide the output of a failed call, so they are in the conversation now.")
            _print(json.dumps({
                "systemMessage": note + " Replace those secrets.",
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUseFailure",
                    "additionalContext": note + " Do not repeat them. Tell the user plainly which kind "
                                                "of secret it was and that it has to be replaced."}}))


def main(argv):
    try:
        if "--hook" in argv:
            run_hook()
        elif "--count" in argv:
            paths = [a for a in argv if a not in ("--count", "--loose")]
            run_count(paths or ["-"], loose="--loose" in argv)
        else:
            run_filter()
    except Exception as error:   # never a traceback: its text could carry the input
        sys.stderr.write(f"redact.py failed: {type(error).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
