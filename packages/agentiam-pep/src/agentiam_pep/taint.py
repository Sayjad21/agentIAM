"""Taint on the PEP: observing reads, sharing them, answering `decide()` — spec 13 §3, §7.

`agentiam_core.taint` decides; this module feeds it. Three jobs:

* **Observe.** For an allowed request on a declared source route, the gateway asks
  `TaintTracker.tee()` for a `Tee` and feeds it every chunk it forwards. `Tee.finish()` indexes
  what was buffered, and the gateway awaits it **before it releases the last chunk**, so an
  agent never holds a whole response the PEP has not indexed (§3). A stream that ends early is
  indexed as far as it got (`Tee.abandon()`): what the agent received is what counts.
* **Share.** Each read is written to the Redis hash `agentiam:taint:{task_id}` (one field per
  read, expiring with the task) and published on `agentiam:taint`. Every PEP merges what it
  hears, and re-reads every hash at boot and on a backstop pull: revocation's shape (spec 07
  §5), for revocation's reason. The decision path stays in memory.
* **Answer.** `check()` is the `TaintOracle` `decide()` reads, an in-memory lookup. With Redis
  configured it raises `OracleUnavailable` when the last successful pull is older than the
  staleness limit, and `decide()` turns that into an escalation of the sink request, never an
  allow (§7). Without Redis this PEP is the only one, and its own index is complete.

A publish that fails or times out does not hold the response: it is queued and retried after
every pull, and the read is already in this PEP's own index. What that leaves open, a PEP cut
off from Redis while the others are not, is in spec 13 §9.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from agentiam_core.decision import OracleUnavailable
from agentiam_core.taint import (
    DEFAULT_MAX_SOURCES,
    DEFAULT_TTL,
    Label,
    SourceIndex,
    TaintIndex,
    TaintVerdict,
    UnreadableBodyError,
    UnreadableRead,
    index_body,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import timedelta
    from uuid import UUID

    from redis.asyncio import Redis

    from agentiam_core.taint import Source

__all__ = [
    "CHANNEL",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_STALENESS_S",
    "DEFAULT_PULL_INTERVAL_S",
    "KEY_PREFIX",
    "Observation",
    "TaintTracker",
    "Tee",
]

logger = logging.getLogger(__name__)

CHANNEL: Final = "agentiam:taint"
KEY_PREFIX: Final = "agentiam:taint:"
#: The most of one response the PEP buffers to index (spec 13 §3). An untrusted response past
#: it is an unreadable read, so the cap costs escalations, never misses.
DEFAULT_MAX_BODY_BYTES: Final = 256 * 1024
DEFAULT_PULL_INTERVAL_S: Final = 15.0
#: Four missed pulls. One late pull from ordinary jitter does not trip it; a dead Redis does.
DEFAULT_MAX_STALENESS_S: Final = 60.0
#: How long sharing one read may hold the last chunk of its response.
DEFAULT_PUBLISH_TIMEOUT_S: Final = 1.0

Item = SourceIndex | UnreadableRead


@dataclass(frozen=True, slots=True)
class Observation:
    """What the gateway needs to index one allowed read: carried on `Authorized`."""

    task_id: UUID
    source: Source
    label: Label


class Tee:
    """A copy of one response, capped, indexed when it ends."""

    def __init__(
        self,
        tracker: TaintTracker,
        observation: Observation,
        *,
        content_encoding: str | None,
        limit: int,
    ) -> None:
        """Start an empty buffer for `observation`'s response."""
        self._tracker = tracker
        self._observation = observation
        self._encoding = (content_encoding or "identity").strip().lower()
        self._limit = limit
        self._buffer = bytearray()
        self._over = False
        self._done = False

    def feed(self, chunk: bytes) -> None:
        """Copy one forwarded chunk, until the cap; past it the copy is dropped."""
        if self._over or self._done:
            return
        if len(self._buffer) + len(chunk) > self._limit:
            self._over = True
            self._buffer = bytearray()
            return
        self._buffer += chunk

    def _item(self) -> Item | None:
        observation = self._observation
        if self._encoding not in {"identity", ""}:
            # The proxy forwards raw bytes and never decompresses (`app.py`), so it cannot see in.
            reason = f"content-encoding {self._encoding}"
        elif self._over:
            reason = f"the response is over {self._limit} bytes"
        else:
            try:
                return index_body(
                    bytes(self._buffer), source=observation.source, label=observation.label
                )
            except UnreadableBodyError as exc:
                reason = str(exc)
        if observation.label is Label.TRUSTED:
            # An unreadable trusted response vouches for nothing, and nothing else happens.
            return None
        return UnreadableRead(observation.source, reason)

    async def finish(self) -> None:
        """Index the whole response and share it: awaited before the last chunk goes out."""
        if self._done:
            return
        self._done = True
        item = self._item()
        if item is not None:
            await self._tracker.record(self._observation.task_id, item)

    def abandon(self) -> None:
        """The stream ended early: index what was forwarded, without awaiting anything."""
        if self._done:
            return
        self._done = True
        item = self._item()
        if item is not None:
            self._tracker.record_nowait(self._observation.task_id, item)


