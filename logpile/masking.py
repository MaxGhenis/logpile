"""Replace keys and passwords in text that Logpile's commands print.

Old sessions can hold credentials that still work. ``search``, ``search --raw``,
``show`` and ``logpile mask`` put everything they print through ``mask`` first,
before any text is cut, so that no half of a key gets through. There is no switch
to turn it off, and if masking fails, nothing is printed.

It knows credentials by their shape: the publish review's rules for secrets, more
prefixes, and what stands next to a word such as "password". JSON is masked value
by value and stays JSON. A key without a typical shape in the middle of ordinary
text gets through. So does a password made of plain words, unless it stands next
to such a word. Only replacing a key makes it safe.
"""

from __future__ import annotations

import json
import re
from array import array
from collections.abc import Callable, Iterator
from typing import Any

from .publish import (
    _BEARER_RULE,
    _CREDENTIAL_ASSIGNMENT_RULE,
    _HIGH_ENTROPY_RULE,
    _PATTERN_RULES,
    _PRIVATE_KEY_BLOCK_RULE,
    _REGISTRY_ASSIGNMENT_RULE,
)

MASK = "[MASKED]"
Range = tuple[int, int]


class MaskingError(RuntimeError):
    """Masking failed. Says nothing about the text."""

    def __init__(self) -> None:
        super().__init__("Keys couldn't be masked, so nothing is shown.")


# --- Is it a key or a word? ---

_WORD = re.compile(
    r"[A-Z]?[a-z]{1,20}[0-9]{0,2}|[A-Z]{1,20}[0-9]{0,2}|[0-9]{1,8}|[0-9]{1,3}[a-z]{1,2}"
)
# In code: accessToken, with humps of three letters or more, but not aQxZrTyU.
_CAMEL = re.compile(
    r"[A-Z]?[a-z]{1,20}(?:[A-Z][a-z]{2,20}|[A-Z]{2,5}\b)+[0-9]{0,2}|[A-Z]{2,5}[a-z]{3,20}"
)
_HEX = re.compile(r"[0-9a-f]{4,64}|[0-9]{2}T[0-9]{2}")
_SEPARATORS = re.compile(r"[^A-Za-z0-9]+")
_NUMBER = re.compile(
    r"[-+]?[0-9][0-9_.,]*(?:[eE][-+]?[0-9]+)?[kKMGTB%]{0,3}|true|false|null|None"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9:.]+(?:Z|[-+][0-9:]+)?)?"
)


def _plain(text: str, *, code: bool = True, hexadecimal: bool = False) -> bool:
    """Only words, small numbers and what joins them (and hashes, if asked)?"""
    return all(
        not piece
        or _WORD.fullmatch(piece)
        or (code and _CAMEL.fullmatch(piece))
        or (hexadecimal and _HEX.fullmatch(piece))
        for piece in _SEPARATORS.split(text)
    )


# --- Keys with a known beginning ---

