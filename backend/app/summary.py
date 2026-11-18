"""A rolling summary of the turns that no longer fit the conversation's token budget.

The summary is for reference only: it helps the models understand what a question refers to, as the
rest of the conversation does, and is never a source of facts (the prompts say so for the whole
<conversation> block, which it is part of).

It is made by a small model with a forced tool call, in the background, and kept in memory per
backend instance, keyed by the last turn it covers. A turn never waits for it: until the summary up
to the last of these turns is ready, the newest one ready up to an earlier one of them is used (or
none), and the next summary is built from that one plus the turns after it, so it is not rewritten
from the start every turn.

The browser sends only its most recent turns, so once a chat is longer than that the first turn sent
moves on every question. A summary is therefore keyed by the browser's id for its last turn (with
that turn's text), which names the same point in the chat however many turns before it are still
sent. A turn without an id falls back to all the turns covered, which only match from the same
first turn.
"""

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from botocore.exceptions import BotoCoreError, ClientError

from . import llm
from .config import get_settings
from .prompts import HISTORY_SUMMARY_PROMPT, SUMMARIZE_TOOL

log = logging.getLogger("voice_ai_genie")

Turns = list[tuple[str, str]]
Ids = list[str | None]


def _key(turns: Turns, ids: Ids) -> str:
    """The cache key of a summary of the chat up to the last of `turns` (`ids` are the browser's
    ids for them, None where it sent none)."""
    if ids and ids[-1]:
        data = ["through", ids[-1], *turns[-1]]
    else:
        data = ["turns", turns]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


class SummaryCache:
    """Least recently used summaries, keyed by the last turn they cover (see `_key`)."""

    def __init__(self, size: int):
        self.size = max(1, size)
        self._items: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> str | None:
        with self._lock:
            if key not in self._items:
                return None
            self._items.move_to_end(key)
            return self._items[key]

    def put(self, key: str, summary: str) -> None:
        with self._lock:
            self._items[key] = summary
            self._items.move_to_end(key)
            while len(self._items) > self.size:
                self._items.popitem(last=False)


_cache: SummaryCache | None = None
_pending: set[str] = set()
_pending_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=get_settings().background_workers, thread_name_prefix="summary")


def cache() -> SummaryCache:
    global _cache
    if _cache is None:
        _cache = SummaryCache(get_settings().history_summary_cache_size)
    return _cache


def _submit(fn, *args) -> None:
    """Run in the background. Replaced in tests."""
    _pool.submit(fn, *args)


def _clean(text: str) -> str:
    """The model's summary as one plain paragraph within HISTORY_SUMMARY_MAX_WORDS."""
    from .conversation import _TAG_RE, _without_notes

    text, _ = _without_notes(_TAG_RE.sub("", str(text or "")))
    words = text.split()
    return " ".join(words[: get_settings().history_summary_max_words])


def summarize(turns: Turns, previous: str = "") -> str | None:
    """The summary of `previous` (a summary of the turns before these) plus `turns`, or None."""
    s = get_settings()
    model_id = s.history_summary_model_id or s.talker_model_id
    if not model_id:
        return None
    lines = "\n".join(f"{'User' if r == 'user' else 'Assistant'}: {t}" for r, t in turns)
    text = f"Summary so far: {previous}\n\n" if previous else ""
    text += f"Turns to add:\n{lines}"
    name = SUMMARIZE_TOOL["toolSpec"]["name"]
    resp = llm._client().converse(
        modelId=model_id,
        system=[{"text": HISTORY_SUMMARY_PROMPT.format(max_words=s.history_summary_max_words)}],
        messages=[{"role": "user", "content": [{"text": text}]}],
        toolConfig={"tools": [SUMMARIZE_TOOL], "toolChoice": {"tool": {"name": name}}},
        # No temperature: Claude 5 models reject it.
        inferenceConfig={"maxTokens": s.history_summary_max_tokens},
    )
    for block in resp["output"]["message"]["content"]:
        tool = block.get("toolUse")
        if tool and tool.get("name") == name and isinstance(tool.get("input"), dict):
            return _clean(tool["input"].get("summary")) or None
    return None


def _build(turns: Turns, previous: str, start: int, key: str) -> None:
    try:
        summary = summarize(turns[start:], previous)
        if summary:
            cache().put(key, summary)
            log.info("Summarised %d earlier turns in the background", len(turns))
    except (BotoCoreError, ClientError) as e:
        log.warning("Could not summarise the earlier turns: %s", e)
    except Exception:
        log.exception("Summarising the earlier turns failed")
    finally:
        with _pending_lock:
            _pending.discard(key)


def for_turns(turns: Turns, ids: Ids | None = None) -> str:
    """The best summary ready now for `turns` (or ""), starting the one up to the last of them in
    the background if it is not ready. `ids` are the browser's ids for the turns. Never waits for a
    model."""
    ids = list(ids or [None] * len(turns))
    key = _key(turns, ids)
    ready = cache().get(key)
    if ready is not None:
        return ready
    previous, start = "", 0
    for n in range(len(turns) - 1, 0, -1):
        found = cache().get(_key(turns[:n], ids[:n]))
        if found:
            previous, start = found, n
            break
    with _pending_lock:
        if key in _pending:
            return previous
        _pending.add(key)
    _submit(_build, turns, previous, start, key)
    return previous
