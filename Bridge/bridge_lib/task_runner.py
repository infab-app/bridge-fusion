"""Busy lock for Fusion actions and a worker thread for network work.

Fusion API calls must run on the main thread. Downloads and uploads can take
minutes, so they run on a worker thread. The worker puts its result in a queue
and fires the custom event `Bridge_TaskDone`. Fusion then calls the event
handler on the main thread, and the handler runs the callbacks.

Only `install_fusion` touches adsk. Unit tests run the rest outside Fusion.
"""

import threading
import traceback
from collections import deque
from typing import Any, Callable, Optional


class BusyLock:
    """One lock for all Fusion actions (export, upload, open-file, cam-*).

    `acquire` returns a token, or None when another action holds the lock.
    Only the holder of the token can release the lock.
    """

    def __init__(self, on_release: Optional[Callable[[], None]] = None):
        self._lock = threading.Lock()
        self._holder: Optional[dict] = None
        self._token: Optional[object] = None
        # Runs after each release, outside the lock (the add-in sends a new bridge-context).
        self.on_release = on_release

    @property
    def current(self) -> Optional[dict]:
        """Returns `{ "action", "requestId" }` of the running action, or None."""
        with self._lock:
            return dict(self._holder) if self._holder else None

    def acquire(self, action: str, request_id: Optional[str]) -> Optional[object]:
        with self._lock:
            if self._holder is not None:
                return None
            self._holder = {"action": action, "requestId": request_id}
            self._token = object()
            return self._token

    def release(self, token: Optional[object]):
        with self._lock:
            if token is None or token is not self._token:
                return
            self._holder = None
            self._token = None
        if self.on_release is not None:
            try:
                self.on_release()
            except Exception:
                pass


def _spawn_daemon(target: Callable[[], None]):
    thread = threading.Thread(target=target, name="BridgeTask")
    thread.daemon = True
    thread.start()


class TaskRunner:
    """Runs work on a worker thread and its callbacks on the main thread."""

    def __init__(
        self,
        fire: Optional[Callable[[], Any]] = None,
        spawn: Callable[[Callable[[], None]], None] = _spawn_daemon,
        on_callback_error: Optional[Callable[[str], None]] = None,
    ):
        self._fire = fire
        self._spawn = spawn
        self._queue: deque = deque()
        self._lock = threading.Lock()
        self._on_callback_error = on_callback_error
        self._event = None
        self._handler = None
        self._app = None
        self._event_id: Optional[str] = None

    def run(
        self,
        work: Callable[[Callable[[dict], None]], Any],
        on_done: Callable[[Any, Optional[BaseException]], None],
        on_progress: Optional[Callable[[dict], None]] = None,
    ):
        """Runs `work(report)` on a worker thread.

        `report(payload)` queues a progress callback. When the work ends,
        `on_done(result, error)` runs on the main thread. Without a custom event
        (tests, or a failed registration), the work runs on this thread.
        """
        if self._fire is None:
            self._run_inline(work, on_done, on_progress)
            return

        def report(payload: dict):
            if on_progress is not None:
                self._post(on_progress, (payload,))

        def target():
            try:
                result = work(report)
            except BaseException as error:
                self._post(on_done, (None, error))
                return
            self._post(on_done, (result, None))

        self._spawn(target)

    def _run_inline(self, work, on_done, on_progress):
        def report(payload: dict):
            if on_progress is not None:
                self._call(on_progress, (payload,))

        try:
            result = work(report)
        except BaseException as error:
            self._call(on_done, (None, error))
            return
        self._call(on_done, (result, None))

    def _post(self, fn: Callable, args: tuple):
        with self._lock:
            self._queue.append((fn, args))
        fire = self._fire
        try:
            if fire is not None:
                fire()
        except Exception:
            # The next drain (event or palette message) runs the callback.
            pass

    def drain(self):
        """Runs the queued callbacks. Call it on the main thread only."""
        while True:
            with self._lock:
                if not self._queue:
                    return
                fn, args = self._queue.popleft()
            self._call(fn, args)

    def _call(self, fn: Callable, args: tuple):
        try:
            fn(*args)
        except Exception:
            if self._on_callback_error is not None:
                self._on_callback_error(traceback.format_exc())

    def install_fusion(self, app, event_id: str):
        """Registers the custom event that runs `drain` on the main thread."""
        import adsk.core

        runner = self

        class _TaskDoneHandler(adsk.core.CustomEventHandler):
            def __init__(self):
                super().__init__()

            def notify(self, args):
                runner.drain()

        event = app.registerCustomEvent(event_id)
        handler = _TaskDoneHandler()
        event.add(handler)
        self._event = event
        self._handler = handler
        self._app = app
        self._event_id = event_id
        self._fire = lambda: app.fireCustomEvent(event_id, "")

    def uninstall_fusion(self):
        self._fire = None
        if self._app is not None and self._event_id:
            try:
                if self._event is not None and self._handler is not None:
                    self._event.remove(self._handler)
            except Exception:
                pass
            try:
                self._app.unregisterCustomEvent(self._event_id)
            except Exception:
                pass
        self._event = None
        self._handler = None
        self._app = None
        self._event_id = None
