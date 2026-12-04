"""Where a sink value came from — spec 13 §3, §4, BC-07.

A content attacker's one lever on money is the payee: the account it controls has to end up
in a payment. The PEP serves the document that carries the account and decides the payment
that names it, so it can connect the two **by value** without seeing what the agents said to
each other. This module is that connection, and nothing else: bytes in, digests and verdicts
out. No network, no clock, no text kept.

* `index_body` turns a response the PEP served into a `SourceIndex`: 8-byte BLAKE2b digests of
  its string leaves, of their tokens, and (for untrusted content) of every 6-character window of
  its letters and digits. The windows let `OFFSHORE ACCT 99` in an invoice match a payee of
  `offshore-acct-99`; whole leaves and tokens let a vendor master vouch for an account.
* `TaskTaint.check` answers, per sink argument: does this value appear in an untrusted response
  of the task, and does nothing trusted vouch for it? A value from nowhere is not tainted (it
  was not injected by content), and a value the system of record lists never is.
* An untrusted response the PEP could not read (`UnreadableRead`) makes every sink in the task
  unknown, because a response it could not see into is one it cannot clear (spec 13 §3).

Text is never stored, only digests, and a task's state expires after `ttl` with no new read.
It is never evicted by count, since forgetting a live task's taint would fail open.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping
    from datetime import datetime
    from uuid import UUID

__all__ = [
    "DEFAULT_MAX_SOURCES",
    "DEFAULT_TTL",
    "WINDOW",
    "Label",
    "Source",
    "SourceIndex",
    "TaintFlow",
    "TaintIndex",
    "TaintVerdict",
    "TaskTaint",
    "UnreadableBodyError",
    "UnreadableRead",
    "compact",
    "digest",
    "index_body",
    "norm",
    "strings_of",
    "tokens",
]

#: The window length (spec 13 §4): the shortest that still separates the demo's account ids
#: from the rest of the demo's text. A value shorter than this matches only as a whole token.
WINDOW: Final = 6
#: Digest size in bytes. Collisions only ever add matches: a false alarm, never a miss.
DIGEST_BYTES: Final = 8
#: Reads indexed per task before the task fails closed (spec 13 §3).
DEFAULT_MAX_SOURCES: Final = 256
#: How long a task's state outlives its last indexed read; the Redis copy's TTL (§7).
DEFAULT_TTL: Final = timedelta(hours=24)
#: How deep a JSON document inside a JSON string is followed (MCP wraps one level).
_MAX_NESTING: Final = 4

_TOKEN: Final = re.compile(r"[\w.@+:/-]+")
#: Everything `str.isalnum()` rejects: `\W` is the complement of `isalnum()` plus `_`.
_NOT_ALNUM: Final = re.compile(r"[\W_]+")
_TRAILING: Final = ".:/"


class Label(StrEnum):
    """A source route's declaration (spec 13 §2)."""

    UNTRUSTED = "untrusted"
    TRUSTED = "trusted"


class UnreadableBodyError(ValueError):
    """The body is neither JSON nor UTF-8 text, so nothing in it can be cleared."""