# Vendors document these prefixes, but rarely the length, so the body is generous.
_BODY = r"[A-Za-z0-9_-]+(?:\.+[A-Za-z0-9_-]+){0,5}"
_PREFIXED = re.compile(
    r"(?:(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2})|(?<=%25[0-9A-Fa-f]{2})|(?<=[0-9]m))"
    r"(?:sk-(?:ant-|proj-|svcacct-|admin-|None-|or-v1-)?|(?:sk|rk)_(?:live|test)_"
    r"|sk_(?=[0-9a-f]{12})|whsec_|gh[pousr]_|github_pat_|gl(?:pat|rt|dt|cbt|ptt)-"
    r"|hf_(?:oauth_)?|api_org_|sb_secret_|sbp_|cf(?:at|ut|k|oat)_|xox[a-z]-|xapp-"
    r"|AKIA|ASIA|AIza|ya29\.|GOCSPX-|npm_|pypi-|ntn_|lin_api_|gsk_|xai-|pplx-|SG\."
    r"|do[por]_v1_|shp(?:at|ca|pa|ss)_|dapi(?=[0-9a-f])|sntry[su]_|lsv2_(?:pt|sk)_"
    r"|napi_|npg_|a[ks]-(?=[A-Za-z0-9]{20})|SK(?=[0-9a-f]{32})|sq0(?:atp|csp)-|EAAA|(?:fc|key)-(?=[0-9a-f]{12})|pat(?=[A-Za-z0-9]{14}\.)|(?=eyJ)"
    r"|(?=[MNO][A-Za-z0-9_-]{23,25}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27}))"
    # Telegram; its address has "bot" right in front.
    r"|(?<![0-9])[0-9]{8,10}(?::|%3[Aa])(?=AA)"
    r"|\bhooks\.slack\.com/services/(?:[A-Z0-9]+/){0,2}"
    r"|\bdiscord(?:app)?\.com/api/webhooks/[0-9]+/)"
    rf"(?P<body>(?:{_BODY})?)"
)
# A narrow window or an editor wraps a key; the search index makes a space of that.
# In front of the next line may stand a line number or the sign of a quote or diff.
_WRAPPED = re.compile(
    r"(?:(?:[ \t]*[\\|│┃]?[ \t]*\r?\n[ \t]*){1,2}"
    r"(?:[>|│┃+#*-][ \t]*|[0-9]{1,6}(?:→|\t|[:|][ \t]?|[ \t]+))?|[ \t]{1,4})"
    rf"(?P<body>{_BODY})"
)


def _prefixed(text: str) -> Iterator[Range]:
    done = 0
    for match in _PREFIXED.finditer(text):
        if match.start() < done:
            continue  # Part of the last one, whose lines it would follow again.
        body, end = [match["body"]], match.end()
        # The next line may just as well be ordinary text.
        while (more := _WRAPPED.match(text, end)) and not _plain(
            more["body"], code=False
        ):
            body.append(more["body"])
            end = done = more.end()
        key = "".join(body)
        if len(key) >= 8 and (
            re.search(r"[A-Za-z0-9]{20}", key) or not _plain(key, code=False)
        ):
            yield match.start(), end


# --- Private keys ---

