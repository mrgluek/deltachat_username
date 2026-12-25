"""Small in-memory sliding-window limiter, shared by the Delta Chat command handlers and the web routes."""
import threading
import time
from typing import Dict, Hashable, List


class SlidingWindowLimiter:
    """Allows `limit` hits per key within `window` seconds; the number of keys is bounded.

    hit() records the attempt and returns False once the key is over its budget. Attempts
    made while limited are not recorded, so a client that keeps trying is let through again
    one window after its last allowed hit."""

    def __init__(self, limit: int, window: float, max_keys: int = 20000):
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._hits: Dict[Hashable, List[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: Hashable) -> bool:
        if self.limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - self.window
        with self._lock:
            stamps = [t for t in self._hits.get(key, ()) if t > cutoff]
            if len(stamps) >= self.limit:
                self._hits[key] = stamps
                return False
            if key not in self._hits and len(self._hits) >= self.max_keys:
                self._prune_locked(cutoff)
                if len(self._hits) >= self.max_keys:
                    # still full of live keys: forget the oldest one rather than grow
                    del self._hits[next(iter(self._hits))]
            stamps.append(now)
            self._hits[key] = stamps
            return True

    def full(self, key: Hashable) -> bool:
        """Whether the key is over its budget now; records nothing."""
        if self.limit <= 0:
            return False
        cutoff = time.monotonic() - self.window
        with self._lock:
            return sum(1 for t in self._hits.get(key, ()) if t > cutoff) >= self.limit

    def _prune_locked(self, cutoff: float) -> None:
        for key in [k for k, v in self._hits.items() if not v or max(v) <= cutoff]:
            del self._hits[key]

    def prune(self) -> None:
        with self._lock:
            self._prune_locked(time.monotonic() - self.window)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()

    def __len__(self) -> int:
        return len(self._hits)
