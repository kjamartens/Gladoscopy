"""The newest frame Glados acquired, for ``GET /images/latest`` and the frame stream.

Written by the frame hook on whichever thread delivers frames (the frame-ring
consumer, or pycromanager's image callback) -- one lock, one assignment, one
notify. It holds a *reference* to the frame, not a copy: every producer hands on
a freshly allocated array (MIL's pop/get calls and pycromanager's callbacks all
allocate per frame), and the display path copies *into* its own layer buffer
rather than reusing the incoming array.
"""
from __future__ import annotations

import threading
import time


class LatestFrameSlot:
    def __init__(self):
        self._cond = threading.Condition()
        self._image = None
        self._metadata = None
        self._t = None
        self._counter = 0
        self._source = None

    @property
    def counter(self) -> int:
        return self._counter

    def put(self, image, metadata=None, source: str | None = None) -> int:
        with self._cond:
            self._counter += 1
            self._image = image
            self._metadata = metadata
            self._t = time.time()
            self._source = source
            self._cond.notify_all()
            return self._counter

    def get(self):
        """``(image, metadata, counter, t, source)``; image None if nothing yet."""
        with self._cond:
            return self._image, self._metadata, self._counter, self._t, self._source

    def wait_newer(self, after: int, timeout: float):
        """Block until a frame with counter > `after` exists (or timeout); return `get()`."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._counter <= after:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._image, self._metadata, self._counter, self._t, self._source

    def clear(self) -> None:
        with self._cond:
            self._image = None
            self._metadata = None
