"""Thread-safe event ring for the external API.

Every hook in Glados publishes through `publish(shared_data, topic, type, **data)`,
which is a no-op while the API is off (`shared_data.api_events is None`), so the
hooks cost one attribute read when nobody listens.

An event is a plain dict ``{seq, t, topic, type, data}``. ``seq`` increases by one
per published event and is what clients resume from: a long-poll asks for
everything after the last ``seq`` it saw, and a WebSocket subscriber reads the same
ring. One mechanism serves both, so a client that falls behind by more than the
ring holds is told so (a ``gap`` event) rather than silently missing events.

`publish` is O(1) and never blocks on a client: it appends under a lock, wakes
long-pollers via a `Condition` and async subscribers via
`loop.call_soon_threadsafe`. Hot topics (``frame``, ``rt.result``) are rate limited
per key at publish time.
"""
from __future__ import annotations

import collections
import itertools
import logging
import threading
import time
from collections.abc import Iterable
from typing import Any

logger = logging.getLogger(__name__)

#: Events kept for resuming clients.
DEFAULT_RING_SIZE = 2000


def event_name(event: dict) -> str:
    """``"<topic>.<type>"``, e.g. ``"mda.finished"``."""
    return f"{event['topic']}.{event['type']}"


def matches(event: dict, topics: Iterable[str] | None) -> bool:
    """True when `event` passes a topic filter.

    A filter entry matches when the event's ``topic`` or ``topic.type`` equals it
    or starts with it followed by a dot; ``*`` (or an empty filter) matches all.
    """
    if not topics:
        return True
    name = event_name(event)
    for t in topics:
        if t in ("*", ""):
            return True
        if name == t or event["topic"] == t or name.startswith(t + "."):
            return True
    return False


def parse_topics(value) -> list[str] | None:
    """A ``topics=a,b`` query value (str or list) into a list, or None for all."""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.split(",")
    out = [v.strip() for v in value if v and v.strip()]
    return out or None


class EventBus:
    """Bounded ring of events with blocking and async readers."""

    def __init__(self, maxlen: int = DEFAULT_RING_SIZE,
                 rate_limits_hz: dict[str, float] | None = None):
        self._ring: collections.deque = collections.deque(maxlen=maxlen)
        self._cond = threading.Condition()
        self._seq = itertools.count(1)
        self._last_seq = 0
        #: topic or topic.type -> max events per second per rate key.
        self.rate_limits_hz: dict[str, float] = dict(rate_limits_hz or {})
        self._last_emit: dict[Any, float] = {}
        self._subscribers: dict[int, tuple] = {}
        self._sub_ids = itertools.count(1)
        self.dropped_by_rate_limit = 0

    # ------------------------------------------------------------ publishing

    @property
    def last_seq(self) -> int:
        return self._last_seq

    def _rate_limited(self, topic: str, type_: str, rate_key) -> bool:
        hz = self.rate_limits_hz.get(f"{topic}.{type_}", self.rate_limits_hz.get(topic))
        if not hz or hz <= 0:
            return False
        key = (topic, type_, rate_key)
        now = time.monotonic()
        last = self._last_emit.get(key)
        if last is not None and now - last < 1.0 / hz:
            return True
        self._last_emit[key] = now
        return False

    def publish(self, topic: str, type_: str, data: dict | None = None,
                rate_key=None) -> int | None:
        """Append one event. Returns its seq, or None when rate limited."""
        with self._cond:
            if self._rate_limited(topic, type_, rate_key):
                self.dropped_by_rate_limit += 1
                return None
            seq = next(self._seq)
            event = {"seq": seq, "t": time.time(), "topic": topic, "type": type_,
                     "data": data or {}}
            self._ring.append(event)
            self._last_seq = seq
            self._cond.notify_all()
            subscribers = list(self._subscribers.values())
        for loop, flag in subscribers:
            try:
                loop.call_soon_threadsafe(flag.set)
            except RuntimeError:
                # The subscriber's loop closed; it unsubscribes itself on exit.
                pass
        return seq

    # --------------------------------------------------------------- reading

    @staticmethod
    def _filter(ring: list, seq: int, topics) -> tuple[list[dict], bool]:
        gap = bool(ring) and ring[0]["seq"] > seq + 1
        return [e for e in ring if e["seq"] > seq and matches(e, topics)], gap

    def since(self, seq: int, topics=None) -> tuple[list[dict], bool, int]:
        """Events with ``seq`` greater than `seq` matching `topics`.

        Returns ``(events, gap, upto)``. `gap` is True when events after `seq`
        were already dropped from the ring (the client fell too far behind).
        `upto` is the newest seq this answer covers -- matching or not -- and is
        what the client resumes from, so events it filtered out are not
        re-scanned (and cannot later read as a gap).
        """
        with self._cond:
            ring = list(self._ring)
            upto = self._last_seq
        events, gap = self._filter(ring, seq, topics)
        return events, gap, max(upto, seq)

    def wait_since(self, seq: int, timeout: float, topics=None) -> tuple[list[dict], bool, int]:
        """Like `since`, but block up to `timeout` seconds for a matching event."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            events, gap, upto = self.since(seq, topics)
            if events or gap:
                return events, gap, upto
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return [], False, upto
            seq = upto
            with self._cond:
                self._cond.wait_for(lambda: self._last_seq > upto, timeout=remaining)

    # ------------------------------------------------------- async readers

    def subscribe(self, loop, flag) -> int:
        """Register an asyncio `flag` (an `asyncio.Event`) set on every publish."""
        sub_id = next(self._sub_ids)
        with self._cond:
            self._subscribers[sub_id] = (loop, flag)
        return sub_id

    def unsubscribe(self, sub_id: int) -> None:
        with self._cond:
            self._subscribers.pop(sub_id, None)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)


def get_bus(shared_data) -> EventBus | None:
    return getattr(shared_data, "api_events", None) if shared_data is not None else None


def publish(shared_data, topic: str, type_: str, rate_key=None, **data) -> None:
    """Publish an event if the API is running; never raises.

    This is the call the hooks throughout Glados make. Keep `data` small and
    JSON-friendly (it is serialised when sent, via `serialize.jsonable`).
    """
    bus = get_bus(shared_data)
    if bus is None:
        return
    try:
        bus.publish(topic, type_, data, rate_key=rate_key)
    except Exception:  # noqa: BLE001 -- a hook must never break its caller
        logger.debug("API event publish failed (%s.%s)", topic, type_, exc_info=True)
