"""iTerm2 Python API screen reads over one long-lived connection (P-01,
P-04, P-60, W-10).

Why: iTerm2 answers AppleScript on its main thread, and `text of session`
returns the whole scrollback, so the batched snapshot blocked typing for
about a second every 2 s. The Python API's `async_get_screen_contents`
returns only the visible lines and runs off a websocket.

Layout (window/tab/session order, tty, name, `is processing`) still comes
from a small AppleScript (`iterm.LAYOUT_SCRIPT`), because the API's window
ids don't match AppleScript's and the go-to / close / send hints depend on
those. This module supplies only screen text and paths.

One `ApiClient` owns a private asyncio loop on a daemon thread and one
connection. Sync callers (the iTerm worker, the colors poller) submit
coroutines and wait, so requests are serialized by the loop. It never
uses `iterm2.run_until_complete` / `run_forever`: they call `sys.exit` on
a refused connection, which would kill the calling thread.
"""
import asyncio
import contextlib
import dataclasses
import json
import os
import threading
import time

from everwatch.engine.itermcolor import ColorApiUnavailable
from everwatch.engine.snapshot import ItermSnapshot, PathsSnapshot

CALL_TIMEOUT = 8
MIN_BACKOFF = 2
MAX_BACKOFF = 30


class ApiError(Exception):
    """The API call failed or was skipped during reconnect backoff."""


def screen_text(contents):
    """ScreenContents -> text, one row per line (the shape `tail_lines()`
    and the prompt detector already expect)."""
    return '\n'.join(contents.line(i).string
                     for i in range(contents.number_of_lines))


async def _read_screen(connection, uid):
    """Visible text of the session whose GUID is `uid`, or None if iTerm2
    doesn't know it. Reads by GUID rather than walking `app.windows`:
    that walk omits some panes AppleScript still lists (e.g. in tabs with
    a zoomed pane), which would leave them without text."""
    from iterm2 import api_pb2, rpc, screen
    reply = await rpc.async_get_screen_contents(connection, uid, None, False)
    resp = reply.get_buffer_response
    if resp.status != api_pb2.GetBufferResponse.Status.Value('OK'):
        return None
    return screen_text(screen.ScreenContents(resp))


async def fetch_texts(connection, uids):
    """{uid: visible text} for each readable session in `uids`."""
    out = {}
    for uid in uids:
        text = await _read_screen(connection, uid)
        if text is not None:
            out[uid] = text
    return out


async def fetch_text(connection, uid):
    return await _read_screen(connection, uid)


async def fetch_path_pairs(connection, uids):
    """[(uid, path)] from each session's `path` variable."""
    from iterm2 import api_pb2, rpc
    out = []
    for uid in uids:
        reply = await rpc.async_variable(connection, uid, [], ['path'])
        resp = reply.variable_response
        if resp.status != api_pb2.VariableResponse.Status.Value('OK'):
            continue
        path = json.loads(resp.values[0]) if resp.values else ''
        out.append((uid, path or ''))
    return out


def merge(layout, texts, at=0.0):
    """Layout snapshot (text empty) + {uid: text} -> ItermSnapshot. A
    session the API couldn't read (tmux pane, tab closing mid-poll) keeps
    empty text rather than sending every session back to AppleScript."""
    sessions = [dataclasses.replace(s, text=texts.get(s.uid, ''))
                for s in layout.sessions]
    return ItermSnapshot(sessions=tuple(sessions), at=at)


def paths_snapshot(pairs, at=0.0):
    return PathsSnapshot(paths=tuple(pairs), at=at)


class ApiClient:
    """Shared, lazily-connected iTerm2 API connection. Thread-safe."""

    def __init__(self, monotonic=time.monotonic, timeout=CALL_TIMEOUT):
        self._mono = monotonic
        self._timeout = timeout
        self._lock = threading.Lock()
        self._loop = None
        self._thread = None
        self._conn = None            # touched only on the loop thread
        self._conn_lock = None       # asyncio.Lock, made on the loop thread
        self._closed = False
        self._retry_at = 0.0
        self._backoff = MIN_BACKOFF
        self.last_error = ''
        self.last_exc = None

    def usable(self):
        """False when the package is missing or a recent failure has the
        client skipping calls, so callers can skip work that only feeds
        an API read."""
        try:
            import iterm2  # noqa: F401
        except ImportError:
            return False
        return self._mono() >= self._retry_at

    def run(self, fn):
        """Run `async fn(connection)` and return its result. Raises
        ColorApiUnavailable (package missing; permanent) or ApiError."""
        try:
            import iterm2  # noqa: F401 — import error is the availability check
        except ImportError as e:
            raise ColorApiUnavailable(str(e)) from e
        with self._lock:
            if self._closed:
                raise ApiError('client closed')
            if self._mono() < self._retry_at:
                raise ApiError(self.last_error or
                               'iTerm2 API unavailable') from self.last_exc
            loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(self._invoke(fn), loop)
        try:
            result = future.result(self._timeout)
        except Exception as e:
            future.cancel()
            self._failed(e)
            raise ApiError(self.last_error) from e
        with self._lock:
            self._backoff = MIN_BACKOFF
        return result

    @property
    def active(self):
        """True once a call has succeeded and none has failed since."""
        return self._conn is not None and self._mono() >= self._retry_at

    def close(self):
        with self._lock:
            self._closed = True
            loop, thread = self._loop, self._thread
            self._loop = self._thread = None
        if loop is None:
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(3)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2)
        if not loop.is_running():
            loop.close()

    # -- internals

    def _ensure_loop(self):
        if self._loop is None or not self._thread.is_alive():
            self._conn = self._conn_lock = None
            loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=loop.run_forever, name='iterm-api', daemon=True)
            self._loop = loop
            self._thread.start()
        return self._loop

    async def _invoke(self, fn):
        import iterm2
        if self._conn_lock is None:  # no await since the check: loop-safe
            self._conn_lock = asyncio.Lock()
        async with self._conn_lock:  # one connection for both threads
            if self._conn is None:
                # A refused connection prints a troubleshooting notice to
                # stderr; the poller reports the failure itself.
                try:
                    with open(os.devnull, 'w') as devnull, \
                            contextlib.redirect_stderr(devnull):
                        self._conn = await iterm2.Connection.async_create()
                except SystemExit as e:
                    # iterm2 calls sys.exit when iTerm2 rejects the
                    # package version; that must not kill this thread.
                    raise ApiError('iterm2 package rejected by iTerm2 '
                                   '(upgrade it)') from e
        return await fn(self._conn)

    @staticmethod
    def _is_call_error(exc):
        """An error from one RPC on a healthy connection, as opposed to a
        connect failure, timeout or dropped socket."""
        return type(exc).__name__ == 'RPCException' or \
            isinstance(exc, (ValueError, KeyError, AttributeError))

    def _failed(self, exc):
        self.last_error = str(exc) or type(exc).__name__
        self.last_exc = exc
        if self._is_call_error(exc):
            return  # fail this call only; keep the connection and cadence
        with self._lock:
            self._retry_at = self._mono() + self._backoff
            self._backoff = min(self._backoff * 2, MAX_BACKOFF)
            loop = self._loop
        if loop is not None:
            asyncio.run_coroutine_threadsafe(self._drop(), loop)

    async def _shutdown(self):
        """Close the connection and cancel the library's reader task, so
        stopping doesn't print a "connection closed" traceback."""
        await self._drop()
        me = asyncio.current_task()
        tasks = [t for t in asyncio.all_tasks() if t is not me]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _drop(self):
        conn, self._conn = self._conn, None
        ws = getattr(conn, 'websocket', None)
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
