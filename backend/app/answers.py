"""The last grounded answer per account, so the agent can go on with it ("tell me more").

When the knowledge base or an incident record answered a question, what is kept is what that
answer was built from (the passages, or which incident), what was said aloud, and whether it was
grounded. The client never sends any of it, so nothing a browser sends can become a "grounded"
continuation. `continue_previous_answer` (agent.py) has the answer model say what comes next from
those same passages, or from the incident read again, never from the stored text alone.

One item per account, in a DynamoDB table (ANSWER_MEMORY_TABLE, partition key 'user_id', TTL on
'expires_at') so several backend instances share it. It lives CONTINUE_ANSWER_TTL_SECS. DynamoDB's
TTL removes items only eventually, so every read checks the expiry too. `AnswerStore` is the
interface; tests use `MemoryAnswerStore`.

Remembering happens off the answer's path, on a small thread pool: a slow or failing write never
delays or breaks an answer.
"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from typing import Protocol

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from . import actions
from .config import get_settings
from .kb import Chunk

log = logging.getLogger("voice_ai_genie")


def _now() -> float:
    """Unix seconds. Replaced in tests."""
    return time.time()


@dataclass
class StoredAnswer:
    user_key: str
    kind: str  # "kb" or "incident"
    question: str  # what the person asked
    spoken: str  # everything said aloud from this answer so far
    grounded: bool
    expires_at: int
    passages: list[dict] = field(default_factory=list)  # kb: {text, score, uri}
    incident_number: str = ""  # incident

    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else _now()) >= self.expires_at

    def chunks(self) -> list[Chunk]:
        return [Chunk(text=str(p["text"]), score=float(p["score"]), uri=str(p["uri"])) for p in self.passages]

    def to_item(self) -> dict:
        return {
            "user_id": self.user_key,
            "kind": self.kind,
            "question": self.question,
            "spoken": self.spoken,
            "grounded": self.grounded,
            "expires_at": self.expires_at,
            # JSON, so scores need no Decimal conversion.
            "passages": json.dumps(self.passages),
            "incident_number": self.incident_number,
        }

    @classmethod
    def from_item(cls, item: dict) -> "StoredAnswer":
        """Raises KeyError, TypeError or ValueError (JSONDecodeError included) for a damaged item."""
        answer = cls(
            user_key=str(item["user_id"]),
            kind=str(item["kind"]),
            question=str(item.get("question") or ""),
            spoken=str(item.get("spoken") or ""),
            grounded=bool(item.get("grounded")),
            expires_at=int(item["expires_at"]),  # DynamoDB returns numbers as Decimal
            passages=json.loads(item.get("passages") or "[]"),
            incident_number=str(item.get("incident_number") or ""),
        )
        answer.chunks()  # fail here, not later in the continuation, if a passage is malformed
        return answer


class AnswerStore(Protocol):
    def get(self, user_key: str) -> StoredAnswer | None: ...
    def put(self, answer: StoredAnswer) -> None: ...


class DynamoAnswerStore:
    def __init__(self, resource=None, clock=None):
        self._resource = resource
        self.clock = clock or (lambda: _now())

    def _table(self):
        if self._resource is None:
            self._resource = boto3.resource("dynamodb", region_name=get_settings().aws_region)
        return self._resource.Table(get_settings().answer_memory_table)

    def get(self, user_key: str) -> StoredAnswer | None:
        item = self._table().get_item(Key={"user_id": user_key}, ConsistentRead=True).get("Item")
        if not item:
            return None
        answer = StoredAnswer.from_item(item)
        return None if answer.expired(self.clock()) else answer

    def put(self, answer: StoredAnswer) -> None:
        self._table().put_item(Item=answer.to_item())


class MemoryAnswerStore:
    """In memory, for tests (and one-process use)."""

    def __init__(self, clock=None):
        self.clock = clock or (lambda: _now())
        self.items: dict[str, StoredAnswer] = {}
        self._lock = threading.Lock()

    def get(self, user_key: str) -> StoredAnswer | None:
        with self._lock:
            answer = self.items.get(user_key)
        return None if answer is None or answer.expired(self.clock()) else answer

    def put(self, answer: StoredAnswer) -> None:
        with self._lock:
            self.items[answer.user_key] = StoredAnswer(**asdict(answer))


@lru_cache
def get_store() -> AnswerStore:
    return DynamoAnswerStore()


def enabled() -> bool:
    return get_settings().continue_answer_enabled and actions.current_actor() is not None


_writes = ThreadPoolExecutor(
    max_workers=get_settings().background_workers, thread_name_prefix="answer-memory"
)


def _put(answer: StoredAnswer) -> None:
    try:
        get_store().put(answer)
    except (BotoCoreError, ClientError) as e:
        log.warning("Could not remember the answer for going on with it later: %s", e)
    except Exception:
        log.exception("Could not remember the answer")


def _save(answer: StoredAnswer, wait: bool) -> None:
    if wait:
        _put(answer)
    else:
        _writes.submit(_put, answer)


def _key() -> str | None:
    actor = actions.current_actor()
    return actor.key if actor else None


def remember_kb(question: str, chunks: list[Chunk], spoken: str, grounded: bool, wait: bool = False) -> None:
    """Keep a knowledge-base answer to go on with later (only when enabled, for a signed-in user)."""
    if not enabled() or not grounded:
        return
    _save(
        StoredAnswer(
            user_key=_key(),
            kind="kb",
            question=question,
            spoken=spoken,
            grounded=grounded,
            expires_at=int(_now() + get_settings().continue_answer_ttl_secs),
            passages=[{"text": c.text, "score": c.score, "uri": c.uri} for c in chunks],
        ),
        wait,
    )


def remember_incident(question: str, number: str, spoken: str, grounded: bool, wait: bool = False) -> None:
    if not enabled() or not grounded or not number:
        return
    _save(
        StoredAnswer(
            user_key=_key(),
            kind="incident",
            question=question,
            spoken=spoken,
            grounded=grounded,
            expires_at=int(_now() + get_settings().continue_answer_ttl_secs),
            incident_number=number,
        ),
        wait,
    )


def recall() -> StoredAnswer | None:
    """The signed-in user's last grounded answer, or None (none, expired, or unreadable)."""
    if not enabled():
        return None
    try:
        return get_store().get(_key())
    except (BotoCoreError, ClientError) as e:
        log.warning("Could not read the last answer: %s", e)
        return None
    except (KeyError, TypeError, ValueError) as e:
        log.warning("The last answer is unreadable, ignoring it: %r", e)
        return None


def said_more(stored: StoredAnswer, spoken: str) -> None:
    """The person heard `spoken` as well: keep it with the answer, so the next "go on" goes further."""
    stored.spoken = f"{stored.spoken} {spoken}".strip()
    stored.expires_at = int(_now() + get_settings().continue_answer_ttl_secs)
    _save(stored, wait=False)
