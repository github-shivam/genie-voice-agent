"""Read the top-level fields of a JSON object that is still being received.

Bedrock streams a tool call's input as fragments of one JSON object. `scan_object` is
given everything received so far and reports which fields are already complete and, for
a string still being written, the text decoded so far, so the caller can act on a field
before the rest of the object has arrived.
"""

import json
import re

_STRING = r'"(?:[^"\\]|\\.)*'
_TOKEN = re.compile(
    rf'(?P<str>{_STRING}")|(?P<open>{_STRING}\\?\Z)|(?P<lit>true|false)|(?P<punct>[{{}}\[\],])',
    re.S,
)
# An escape cut off at the end of the text: a lone backslash, a partial \uXXXX, or the
# first half of a surrogate pair (with whatever of the second half has arrived). Decoding
# it now would give wrong or lone characters.
_PARTIAL_ESCAPE = r"\\(?:u[0-9a-fA-F]{0,3})?"
_CUT_ESCAPE = re.compile(
    rf"(?<!\\)((?:\\\\)*)(?:\\u[dD][89abAB][0-9a-fA-F]{{2}}(?:{_PARTIAL_ESCAPE})?|{_PARTIAL_ESCAPE})\Z"
)


def _loads(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"', strict=False)
    except ValueError:
        return ""


def scan_string_arrays(buf: str) -> dict[str, tuple[list[str], bool]]:
    """The top-level fields of a possibly unfinished JSON object whose value is an array, each
    with the string elements that have fully arrived, in order, and whether the array is closed.

    An element still being written is not reported, so each reported element is final. Elements
    that are not strings are skipped.
    """
    arrays: dict[str, tuple[list[str], bool]] = {}
    depth = 0
    key = None
    current: str | None = None  # the top-level key whose array is open
    for m in _TOKEN.finditer(buf):
        kind, tok = m.lastgroup, m.group()
        if kind == "str":
            if depth == 1:
                if key is None:
                    key = _loads(tok[1:-1])
                else:
                    key = None  # a string value
            elif depth == 2 and current is not None:
                arrays[current][0].append(_loads(tok[1:-1]))
        elif kind == "lit":
            if depth == 1:
                key = None
        elif tok == "[":
            depth += 1
            if depth == 2 and key is not None:
                current = key
                arrays[current] = ([], False)
        elif tok == "{":
            depth += 1
        elif tok in "}]":
            if tok == "]" and depth == 2 and current is not None:
                arrays[current] = (arrays[current][0], True)
                current = None
            depth -= 1
            if depth == 1:
                key = None
        elif depth == 1:  # a comma between fields
            key = None
    return arrays


def scan_object(buf: str) -> tuple[dict, tuple[str, str] | None]:
    """Return (complete, partial) for a possibly unfinished JSON object.

    `complete` maps each top-level key whose string or boolean value has fully arrived to
    that value. `partial` is (key, text so far) for a string value still being written,
    or None. Other value types are skipped.
    """
    complete: dict = {}
    partial = None
    depth = 0
    key = None
    for m in _TOKEN.finditer(buf):
        kind, tok = m.lastgroup, m.group()
        if kind in ("str", "open"):
            if depth != 1:
                continue
            if key is None:
                if kind == "str":
                    key = _loads(tok[1:-1])
            elif kind == "str":
                complete[key] = _loads(tok[1:-1])
                key = None
            else:
                partial = (key, _loads(_CUT_ESCAPE.sub(r"\1", tok[1:])))
        elif kind == "lit":
            if depth == 1 and key is not None:
                complete[key] = tok == "true"
                key = None
        elif tok in "{[":
            depth += 1
        elif tok in "}]":
            depth -= 1
            key = None
        elif depth == 1:  # a comma between fields
            key = None
    return complete, partial