_KEY_BEGINS = re.compile(r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY(?: BLOCK)?-----")
_KEY_ENDS = re.compile(r"-----END [A-Z0-9 ]{0,64}(?:-----)?")
_KEY_LENGTH = 64 * 1024
_KEY_PART = re.compile(r"[A-Za-z0-9+/]{40}")
_ROW_START = (
    r"\s*(?:[\w./-]{1,200}:[0-9]{1,6}[:-])?"
    r"(?:[>|│┃+#*\"'-][ \t]*|[0-9]{1,6}(?:→|\t|[:|][ \t]?|[ \t]+))?"
)
_ROW_END = r"(?:\\n)?[ \t]*[|│┃\"',]{0,2}"
_KEY_HEADER = rf"(?:{_ROW_START}[A-Za-z-]{{1,40}}: [^\n]{{0,200}}(?=\n)){{0,8}}"
_KEY_ROW = rf"{_ROW_START}[A-Za-z0-9+/]{{12,}}={{0,2}}{_ROW_END}"
_KEY_ROWS = re.compile(
    rf"{_ROW_END}{_KEY_HEADER}(?P<rows>(?:{_KEY_ROW})+(?:\s*[A-Za-z0-9+/]+={{0,2}}\s*\Z)?)"
)


def _private_keys(text: str) -> Iterator[Range]:
    done = 0
    for match in _KEY_BEGINS.finditer(text):
        if match.start() < done:
            continue
        rows = _KEY_ROWS.match(text, match.end())
        end = _KEY_ENDS.search(text, match.end(), match.end() + _KEY_LENGTH)
        # The lines may begin with anything, but a mere mention has no key in between.
        if end and not rows and not _KEY_PART.search(text, match.end(), end.start()):
            end = None
        # Without its end, the rows are what is left.
        done = end.end() if end else rows.end() if rows else match.end()
        yield match.start(), done


# --- What stands next to a telling word ---

_PASSWORD = (
    r"passw(?:or)?ds?|passphrases?|passcodes?|pwd|(?<=[_-])pass(?![A-Za-z])"
    r"|(?<![A-Za-z])pass(?=[\"']?=)"
)
_SECRET_WORD = (
    rf"(?:{_PASSWORD}|tokens?|secrets?|credentials?|webhook[ _-]?url|authorization|cookies?|(?<![A-Za-z])auth(?![A-Za-z])"
    r"|(?:api|access|private|secret|auth|account|service|signing|encryption|app)"
    r"[ _-]?keys?)"
)
_IS_PASSWORD = re.compile(rf"(?i){_PASSWORD}|\Apass")
_NOT_A_SECRET = (
    r"(?:count|type|name|file|path|dir|id|ids|url|uri|length|limit|budget|usage|index"
    r"|expir\w*|ttl|policy|manager|store|error|class|field|prompt|hint|reset|required)"
)
# token_prod and api_key_2, but not token_count.
_NAME = (
    rf"(?P<name>{_SECRET_WORD}[0-9]{{0,3}}(?![A-Za-z])"
    rf"(?:[_-](?!{_NOT_A_SECRET}(?![A-Za-z0-9]))[A-Za-z0-9]{{1,32}}){{0,3}})"
)
_SECRET_NAME = re.compile(rf"(?i)[\w .:/-]{{0,80}}?{_NAME}|pass")
# In a list: an option, or the name alone.
_LIST_NAME = re.compile(rf"(?i)[\w.-]{{0,80}}?{_NAME}:?|pass")
_QUOTED = r"(?P<quote>[\"'`])(?P<quoted>(?:(?!(?P=quote))[^\\\n]|\\.){1,8192}+)"
_ASSIGNED = re.compile(
    rf"(?i){_NAME}[\"'`*]{{0,3}}\]?(?:[ \t]{{0,8}}\[[^\]\n]{{0,40}}\])?"
    r"(?P<gap>\s{0,64}(?::[ \t]{0,4}[A-Za-z_.\[\]| ]{1,40}?=|:=|=>|->|→|[:=|>]|%3[DA]|[ \t]{2,16}(?=[^ \t])|\t)"
    r"[*`]{0,3}\s{0,64})(?:(?:Bearer|Basic|Token|Key|ApiKey)\s+)?"
    rf"(?:[bfru]?{_QUOTED}|(?P<bare>[^\s\"'`,;<>|&]{{4,}}+))"
)
# A line of a settings file: everything after the sign belongs to the value.
_LINE = re.compile(
    rf"(?im)^[ \t]*(?:export[ \t]+|-[ \t]+)?[A-Za-z0-9_.-]{{0,64}}?{_NAME}"
    r"[ \t]*[:=][ \t]*(?P<bare>[^\s\"'`][^\s]{5,}+)[ \t]*$"
)
_PAIRS = (
    # get("API_KEY", "...") and setenv("API_KEY", "...")
    re.compile(rf"(?i){_NAME}(?P<later>[\"'])\s{{0,16}},\s{{0,16}}{_QUOTED}"),
    # pass: "..." and, alone on a line, pass: ...; but not "pass: 1243 tests"
    re.compile(rf"(?i)(?<![A-Za-z])(?P<name>pass)[\"']?\s{{0,8}}:\s{{0,8}}{_QUOTED}"),
    re.compile(
        r"(?im)^[ \t]*(?P<name>pass)(?P<later>:)[ \t]+(?P<bare>[^\s\"'`]{6,}+)[ \t]*$"
    ),
    # name: API_KEY / value: ...
    re.compile(
        rf"(?i)\bname[\"']?:[ \t]*[\"']?[\w.-]{{0,64}}?{_NAME}[\"']?,?\s{{1,64}}"
        rf"[\"']?value[\"']?:[ \t]*(?:{_QUOTED}|(?P<bare>[^\s\"']\S{{3,}}+))"
    ),
    # .pgpass: host:port:database:user:password
    re.compile(
        r"(?m)^[ \t]*(?=[^\s:]*[A-Za-z*])(?![0-9-]+T)[\w.*-]{1,128}:(?:[0-9]{2,5}|\*):[^:\s]{1,64}:[^:\s]{1,64}(?P<name>:)"
        r"(?P<bare>\S{4,}+)[ \t]*$"
    ),
    # `API_KEY` / token `...` / password for me: ... / the password is ...
    re.compile(
        rf"(?i){_NAME}[`*]{{0,3}}\s(?:`(?P<quoted>[^`\n]{{4,4096}})`"
        r"|(?:for [^\s:]{1,64}:|(?P<later>is|was|to))\s{1,8}[\"'`]?(?P<bare>[^\s\"'`]{6,}+))"
    ),
    # <key>Password</key><string>...</string> and key="ApiKey" value="..."
    re.compile(
        rf"(?i){_NAME}</key>\s{{0,64}}<string>(?P<bare>[^<\n]{{4,4096}})</string>"
    ),
    re.compile(rf"(?i){_NAME}[\"']\s{{1,16}}value\s{{0,4}}=\s{{0,4}}{_QUOTED}"),
    # ENV API_KEY ... and gh secret set API_KEY --body ...
    re.compile(
        rf"\b(?:ENV|setenv|set)[ \t]{{1,8}}(?i:[\w.-]{{0,64}}?{_NAME})[ \t]{{1,8}}"
        rf"(?:(?:--body|-b)[ =]{{1,4}})?(?:{_QUOTED}|(?P<bare>[^\s\"'`-][^\s\"'`]{{3,}}+))"
    ),
    re.compile(
        r"(?i)\blogin\s{1,16}\S{1,256}\s{1,16}(?P<name>password)\s{1,16}(?P<bare>\S{4,}+)"
    ),
)
# The rest of a command, over "\" at the end of a line and past quoted addresses.
_REST = r"(?:'[^'\n]{0,2000}'|\"[^\"\n]{0,2000}\"|\\\r?\n|[^\n;|&'\"]){0,400}?"
_OPTIONS = (
    re.compile(
        rf"(?i)(?<![\w-])--?[a-z0-9-]{{0,40}}?{_NAME}[ \t=]{{1,8}}"
        rf"(?:{_QUOTED}|(?P<bare>[^\s\"'`;|&<>-][^\s\"'`;|&<>]{{3,}}+))"
    ),
    # macOS keychain: -w and -p take the password itself.
    re.compile(
        rf"\bsecurity\b(?=\s){_REST}\s-[A-Za-z]{{0,8}}(?P<name>[pPwk])[ \t]{{0,8}}"
        rf"(?:{_QUOTED}|(?P<bare>[^\s\"'`;|&<>)-][^\s\"'`;|&<>)]{{3,}}+))"
    ),
    re.compile(
        rf"\bsshpass\s+-(?P<name>p)[ \t]{{0,8}}(?:{_QUOTED}|(?P<bare>[^\s\"'`]{{4,}}+))"
    ),
    re.compile(
        rf"\bdocker\s+login\b(?=\s){_REST}\s-(?P<name>p)[ \t]{{1,8}}"
        rf"(?:{_QUOTED}|(?P<bare>[^\s\"'`;|&<>-][^\s\"'`;|&<>]{{3,}}+))"
    ),
    # mysql takes the word after "-p " as the database.
    re.compile(
        rf"\b(?:mysql\w*|mariadb[\w-]*)\b(?=\s){_REST}\s-(?P<name>p)"
        rf"(?:{_QUOTED}|(?P<bare>[^\s\"'`;|&<>-][^\s\"'`;|&<>]{{3,}}+))"
    ),
    re.compile(
        rf"\bredis-cli\b(?=\s){_REST}\s-(?P<name>a)[ \t]{{1,8}}"
        rf"(?:{_QUOTED}|(?P<bare>[^\s\"'`;|&<>-][^\s\"'`;|&<>]{{3,}}+))"
    ),
    re.compile(
        rf"\bhttps?(?=\s){_REST}\s--?(?P<name>a)(?:uth)?[ \t=]{{1,8}}"
        r"[\"']?[^\s:\"']{0,128}:(?P<bare>[^\s\"']{3,}+)"
    ),
    re.compile(
        rf"\bcurl\b(?=\s){_REST}\s(?:-[A-Za-z]{{0,8}}|--)(?P<name>u(?:ser)?)[ \t=]{{0,8}}"
        r"[\"']?[^\s:\"']{0,128}:(?P<bare>[^\s\"']{3,}+)"
    ),
)
_COMMAND_PASSWORD = frozenset({"p", "P", "w", "k", "u", "user", "a"})
# Whole values that only stand for a secret, and the beginnings of such in code.
_PLACEHOLDER = re.compile(
    r"\$\{?[A-Za-z_]\w*\}?|\$[({].*|\{\{.*|\{[A-Za-z_][\w.]*\}?|%[A-Za-z_]\w*%|%\(\w+\)s|%s"
    r"|:[a-z_]+|<[A-Za-z][\w -]*>?|\[MASKED\]?.*|\*{3,}|\.{3,}|[xX]{4,}|[A-Z][A-Z_]*"
    r"|(?i:none|null|undefined|true|false|string|str|text|bool|required|optional)"
    r"|(?i:your[ _-].*)|https?://.*",
    re.DOTALL,
)
_OPENS = re.compile(r"\$[({]|\{\{|\[MASKED|https?://")
_CODE = re.compile(r"[A-Za-z_][\w]*[.(\[]")


def _secret(name: str, value: str, *, near: bool = True, code: bool = False) -> bool:
    """Is this value a secret, next to this telling name?

    ``near``: right beside it, where a password may be any word. ``code``: without
    quotes, where it may be a variable or a call.
    """
    value = value.strip().rstrip(";,")
    if len(value) < 4:
        return False
    if name.lower() == "pass" and " " in value:
        return False  # "pass": "12 of 14"
    if value.startswith("http") and name.lower().startswith("webhook"):
        return not _plain(value)
    plain = _plain(value)
    if _PLACEHOLDER.fullmatch(value) and (plain or _OPENS.match(value)):
        return False
    if near and (name in _COMMAND_PASSWORD or _IS_PASSWORD.search(name)):
        # password=password and config.password are code.
        return not (
            plain and (_IS_PASSWORD.search(value) or (code and _CODE.match(value)))
        )
    return not (plain or _NUMBER.fullmatch(value))


# A quote that closes, in JSON, and not one that opens.
_AFTER_QUOTE = re.compile(r"[,:]\s*[\"'{\[]|[,:]\s|[}\]](?:[,}\]\s]|\Z)|\s")


def _next_to_words(text: str) -> Iterator[Range]:
    for regex in (_ASSIGNED, _LINE, *_PAIRS, *_OPTIONS):
        for match in regex.finditer(text):
            groups = match.groupdict()
            if quoted := groups.get("quoted"):
                if not _AFTER_QUOTE.match(quoted) and _secret(
                    match["name"], quoted, near=not groups.get("later")
                ):
                    yield match.span("quoted")
                continue
            start, end = match.span("bare")
            while end > start and text[end - 1] in ",;)]}\\":
                end -= 1
            gap = groups.get("gap") or ""
            value = text[start:end]
            in_json = text[match.end("name") : match.end("name") + 1] in ('"', "'")
            if in_json and _NUMBER.fullmatch(value):
                continue
            beside = not gap or (bool(gap.strip(" \t")) and "\n" not in gap)
            beside = beside and not groups.get("later")
            if not _secret(match["name"], value, near=beside, code=True):
                continue
            # The rest of a long key may stand alone in the next line.
            while (
                end - start >= 16
                and (more := _WRAPPED.match(text, end))
                and "\n" in more[0]
                and len(more["body"]) >= 6
                and not _plain(more["body"], code=False, hexadecimal=True)
                and text[more.end() : more.end() + 1] in ("", "\n", "\r", '"', "'")
            ):
                end = more.end()
            yield start, end


_ADDRESS = re.compile(
    r"\b(?P<scheme>[A-Za-z][A-Za-z0-9+.-]{1,31})://[^\s:/@\"'<>]{0,128}:"
    r"(?P<secret>[^\s\"'<>]{1,4096})@(?=[^\s@/\"'<>?#])"
)
# Its end was cut off before the host.
_CUT_ADDRESS = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]{1,31}://[^\s:/@\"'<>\[]{0,128}:"
    r"(?P<secret>[^\s\"'<>@]{3,4096})\Z"
)
_PORT = re.compile(r"[0-9]{1,5}(?:[/?#]|\Z)")


