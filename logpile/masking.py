"""Replace keys and passwords in text that Logpile's commands print.

Old sessions can hold credentials that still work. ``search``, ``search --raw``,
``show`` and ``logpile mask`` put everything they print through ``mask`` first,
before any text is cut, so that no half of a key gets through. There is no switch
to turn it off, and if masking fails, nothing is printed.

It knows credentials by their shape: the publish review's rules for secrets, more
prefixes, and what stands next to a word such as "password". A key without a
typical shape in the middle of ordinary text gets through. So does a password
made of plain words. Only replacing a key makes it safe.
"""

from __future__ import annotations

import re
from array import array
from collections.abc import Callable, Iterator
from typing import Any

from .publish import _HIGH_ENTROPY_RULE, _PATTERN_RULES, _PRIVATE_KEY_BLOCK_RULE

MASK = "[MASKED]"
Range = tuple[int, int]


class MaskingError(RuntimeError):
    """Masking failed. Says nothing about the text."""

    def __init__(self) -> None:
        super().__init__("Keys couldn't be masked, so nothing is shown.")


_SECRET_RULES = tuple(rule for rule in _PATTERN_RULES if rule.category == "secret")

# Vendors document these prefixes, but rarely the length, so the body is generous.
_PREFIX = (
    r"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2}))"
    r"(?:sk-(?:ant-|proj-|svcacct-|admin-|None-|or-v1-)?|(?:sk|rk)_(?:live|test)_"
    r"|whsec_|gh[pousr]_|github_pat_|glpat-|hf_(?:oauth_)?|api_org_|sb_secret_|sbp_"
    r"|cf(?:at|ut|k|oat)_|xox[a-z]-|xapp-|AKIA|ASIA|AIza|ya29\.|GOCSPX-|npm_|pypi-"
    r"|ntn_|lin_api_|gsk_|xai-|pplx-|SG\.|(?=eyJ))"
)
_BODY = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){0,2}"
_PREFIXED = re.compile(rf"{_PREFIX}(?P<body>(?:{_BODY})?)")
# A narrow window or an editor wraps a key; the search index makes a space of that.
_WRAPPED = re.compile(rf"(?:[ \t]*\r?\n[ \t]*|[ \t]{{1,4}})(?P<body>{_BODY})")
_TELEGRAM = re.compile(r"(?<![A-Za-z0-9])(?:\d{8,10}:AA[A-Za-z0-9_-]{30,})")
# A block whose end was cut off; the publish rule wants the end too.
_OPEN_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,64}PRIVATE KEY-----"
    r"(?:\s*[A-Za-z-]{1,40}: [^\n]{0,200}\n){0,8}"
    r"(?:\s*[A-Za-z0-9+/]{16,}={0,2})*(?:\s*[A-Za-z0-9+/]+={0,2}\s*\Z)?"
)
_URI_PASSWORD = re.compile(
    r"\b(?P<scheme>[A-Za-z][A-Za-z0-9+.-]{1,31})://[^\s:/@\"'<>]{0,128}:"
    r"(?P<secret>[^\s\"'<>]{1,512})@(?=[^\s@/\"'<>?#])"
)
_PORT = re.compile(r"\d{1,5}(?:[/?#]|\Z)")
_SECRET_WORD = (
    r"(?:token|secret|passw(?:or)?d|passphrase|pwd|credential"
    r"|(?:api|access|private|secret|auth|service|signing|encryption)[_-]?key)s?"
)
_ASSIGNED = re.compile(
    rf"(?i){_SECRET_WORD}(?:[_-][A-Za-z0-9_-]{{1,32}})?[\"'`]?\]?\s{{0,64}}"
    r"(?::=|=>|[:=])\s{0,64}"
    r"(?:b?(?P<quote>[\"'`])(?P<quoted>[^\"'`\n]{6,512})"
    r"|(?P<bare>[^\s\"'`,;(){}\[\]<>|&$]{8,512})(?!\())"
)
_WORD_OR_QUOTED = (
    r"(?:(?P<quote>[\"'])(?P<quoted>[^\"'\n]{1,512})"
    r"|(?P<bare>[^\s\"'`;|&<>$(){}-][^\s\"'`;|&<>(){}]{3,511}))"
)
_OPTIONS = tuple(
    re.compile(pattern)
    for pattern in (
        rf"(?i)(?<![\w-])--?(?:[a-z]+-)?(?:{_SECRET_WORD}|pass)[ \t=]{{1,8}}"
        + _WORD_OR_QUOTED,
        # macOS keychain: -w and -p take the password itself.
        r"\bsecurity\b[^\n;|&]{0,400}?\s-[A-Za-z]{0,8}[pPw][ \t]{0,8}"
        + _WORD_OR_QUOTED,
        r"\bsshpass\s+-p[ \t]{0,8}" + _WORD_OR_QUOTED,
        (
            r"\bcurl\b[^\n;|&]{0,2000}?\s(?:-u|--user)[ \t=]{0,8}[\"']?[^\s:\"']{0,128}:"
            r"(?P<bare>[^\s\"']{3,512})"
        ),
        (
            r"(?i)\bauthorization[\"']?\s{0,16}[:=]\s{0,16}[\"']?"
            r"(?:(?:bearer|basic|token|apikey)\s{1,16})?(?P<bare>[^\s\"'$<{]{12,2048})"
        ),
    )
)
_PLACEHOLDER = re.compile(r"\$|<|\{\{|\[MASKED")

