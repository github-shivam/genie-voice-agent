"""Text shaping for speech.

ElevenLabs' faster models (Eleven v4 Turbo, Flash) misread currency, large numbers,
decimals, units, URLs and abbreviations. Expanding them to words before synthesis is
the documented mitigation. Dates, times and phone numbers are left to the model because
their reading depends on locale.
"""

import re

_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen",
]  # fmt: skip
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SCALES = [(10**12, "trillion"), (10**9, "billion"), (10**6, "million"), (10**3, "thousand")]


def _int_to_words(n: int) -> str:
    if n >= 10**15:
        return " ".join(_ONES[int(d)] for d in str(n))
    if n < 20:
        return _ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        return f"{_ONES[hundreds]} hundred" + (f" {_int_to_words(rest)}" if rest else "")
    for value, name in _SCALES:
        if n >= value:
            q, rest = divmod(n, value)
            return f"{_int_to_words(q)} {name}" + (f" {_int_to_words(rest)}" if rest else "")
    raise AssertionError("unreachable")


def _number_to_words(text: str) -> str:
    whole, _, frac = text.replace(",", "").partition(".")
    words = _int_to_words(int(whole or "0"))
    if frac:
        words += " point " + " ".join(_ONES[int(d)] for d in frac)
    return words


_AMOUNT = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_CURRENCY = {
    "$": ("dollar", "dollars", "cent", "cents"),
    "€": ("euro", "euros", "cent", "cents"),
    "£": ("pound", "pounds", "penny", "pence"),
}
_MONEY_RE = re.compile(rf"([$€£])({_AMOUNT})(?:\s?(thousand|million|billion|trillion)\b)?", re.I)


def _money(m: re.Match) -> str:
    one, many, cent_one, cent_many = _CURRENCY[m.group(1)]
    amount, scale = m.group(2).replace(",", ""), m.group(3)
    if scale:
        return f"{_number_to_words(amount)} {scale.lower()} {many}"
    whole, _, frac = amount.partition(".")
    if frac and len(frac) != 2:
        return f"{_number_to_words(amount)} {many}"
    n, cents = int(whole), int(frac or 0)
    parts = []
    if n or not cents:
        parts.append(f"{_int_to_words(n)} {one if n == 1 else many}")
    if cents:
        parts.append(f"{_int_to_words(cents)} {cent_one if cents == 1 else cent_many}")
    return " and ".join(parts)


_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s?%")

_UNITS = {
    "km": ("kilometer", "kilometers"),
    "kg": ("kilogram", "kilograms"),
    "cm": ("centimeter", "centimeters"),
    "mm": ("millimeter", "millimeters"),
    "mph": ("mile per hour", "miles per hour"),
    "gb": ("gigabyte", "gigabytes"),
    "mb": ("megabyte", "megabytes"),
    "kb": ("kilobyte", "kilobytes"),
    "ms": ("millisecond", "milliseconds"),
    "lb": ("pound", "pounds"),
    "lbs": ("pound", "pounds"),
}
_UNIT_RE = re.compile(
    r"(?<![\w.])(\d+(?:[.,]\d+)*)\s?(" + "|".join(_UNITS) + r")\b", re.I
)


def _unit(m: re.Match) -> str:
    one, many = _UNITS[m.group(2).lower()]
    return f"{m.group(1)} {one if m.group(1) == '1' else many}"


# Numbers with thousands separators or decimals. Plain integers, version numbers
# (1.2.3), dates and times are left alone.
_NUMBER_RE = re.compile(
    r"(?<![\w.,/:-])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+)(?!\w|[.,]\d|/|:)"
)

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.I)


def _email(m: re.Match) -> str:
    return m.group(0).replace("@", " at ").replace(".", " dot ")


def _url(m: re.Match) -> str:
    url, trail = m.group(0), ""
    while url and url[-1] in ".,;:!?)":
        trail = url[-1] + trail
        url = url[:-1]
    url = re.sub(r"^https?://", "", url, flags=re.I).rstrip("/")
    return url.replace(".", " dot ").replace("/", " slash ") + trail


_ABBREVIATIONS = [
    (re.compile(r"\bDr\.?(?=\s+[A-Z])"), "Doctor"),
    (re.compile(r"\bMr\.(?=\s+[A-Z])"), "Mister"),
    (re.compile(r"\bMrs\.(?=\s+[A-Z])"), "Missus"),
    (re.compile(r"\bProf\.(?=\s+[A-Z])"), "Professor"),
    (re.compile(r"\bvs\.?(?=\s)", re.I), "versus"),
    (re.compile(r"\betc\."), "et cetera"),
    (re.compile(r"\be\.g\.,?"), "for example,"),
    (re.compile(r"\bi\.e\.,?"), "that is,"),
    (re.compile(r"\bapprox\."), "approximately"),
]


def normalize_for_speech(text: str) -> str:
    text = _EMAIL_RE.sub(_email, text)
    text = _URL_RE.sub(_url, text)
    text = _MONEY_RE.sub(_money, text)
    text = _PERCENT_RE.sub(r"\1 percent", text)
    text = _UNIT_RE.sub(_unit, text)
    text = _NUMBER_RE.sub(lambda m: _number_to_words(m.group(1)), text)
    for pattern, replacement in _ABBREVIATIONS:
        text = pattern.sub(replacement, text)
    return re.sub(r"\s+", " ", text).strip()


def strip_markdown(text: str) -> str:
    """Plain-text fallback for when the model gives no dedicated spoken answer."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"^\s*[-:| ]{3,}$", " ", text, flags=re.M)
    text = re.sub(r"^\s{0,3}(?:#{1,6}\s+|[-*+]\s+|>\s*)", "", text, flags=re.M)
    text = re.sub(r"(\*\*|\*)(.+?)\1", r"\2", text)
    text = text.replace("|", " ")
    return re.sub(r"\s+", " ", text).strip()
