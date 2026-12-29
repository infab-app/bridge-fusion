"""Holds palette replies until the web app confirms that it has them.

Fusion delivers `sendInfoToHTML` only while the palette is visible. A reply that
the add-in sends while the palette is hidden is lost. The outbox keeps every
final reply (`-complete`, `-error`) and the latest `-progress` of each request,
so the web app can ask for them again with `get-replies`.

Nothing in this module imports adsk, so unit tests can run it outside Fusion.
"""

import threading
import time
from typing import Any, Callable, Iterable, Optional

import bridge_config as config

from bridge_lib.messages import request_id_of

_FINAL_SUFFIXES = ("-complete", "-error")
_PROGRESS_SUFFIX = "-progress"


class Outbox:
    def __init__(
        self, clock: Callable[[], float] = time.time, max_age: float = config.OUTBOX_MAX_AGE
    ):
        self._clock = clock
        self._max_age = max_age
        self._lock = threading.Lock()
        self._final: dict[str, dict] = {}
        self._progress: dict[str, dict] = {}
        self._running: dict[str, float] = {}

    def start(self, request_id: Optional[str]):
        """Marks a request as running. Its final reply clears the mark."""
        if not request_id:
            return
        with self._lock:
            self._prune_locked()
            if request_id not in self._final:
                self._running[request_id] = self._clock()

    def record(self, event: str, payload: Any):
        """Keeps a reply. Replies without a requestId are not kept."""
        rid = request_id_of(payload)
        if rid is None:
            return
        entry = {"event": event, "payload": payload, "createdAt": self._clock()}
        with self._lock:
            if event.endswith(_FINAL_SUFFIXES):
                self._final[rid] = entry
                self._progress.pop(rid, None)
                self._running.pop(rid, None)
            elif event.endswith(_PROGRESS_SUFFIX):
                if rid not in self._final:
                    self._progress[rid] = entry

    def ack(self, request_ids: Iterable[str]) -> int:
        """Deletes the replies of these requests. Returns how many final replies it deleted."""
        removed = 0
        with self._lock:
            for rid in request_ids:
                if self._final.pop(rid, None) is not None:
                    removed += 1
                self._progress.pop(rid, None)
        return removed

    def status(self, request_ids: Iterable[str]) -> dict:
        """Sorts request ids into running, held (final reply kept) and unknown."""
        running: list[str] = []
        held: list[str] = []
        unknown: list[str] = []
        with self._lock:
            self._prune_locked()
            for rid in request_ids:
                if rid in self._final:
                    held.append(rid)
                elif rid in self._running or rid in self._progress:
                    running.append(rid)
                else:
                    unknown.append(rid)
        return {"running": running, "held": held, "unknown": unknown}

    def replay(self, request_ids: Iterable[str]) -> list[tuple[str, Any]]:
        """Returns the replies to send again. Progress of running requests comes first."""
        ids = list(request_ids)
        progress: list[tuple[str, Any]] = []
        finals: list[tuple[str, Any]] = []
        with self._lock:
            for rid in ids:
                final = self._final.get(rid)
                if final is not None:
                    finals.append((final["event"], final["payload"]))
                    continue
                latest = self._progress.get(rid)
                if latest is not None:
                    progress.append((latest["event"], latest["payload"]))
        return progress + finals

    def _prune_locked(self):
        limit = self._clock() - self._max_age
        for store in (self._final, self._progress):
            for rid in [r for r, e in store.items() if e["createdAt"] < limit]:
                del store[rid]
        for rid in [r for r, t in self._running.items() if t < limit]:
            del self._running[rid]