def _addresses(text: str) -> Iterator[Range]:
    for match in _ADDRESS.finditer(text):
        web = match["scheme"].lower() in {"http", "https", "ws", "wss"}
        if not (web and _PORT.match(match["secret"])):
            yield match.span("secret")
    if (cut := _CUT_ADDRESS.search(text)) and not _PORT.match(cut["secret"]):
        yield cut.span("secret")


# --- All of it ---

_SECRET_RULES = tuple(
    rule
    for rule in _PATTERN_RULES
    if rule.category == "secret" and rule is not _PRIVATE_KEY_BLOCK_RULE
)
_NEXT_TO_WORDS = (_CREDENTIAL_ASSIGNMENT_RULE, _REGISTRY_ASSIGNMENT_RULE, _BEARER_RULE)
# Ids that open nothing, and documents' ids in addresses.
_KNOWN_ID = re.compile(
    r"(?:dpl|prj|team|chatcmpl|cmpl|msg|toolu|call|resp|req|run|file|asst|thread|rs|fc|session)"
    r"[_-]|sha[0-9]{3}-"
)
# "integrity": "sha512-..." and go.sum's h1:
_CHECKSUM = re.compile(r"(?:\bsha[0-9]{3}-|\bh1:)[A-Za-z0-9+/=]*\Z")
_REST_OF_KEY = re.compile(r"[A-Za-z0-9_+/=.-]*+")