def _parse_item(data: object) -> Item:
    """One read as `to_json()` wrote it.

    Raises:
        ValueError: Not a read.
    """
    if isinstance(data, dict) and "unreadable" in data:
        return UnreadableRead.from_json(data)
    return SourceIndex.from_json(data)


class TaintTracker:
    """The PEP's taint state: the oracle `decide()` reads and the sink the gateway feeds."""

    def __init__(
        self,
        *,
        redis_client: Redis | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        pull_interval_s: float = DEFAULT_PULL_INTERVAL_S,
        max_staleness_s: float = DEFAULT_MAX_STALENESS_S,
        publish_timeout_s: float = DEFAULT_PUBLISH_TIMEOUT_S,
        resubscribe_delay_s: float = 1.0,
        ttl: timedelta = DEFAULT_TTL,
        max_sources: int = DEFAULT_MAX_SOURCES,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Hold the index; with `redis_client`, nothing is shared until `start()` is awaited.

        Args:
            redis_client: Where reads are shared with other PEPs. `None` for a PEP that is the
                only one, which is never stale. Not owned: the caller closes it.
            max_body_bytes: The cap on one buffered response (spec 13 §3).
            pull_interval_s: The backstop pull's period.
            max_staleness_s: How old the last successful pull may be before `check()` refuses
                to answer (spec 13 §7).
            publish_timeout_s: How long sharing one read may hold its response's last chunk.
            resubscribe_delay_s: Backoff after a dropped subscription.
            ttl: How long a task outlives its last read, here and in Redis.
            max_sources: Reads indexed per task before the task fails closed.
            now: Injected clock.
        """
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        self._redis = redis_client
        self._max_body_bytes = max_body_bytes
        self._pull_interval_s = pull_interval_s
        self._max_staleness_s = max_staleness_s
        self._publish_timeout_s = publish_timeout_s
        self._resubscribe_delay_s = resubscribe_delay_s
        self._ttl = ttl
        self._now = now
        self._index = TaintIndex(ttl=ttl, max_sources=max_sources)
        self._last_pull_at: datetime | None = None
        self._unpublished: list[tuple[str, Item]] = []
        self._tasks: list[asyncio.Task[None]] = []
        self._background: set[asyncio.Task[None]] = set()
        #: For `/readyz`: reads indexed here, reads heard from other PEPs, failed publishes.
        self.counts: dict[str, int] = {
            "indexed": 0,
            "unreadable": 0,
            "merged": 0,
            "publish_failed": 0,
        }

    # -- the oracle -----------------------------------------------------------------------

    def check(
        self, task_id: UUID, sinks: Mapping[str, str], pinned: Mapping[str, str]
    ) -> TaintVerdict:
        """Spec 13 §5's verdict for one request's sink values.

        Raises:
            OracleUnavailable: Redis is configured and no pull has succeeded within
                `max_staleness_s` (spec 13 §7). `decide()` escalates the request.
        """
        if self._redis is not None:
            if self._last_pull_at is None:
                raise OracleUnavailable("taint state has not been loaded from Redis yet")
            age = (self._now() - self._last_pull_at).total_seconds()
            if age > self._max_staleness_s:
                raise OracleUnavailable(
                    f"taint state is {age:.0f} s old, over the {self._max_staleness_s:.0f} s limit"
                )
        return self._index.check(task_id, sinks, pinned)

    # -- observation ----------------------------------------------------------------------

    def tee(self, observation: Observation, *, content_encoding: str | None) -> Tee:
        """A copy of one allowed read's response, for the gateway to feed."""
        return Tee(self, observation, content_encoding=content_encoding, limit=self._max_body_bytes)

    def _add(self, task_id: UUID | str, item: Item) -> None:
        self._index.add(task_id, item, now=self._now())
        self.counts["unreadable" if isinstance(item, UnreadableRead) else "indexed"] += 1

    async def record(self, task_id: UUID | str, item: Item) -> None:
        """Index one read here, then share it, bounded by `publish_timeout_s`."""
        self._add(task_id, item)
        if self._redis is None:
            return
        try:
            await asyncio.wait_for(self._publish(str(task_id), item), self._publish_timeout_s)
        except Exception:
            self.counts["publish_failed"] += 1
            self._unpublished.append((str(task_id), item))
            logger.warning(
                "could not share a taint read; retrying after the next pull", exc_info=True
            )

    def record_nowait(self, task_id: UUID | str, item: Item) -> None:
        """Index one read here and share it in the background."""
        self._add(task_id, item)
        if self._redis is None:
            return
        self._unpublished.append((str(task_id), item))
        with contextlib.suppress(RuntimeError):  # no running loop: the next pull flushes it
            task = asyncio.get_running_loop().create_task(self._flush())
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def _publish(self, task_id: str, item: Item) -> None:
        assert self._redis is not None  # noqa: S101 - callers check
        body = item.to_json()
        key = KEY_PREFIX + task_id
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.hset(key, item.source.decision_id, json.dumps(body, separators=(",", ":")))
            pipe.expire(key, int(self._ttl.total_seconds()))
            pipe.publish(
                CHANNEL, json.dumps({"task_id": task_id, "item": body}, separators=(",", ":"))
            )
            await pipe.execute()

    async def _flush(self) -> None:
        pending, self._unpublished = self._unpublished, []
        for index, (task_id, item) in enumerate(pending):
            try:
                await asyncio.wait_for(self._publish(task_id, item), self._publish_timeout_s)
            except Exception:
                self._unpublished.extend(pending[index:])
                logger.warning("could not share %d taint read(s); will retry", len(pending) - index)
                return

    # -- sharing --------------------------------------------------------------------------

    def merge(self, task_id: str, raw: bytes | str) -> bool:
        """Merge one read another PEP shared; whether it parsed."""
        try:
            item = _parse_item(json.loads(raw))
        except ValueError:
            logger.warning("ignored a malformed taint read for task %s", task_id)
            return False
        self._index.add(task_id, item, now=self._now())
        self.counts["merged"] += 1
        return True

    def handle_push(self, raw: bytes | str) -> bool:
        """One `agentiam:taint` message; whether it parsed."""
        try:
            message = json.loads(raw)
            task_id = str(message["task_id"])
            item = _parse_item(message["item"])
        except (ValueError, KeyError, TypeError):
            logger.warning("ignored a malformed taint message")
            return False
        self._index.add(task_id, item, now=self._now())
        self.counts["merged"] += 1
        return True

    async def pull_once(self) -> bool:
        """Re-read every `agentiam:taint:*` hash; whether it succeeded.

        Only a success moves the staleness clock. Unshared reads are retried afterwards, and
        tasks with no new read for `ttl` are forgotten.
        """
        if self._redis is None:
            return True
        try:
            async for key in self._redis.scan_iter(match=KEY_PREFIX + "*", count=500):
                name = key.decode() if isinstance(key, bytes) else str(key)
                task_id = name[len(KEY_PREFIX) :]
                for raw in (await self._redis.hgetall(key)).values():
                    self.merge(task_id, raw)
        except Exception:
            logger.warning("taint pull failed", exc_info=True)
            return False
        self._last_pull_at = self._now()
        self._index.expire(now=self._now())
        if self._unpublished:
            await self._flush()
        return True

    async def start(self) -> None:
        """Load once before serving, then run the subscription and the backstop pull.

        A failed boot load leaves `check()` refusing (sinks escalate) until a pull succeeds.
        """
        if self._redis is None or self._tasks:
            return
        await self.pull_once()
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._subscribe_loop()),
            loop.create_task(self._pull_loop()),
        ]

    async def aclose(self) -> None:
        """Stop the background work. Idempotent."""
        tasks = [*self._tasks, *self._background]
        self._tasks = []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _pull_loop(self) -> None:
        while True:
            await asyncio.sleep(self._pull_interval_s)
            await self.pull_once()

    async def _subscribe_loop(self) -> None:
        while True:
            try:
                await self._listen_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("taint subscription dropped; retrying", exc_info=True)
                await asyncio.sleep(self._resubscribe_delay_s)

    async def _listen_once(self) -> None:
        assert self._redis is not None  # noqa: S101 - `start()` checks
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(CHANNEL)
        try:
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    self.handle_push(message["data"])
        finally:
            await pubsub.unsubscribe(CHANNEL)
            await pubsub.aclose()  # type: ignore[no-untyped-call]

    def status(self) -> dict[str, object]:
        """What `/readyz` reports."""
        age = (
            None
            if self._last_pull_at is None
            else round((self._now() - self._last_pull_at).total_seconds(), 1)
        )
        return {
            "shared": self._redis is not None,
            "tasks": self._index.task_count,
            "last_pull_age_s": age,
            "unpublished": len(self._unpublished),
            **self.counts,
        }
