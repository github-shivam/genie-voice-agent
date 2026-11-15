import pytest

from app.rate_limit import RateLimiter
from app.tts_text import normalize_for_speech, strip_markdown


@pytest.mark.parametrize(
    "text, expected",
    [
        ("$45.67", "forty-five dollars and sixty-seven cents"),
        ("$1", "one dollar"),
        ("$0.50", "fifty cents"),
        ("$1,000,000", "one million dollars"),
        ("$1,250.50", "one thousand two hundred fifty dollars and fifty cents"),
        ("$2.5 million", "two point five million dollars"),
        ("€20", "twenty euros"),
        ("45%", "45 percent"),
        ("3.5%", "three point five percent"),
        ("100km", "100 kilometers"),
        ("1 kg", "1 kilogram"),
        ("3.5 GB", "three point five gigabytes"),
        ("1,234 items", "one thousand two hundred thirty-four items"),
        ("pi is 3.14", "pi is three point one four"),
        ("See https://elevenlabs.io/docs.", "See elevenlabs dot io slash docs."),
        ("mail me@example.com now", "mail me at example dot com now"),
        ("Dr. Smith said so", "Doctor Smith said so"),
        ("cats vs. dogs", "cats versus dogs"),
        ("fruit, e.g., apples", "fruit, for example, apples"),
    ],
)
def test_normalize(text, expected):
    assert normalize_for_speech(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Call 123-456-7890 today.",  # phone numbers left to the model
        "It happened on 2024-01-01.",  # dates left to the model
        "Version 1.2.3 is out.",
        "Meet at 14:30.",
        "There are 3 options.",
    ],
)
def test_normalize_leaves_ambiguous_text_alone(text):
    assert normalize_for_speech(text) == text


def test_strip_markdown():
    md = "# Title\n\n- **Bold** point\n- See [the guide](https://x.io/a)\n\nUse `code` here."
    assert strip_markdown(md) == "Title Bold point See the guide Use code here."


def test_rate_limiter_allows_up_to_limit_per_key():
    rl = RateLimiter(limit=2)
    assert rl.allow("a") and rl.allow("a")
    assert not rl.allow("a")
    assert rl.allow("b")


def test_rate_limiter_window_expires():
    rl = RateLimiter(limit=1, window=0.0)
    assert rl.allow("a")
    assert rl.allow("a")