def _found(text: str) -> Iterator[Range]:
    for rule in _SECRET_RULES:
        for match in rule.regex.finditer(text):
            if rule.validator is not None and not rule.validator(match):
                continue
            start, end = match.span(rule.secret_group)
            value = text[start:end]
            if rule in _NEXT_TO_WORDS and (_plain(value) or _NUMBER.fullmatch(value)):
                continue
            if rule is _HIGH_ENTROPY_RULE and (
                _plain(value, hexadecimal=True)
                or _KNOWN_ID.match(value)
                or text.endswith(("/d/", "/folders/"), 0, start)
                or _CHECKSUM.search(text, max(0, start - 128), start)
            ):
                continue
            # The publish rules stop at a length; the rest is still the key.
            if end - start >= 250 and (rest := _REST_OF_KEY.match(text, end)):
                end = rest.end()
            yield start, end
    yield from _prefixed(text)
    yield from _private_keys(text)
    yield from _addresses(text)
    yield from _next_to_words(text)


# What a terminal takes as colour, cursor or title, with ESC itself or written out.
_TERMINAL = (
    r"(?:\[[0-?]{0,32}[ -/]{0,4}[@-~]|[()][A-Z0-9]|[=>78]"
    r"|\][^\x07\x1b\\]{0,500}(?:\x07|\x1b\\|\\{1,4}(?:u0007|x07|a)))"
)
_ESCAPE = re.compile(
    rf"\x1b{_TERMINAL}|\\+(?:(?:u001[bB]|x1[bB]|033|e){_TERMINAL}"
    r"|u(?P<code>[0-9A-Fa-f]{4})|(?P<one>.)|\Z)",
    re.DOTALL,
)