_ESCAPE = re.compile(
    r"\x1b\[[0-9;]*[A-Za-z]|\\+(?:u001[bB]\[[0-9;]*[A-Za-z]|u00([0-7][0-9A-Fa-f])|(.)|\Z)",
    re.DOTALL,
)
_WORD = (
    r"[A-Z]?[a-z]+[0-9]{0,2}|[A-Z]+[0-9]{0,2}|[0-9]{1,8}|[0-9]{1,3}[a-z]{1,2}|v[0-9]+"
)
_WORDS = re.compile(rf"(?:(?:{_WORD})?[-_.+=/:]+)*(?:{_WORD})?")
# Session ids, hashes and folder names; the rule for random text would eat them.
_NAME = re.compile(
    rf"(?:(?:{_WORD}|[0-9a-f]{{4,64}}|[0-9]{{2}}T[0-9]{{2}})?[-_+=]+)*"
    rf"(?:{_WORD}|[0-9a-f]{{4,64}})?"
)


def _random(text: str) -> bool:
    """Is this rather a key than a name such as ``hf_hub_download``?"""
    return bool(re.search(r"[A-Za-z0-9]{20}", text)) or not _WORDS.fullmatch(text)


def _prefixed(text: str) -> Iterator[Range]:
    for match in _PREFIXED.finditer(text):
        body, end = match["body"], match.end()
        # The next line may just as well be ordinary text.
        while (more := _WRAPPED.match(text, end)) and not _WORDS.fullmatch(
            more["body"]
        ):
            body, end = body + more["body"], more.end()
        if len(body) >= 8 and _random(body):
            yield match.start(), end
    for match in _TELEGRAM.finditer(text):
        yield match.span()


def _found(text: str) -> Iterator[Range]:
    for rule in _SECRET_RULES:
        if rule is _PRIVATE_KEY_BLOCK_RULE and "-----END" not in text:
            continue  # It would look far ahead from every beginning.
        for match in rule.regex.finditer(text):
            if rule.validator is not None and not rule.validator(match):
                continue
            if rule is _HIGH_ENTROPY_RULE and _NAME.fullmatch(match["secret"]):
                continue
            yield match.span(rule.secret_group)
    yield from _prefixed(text)
    for match in _OPEN_PRIVATE_KEY.finditer(text):
        yield match.span()
    for match in _URI_PASSWORD.finditer(text):
        web = match["scheme"].lower() in {"http", "https", "ws", "wss"}
        if not (web and _PORT.match(match["secret"])):
            yield match.span("secret")
    for match in _ASSIGNED.finditer(text):
        if match["quoted"] is not None:
            if not _PLACEHOLDER.match(match["quoted"]):
                yield match.span("quoted")
        elif not _WORDS.fullmatch(match["bare"]):
            yield match.span("bare")
    for regex in _OPTIONS:
        for match in regex.finditer(text):
            group = "quoted" if match.groupdict().get("quoted") else "bare"
            if not _PLACEHOLDER.match(match[group]):
                yield match.span(group)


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


def _unescape(match: re.Match[str]) -> str:
    if match[1]:
        return chr(int(match[1], 16))
    return {"n": "\n", "r": "\r", "t": "\t"}.get(match[2], match[2] or "")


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
    found = list(_found(text))
    if "\\" in text or "\x1b" in text:
        found = [_between_escapes(text, span) for span in found]
        view = _View(text, _ESCAPE, _unescape)
        found += map(view.back, _found(view.text))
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


def mask(text: str) -> str:
    """The text without the credentials found in it. Pass it whole, never cut."""
    try:
        return _replace(text, _ranges(text)) if text else text
    except Exception:
        raise MaskingError from None


_SECRET_NAME = re.compile(rf"(?i).*(?:{_SECRET_WORD}|authorization)")


def _mask_list(values: list[Any]) -> list[Any]:
    """An argument list: an option and its value stand in different entries."""
    masked = [mask_values(value) for value in values]
    if len(values) < 2 or not all(isinstance(value, str) for value in values):
        return masked
    cursor = 0
    ranges = _ranges(" ".join(values))
    for index, value in enumerate(values):
        end = cursor + len(value)
        own = [
            (max(a, cursor) - cursor, min(b, end) - cursor)
            for a, b in ranges
            if a < end and b > cursor
        ]
        if own:
            masked[index] = mask(_replace(value, own))
        cursor = end + 1
    return masked


def mask_values(value: Any) -> Any:
    """The same for a structure of dicts and lists, so that it stays one."""
    try:
        if isinstance(value, str):
            return mask(value)
        if isinstance(value, dict):
            return {
                mask(key) if isinstance(key, str) else key: MASK
                if isinstance(key, str)
                and isinstance(item, str)
                and item
                and _SECRET_NAME.fullmatch(key)
                else mask_values(item)
                for key, item in value.items()
            }
        return _mask_list(list(value)) if isinstance(value, list | tuple) else value
    except MaskingError:
        raise
    except Exception:
        raise MaskingError from None