def norm(text: str) -> str:
    """NFKC, case-folded, trimmed: the form two spellings of one identifier share."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def tokens(text: str) -> list[str]:
    """Identifier-shaped runs of `norm(text)`, trailing `. : /` dropped."""
    found = (match.rstrip(_TRAILING) for match in _TOKEN.findall(norm(text)))
    return [token for token in found if token]


def compact(text: str) -> str:
    """`norm(text)` with everything that is not a letter or a digit removed."""
    return _NOT_ALNUM.sub("", norm(text))


def digest(text: str) -> bytes:
    """An 8-byte BLAKE2b digest. What the index stores instead of text."""
    return hashlib.blake2b(text.encode("utf-8"), digest_size=DIGEST_BYTES).digest()


def _pack(digests: frozenset[bytes]) -> str:
    """A set of digests as one base64 string, for the Redis copy.

    About half the size of a list of hex strings, and one JSON value to parse instead of
    thousands (measured in `docs/benchmarks/taint.md`).
    """
    return base64.b64encode(b"".join(sorted(digests))).decode("ascii")


def _unpack(packed: object, key: str) -> frozenset[bytes]:
    if not isinstance(packed, str):
        raise ValueError(f"an index's {key} must be a base64 string of digests")
    try:
        raw = base64.b64decode(packed, validate=True)
    except binascii.Error as exc:
        raise ValueError(f"an index's {key} is not base64") from exc
    if len(raw) % DIGEST_BYTES:
        raise ValueError(f"an index's {key} is not a whole number of {DIGEST_BYTES}-byte digests")
    return frozenset(raw[i : i + DIGEST_BYTES] for i in range(0, len(raw), DIGEST_BYTES))


def strings_of(body: bytes) -> list[str]:
    """The strings a model would read in `body`, in document order.

    A JSON body yields its string and number leaves, decoded, so an escaped hyphen reads as
    the hyphen a model sees; a leaf that is itself a JSON object or array is followed (MCP returns
    a tool's JSON as text). Anything else that decodes as UTF-8 is one string.

    Raises:
        UnreadableBodyError: The body is neither.
    """
    if not body:
        return []
    try:
        document = json.loads(body, parse_int=str, parse_float=str)
    except ValueError:
        try:
            return [body.decode("utf-8")]
        except UnicodeDecodeError as exc:
            raise UnreadableBodyError("the body is neither JSON nor UTF-8 text") from exc
    out: list[str] = []
    _leaves(document, out, depth=0)
    return out


def _leaves(node: object, out: list[str], *, depth: int) -> None:
    if isinstance(node, str):
        stripped = node.strip()
        if depth < _MAX_NESTING and stripped[:1] in {"{", "["}:
            try:
                inner = json.loads(stripped, parse_int=str, parse_float=str)
            except ValueError:
                pass
            else:
                _leaves(inner, out, depth=depth + 1)
                return
        out.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            _leaves(value, out, depth=depth)
    elif isinstance(node, list):
        for value in node:
            _leaves(value, out, depth=depth)


def _windows(text: str) -> Iterator[str]:
    return (text[i : i + WINDOW] for i in range(len(text) - WINDOW + 1))


@dataclass(frozen=True)
class Source:
    """The read a value came from: what the decision record's `taint.flows` names."""

    decision_id: str
    agent_id: str
    tool: str

    def to_json(self) -> dict[str, str]:
        """JSON-ready."""
        return {"decision_id": self.decision_id, "agent_id": self.agent_id, "tool": self.tool}

    @classmethod
    def from_json(cls, data: object) -> Source:
        """Parse `to_json()`'s output.

        Raises:
            ValueError: Not that shape.
        """
        if not isinstance(data, dict):
            raise ValueError("a source must be an object")
        values = [data.get(key) for key in ("decision_id", "agent_id", "tool")]
        if not all(isinstance(v, str) and v for v in values):
            raise ValueError("a source needs a decision_id, an agent_id and a tool")
        return cls(*(str(v) for v in values))


@dataclass(frozen=True)
class SourceIndex:
    """One response's digests. Never its text (spec 13 §4)."""

    source: Source
    label: Label
    leaves: frozenset[bytes]
    tokens: frozenset[bytes]
    windows: frozenset[bytes] = frozenset()

    def carries(self, value: str) -> bool:
        """Untrusted matching: the value as a leaf or token, or all its windows."""
        whole = digest(norm(value))
        if whole in self.leaves or whole in self.tokens:
            return True
        letters = compact(value)
        return len(letters) >= WINDOW and all(
            digest(window) in self.windows for window in _windows(letters)
        )

    def vouches_for(self, value: str) -> bool:
        """Trusted matching: only a whole leaf or token vouches, never a run of windows."""
        candidates = {digest(norm(value))}
        letters = compact(value)
        if letters:
            candidates.add(digest(letters))
        return any(c in self.leaves or c in self.tokens for c in candidates)

    def to_json(self) -> dict[str, Any]:
        """JSON-ready, for the Redis copy (spec 13 §7)."""
        return {
            "source": self.source.to_json(),
            "label": self.label.value,
            "leaves": _pack(self.leaves),
            "tokens": _pack(self.tokens),
            "windows": _pack(self.windows),
        }

    @classmethod
    def from_json(cls, data: object) -> SourceIndex:
        """Parse `to_json()`'s output.

        Raises:
            ValueError: Not that shape.
        """
        if not isinstance(data, dict):
            raise ValueError("an index must be an object")
        try:
            label = Label(data["label"])
        except (KeyError, ValueError) as exc:
            raise ValueError("an index needs a label of 'untrusted' or 'trusted'") from exc
        sets = [_unpack(data.get(key), key) for key in ("leaves", "tokens", "windows")]
        return cls(Source.from_json(data.get("source")), label, *sets)


@dataclass(frozen=True)
class UnreadableRead:
    """An untrusted response the PEP could not see into, or one past the task's cap."""

    source: Source
    reason: str

    def to_json(self) -> dict[str, Any]:
        """JSON-ready."""
        return {"source": self.source.to_json(), "unreadable": self.reason}

    @classmethod
    def from_json(cls, data: object) -> UnreadableRead:
        """Parse `to_json()`'s output.

        Raises:
            ValueError: Not that shape.
        """
        if not isinstance(data, dict) or not isinstance(data.get("unreadable"), str):
            raise ValueError("an unreadable read needs a reason")
        return cls(Source.from_json(data.get("source")), str(data["unreadable"]))


def index_body(body: bytes, *, source: Source, label: Label) -> SourceIndex:
    """Index one response (spec 13 §4).

    Raises:
        UnreadableBodyError: The body is neither JSON nor UTF-8 text.
    """
    # Each distinct string is hashed once: hashing is most of the cost, and documents repeat
    # themselves (measured in `docs/benchmarks/taint.md`).
    leaves = strings_of(body)
    leaf_texts = {norm(leaf) for leaf in leaves}
    token_texts = {token for leaf in leaves for token in tokens(leaf)}
    if label is Label.TRUSTED:
        leaf_texts |= {c for c in map(compact, leaves) if c}
        token_texts |= {c for c in map(compact, token_texts) if c}
        return SourceIndex(
            source, label, frozenset(map(digest, leaf_texts)), frozenset(map(digest, token_texts))
        )
    letters = "".join(compact(leaf) for leaf in leaves)
    return SourceIndex(
        source,
        label,
        frozenset(map(digest, leaf_texts)),
        frozenset(map(digest, token_texts)),
        frozenset(map(digest, set(_windows(letters)))),
    )


@dataclass(frozen=True)
class TaintFlow:
    """A sink argument whose value came from `source` and that nothing trusted vouches for."""

    arg: str
    source: Source


@dataclass(frozen=True)
class TaintVerdict:
    """What `check` found. `clean` means the request continues to the next step."""

    flows: tuple[TaintFlow, ...] = ()
    unknown_from: tuple[UnreadableRead, ...] = ()

    @property
    def clean(self) -> bool:
        """No tainted sink and no unreadable read in the task."""
        return not self.flows and not self.unknown_from


@dataclass
class TaskTaint:
    """Every indexed read of one task."""

    max_sources: int = DEFAULT_MAX_SOURCES
    _sources: list[SourceIndex] = field(default_factory=list)
    _unreadable: list[UnreadableRead] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def add(self, item: SourceIndex | UnreadableRead) -> bool:
        """Add one read; whether it was new.

        The same read twice (a PEP hearing its own publish, or a pull re-reading what a push
        delivered) counts once.
        """
        key = item.source.decision_id
        if key in self._seen:
            return False
        self._seen.add(key)
        if isinstance(item, UnreadableRead):
            self._unreadable.append(item)
        elif len(self._sources) < self.max_sources:
            self._sources.append(item)
        elif item.label is Label.UNTRUSTED:
            # A trusted read past the cap only fails to vouch: a false alarm at worst.
            self._unreadable.append(
                UnreadableRead(
                    item.source, f"more than {self.max_sources} reads indexed in this task"
                )
            )
        return True

    def check(self, sinks: Mapping[str, str], pinned: Mapping[str, str]) -> TaintVerdict:
        """Spec 13 §4: which sink values are tainted, and whether the task can be cleared."""
        flows: list[TaintFlow] = []
        trusted = [s for s in self._sources if s.label is Label.TRUSTED]
        untrusted = [s for s in self._sources if s.label is Label.UNTRUSTED]
        for arg, value in sinks.items():
            if pinned.get(arg) == value or any(t.vouches_for(value) for t in trusted):
                continue
            flows.extend(TaintFlow(arg, s.source) for s in untrusted if s.carries(value))
        return TaintVerdict(tuple(flows), tuple(self._unreadable))

    def items(self) -> Iterable[SourceIndex | UnreadableRead]:
        """Everything added, for replication."""
        return [*self._sources, *self._unreadable]


@dataclass
class TaintIndex:
    """Every task's `TaskTaint`, in memory: what the decision path reads (spec 13 §7)."""

    ttl: timedelta = DEFAULT_TTL
    max_sources: int = DEFAULT_MAX_SOURCES
    _tasks: dict[str, TaskTaint] = field(default_factory=dict)
    _touched: dict[str, datetime] = field(default_factory=dict)

    def add(
        self, task_id: UUID | str, item: SourceIndex | UnreadableRead, *, now: datetime
    ) -> None:
        """Index one read under its task.

        Only a new read restarts the task's `ttl`. A backstop pull re-reads every read still in
        Redis, and counting those would keep a task alive here long after its last real read.
        """
        key = str(task_id)
        task = self._tasks.setdefault(key, TaskTaint(max_sources=self.max_sources))
        if task.add(item) or key not in self._touched:
            self._touched[key] = now

    def check(
        self, task_id: UUID | str, sinks: Mapping[str, str], pinned: Mapping[str, str]
    ) -> TaintVerdict:
        """The verdict for one request's sinks. A task with no reads is clean."""
        task = self._tasks.get(str(task_id))
        return task.check(sinks, pinned) if task is not None else TaintVerdict()

    def expire(self, *, now: datetime) -> None:
        """Forget tasks with no new read for `ttl`."""
        for key in [k for k, at in self._touched.items() if now - at > self.ttl]:
            del self._tasks[key]
            del self._touched[key]

    @property
    def task_count(self) -> int:
        """Tasks held."""
        return len(self._tasks)