def _unescape(match: re.Match[str]) -> str:
    if match["code"]:
        return chr(int(match["code"], 16))
    one = match["one"] or ""
    return {"n": "\n", "r": "\r", "t": "\t"}.get(one, one)


class _View:
    """Text with some matches replaced, and the way back to the places in it."""

    def __init__(
        self, text: str, regex: re.Pattern[str], new: Callable[[re.Match[str]], str]
    ) -> None:
        pieces: list[str] = []
        self.starts, self.ends = array("q"), array("q")
        cursor = 0
        for match in regex.finditer(text):
            self._keep(pieces, text, cursor, match.start())
            put = new(match)
            pieces.append(put)
            self.starts.extend([match.start()] * len(put))
            self.ends.extend([match.end()] * len(put))
            cursor = match.end()
        self._keep(pieces, text, cursor, len(text))
        self.text = "".join(pieces)

    def _keep(self, pieces: list[str], text: str, start: int, end: int) -> None:
        pieces.append(text[start:end])
        self.starts.extend(range(start, end))
        self.ends.extend(range(start + 1, end + 1))

    def back(self, span: Range) -> Range:
        return self.starts[span[0]], self.ends[span[1] - 1]


def _between_escapes(text: str, span: Range) -> Range:
    """Leave ``\\n`` or ``\\"`` whole at either end, or JSON would break.

    Text that was escaped twice has more backslashes, so their number says nothing.
    """
    start, end = span
    if start and text[start - 1] == "\\":
        start += 5 if text[start] in "uU" else 1
    return start, start + len(text[start:end].rstrip("\\"))


def _ranges(text: str) -> list[Range]:
    """Every place to mask, in order and without overlaps."""
    found = [span for span in _found(text) if span[0] < span[1]]
    if "\\" in text or "\x1b" in text:
        found = [_between_escapes(text, span) for span in found]
        view = _View(text, _ESCAPE, _unescape)
        found += [view.back(span) for span in _found(view.text) if span[0] < span[1]]
    merged: list[Range] = []
    for start, end in sorted(span for span in found if span[0] < span[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged


def _replace(text: str, ranges: list[Range]) -> str:
    pieces, cursor = [], 0
    for start, end in ranges:
        pieces += text[cursor:start], MASK
        cursor = end
    return "".join([*pieces, text[cursor:]])


# --- Structures ---


class _TwiceError(ValueError):
    pass


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object with a name twice would lose the first one."""
    found = dict(pairs)
    if len(found) < len(pairs):
        raise _TwiceError
    return found


def _finite(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError  # It would be written as Infinity, which isn't JSON.
    return value


def _as_json(text: str) -> str | None:
    """JSON with its values masked, or None if this isn't JSON."""
    inner = text.strip("\ufeff \t\r\n")
    if inner[:1] + inner[-1:] not in ("{}", "[]", '""'):
        return None
    try:
        before = json.loads(inner, object_pairs_hook=_once, parse_float=_finite)
        after = _mask_values(before)
    except (ValueError, RecursionError):
        return None  # Not JSON, or nested too deeply: masked as text.
    if after == before:
        return text
    put = json.dumps(after, ensure_ascii=inner.isascii())
    if not put.isascii() and any("\ud800" <= sign <= "\udfff" for sign in put):
        put = json.dumps(after)  # Half an emoji can only be written escaped.
    start = text.index(inner)
    return text[:start] + put + text[start + len(inner) :]


_LINES = re.compile(r"[^\n]*\n|[^\n]+")
# rg and grep put the file and the line in front.
_IN_FRONT = re.compile(r"[^{\[\"\s]{1,1024}:[ \t]*(?=[{\[])")


def _json_line(line: str) -> str | None:
    if (done := _as_json(line)) is not None:
        return done
    front = _IN_FRONT.match(line)
    if front is None or (done := _as_json(line[front.end() :])) is None:
        return None
    return _replace(front[0], _ranges(front[0])) + done


def _mask(text: str) -> str:
    if (whole := _as_json(text)) is not None:
        return whole
    if not ("{" in text or "[" in text):
        return _replace(text, _ranges(text))
    # JSON lines one by one; what lies between them together, for wrapped keys.
    pieces: list[str] = []
    between: list[str] = []
    for line in _LINES.findall(text):
        if (done := _json_line(line)) is None:
            between.append(line)
            continue
        rest = "".join(between)
        pieces += _replace(rest, _ranges(rest)), done
        between = []
    rest = "".join(between)
    return "".join([*pieces, _replace(rest, _ranges(rest))])


def _under_name(name: str, value: Any, *, near: bool = True) -> Any:
    """What stands under a telling name, at any depth."""
    if isinstance(value, str):
        # A description of a password isn't one.
        if not near and " " in value.strip():
            return _mask(value)
        return MASK if _secret(name, value, near=near) else _mask(value)
    if isinstance(value, dict):
        return _named(
            {
                key: _under_name(
                    key if _telling(key) else name, item, near=_telling(key)
                )
                for key, item in value.items()
            }
        )
    if isinstance(value, list | tuple):
        return [_under_name(name, item, near=near) for item in value]
    return value


def _telling(name: Any) -> bool:
    return isinstance(name, str) and _SECRET_NAME.fullmatch(name) is not None


def _named(values: dict[Any, Any]) -> dict[Any, Any]:
    """The same object with masked names, each still its own."""
    result: dict[Any, Any] = {}
    number = 1
    for key, item in values.items():
        name = shown = _mask(key) if isinstance(key, str) else key
        while name in result:
            number += 1
            name = f"{shown} {number}"
        result[name] = item
    return result


def _mask_dict(value: dict[Any, Any]) -> dict[Any, Any]:
    # {"name": "API_KEY", "value": "..."}
    called = next(
        (
            value[key]
            for key in ("name", "key", "variable", "header")
            if _telling(value.get(key))
        ),
        None,
    )
    return _named(
        {
            key: _under_name(key, item)
            if _telling(key)
            else _under_name(called, item)
            if called is not None and key in ("value", "val", "content", "default")
            else _mask_values(item)
            for key, item in value.items()
        }
    )


def _mask_list(values: list[Any]) -> list[Any]:
    """In an argument list, an option and its value stand in different entries."""
    masked = [_mask_values(value) for value in values]
    for index, name in enumerate(values[:-1]):
        after = values[index + 1]
        if (
            isinstance(name, str)
            and isinstance(after, str)
            and _LIST_NAME.fullmatch(name)
            and _secret(name, after, near=name.startswith("-"))
        ):
            masked[index + 1] = MASK
    if len(values) < 2 or not any(
        isinstance(value, str) and value.startswith("-") for value in values
    ):
        return masked
    words = [value if isinstance(value, str) else "0" for value in values]
    cursor = 0
    ranges = _ranges(" ".join(words))
    for index, word in enumerate(words):
        end = cursor + len(word)
        own = [
            (max(a, cursor) - cursor, min(b, end) - cursor)
            for a, b in ranges
            if a < end and b > cursor
        ]
        if own and isinstance(values[index], str) and masked[index] != MASK:
            masked[index] = _mask(_replace(word, own))
        cursor = end + 1
    return masked


def _mask_values(value: Any) -> Any:
    if isinstance(value, str):
        return _mask(value) if value else value
    if isinstance(value, dict):
        return _mask_dict(value)
    if isinstance(value, list | tuple):
        return _mask_list(list(value))
    return value


def mask_values(value: Any) -> Any:
    """A structure of dicts and lists without the credentials found in it."""
    try:
        return _mask_values(value)
    except Exception:
        raise MaskingError from None


def mask(text: str) -> str:
    """The text without the credentials found in it. Pass it whole, never cut."""
    return mask_values(text)
