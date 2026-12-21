"""itermapi.py: screen reads over the shared iTerm2 Python API connection
(P-01, P-04, P-60, W-10), against a fake `iterm2` module injected via
sys.modules. No sockets: the fake Connection never touches the network."""
import sys
import types
import unittest
from unittest import mock

from everwatch.engine import itermapi
from everwatch.engine.itermcolor import ColorApiUnavailable
from everwatch.engine.snapshot import ItermSnapshot, SessionInfo
from everwatch.sources.real import RealSource


class _Line:
    def __init__(self, string):
        self.string = string


class _Contents:
    def __init__(self, resp):
        self._lines = resp.lines
        self.number_of_lines = len(resp.lines)

    def line(self, i):
        return _Line(self._lines[i])


class _Conn:
    websocket = None


def _fake_iterm2(screens, paths=None, create=None):
    """Fake `iterm2` package: `screens` {guid: [rows]} and `paths`
    {guid: json string}. Unknown guids answer a non-OK status."""
    paths = paths or {}
    mod = types.ModuleType('iterm2')

    async def async_create():
        if create is not None:
            create()
        return _Conn()
    mod.Connection = types.SimpleNamespace(async_create=async_create)

    pb = types.ModuleType('iterm2.api_pb2')
    status = lambda name: types.SimpleNamespace(
        Value=lambda n: 0 if n == 'OK' else 1)
    pb.GetBufferResponse = types.SimpleNamespace(Status=status('x'))
    pb.VariableResponse = types.SimpleNamespace(Status=status('x'))

    rpc = types.ModuleType('iterm2.rpc')

    async def async_get_screen_contents(conn, uid, rng, style):
        rows = screens.get(uid)
        resp = types.SimpleNamespace(
            status=0 if rows is not None else 1, lines=rows or [])
        return types.SimpleNamespace(get_buffer_response=resp)

    async def async_variable(conn, uid, sets, gets):
        assert gets == ['path']
        if uid not in screens:
            resp = types.SimpleNamespace(status=1, values=[])
        else:
            resp = types.SimpleNamespace(
                status=0, values=[paths[uid]] if uid in paths else [])
        return types.SimpleNamespace(variable_response=resp)
    rpc.async_get_screen_contents = async_get_screen_contents
    rpc.async_variable = async_variable

    scr = types.ModuleType('iterm2.screen')
    scr.ScreenContents = _Contents
    mod.api_pb2, mod.rpc, mod.screen = pb, rpc, scr
    return {'iterm2': mod, 'iterm2.api_pb2': pb, 'iterm2.rpc': rpc,
            'iterm2.screen': scr}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class TestHelpers(unittest.TestCase):
    def test_screen_text_joins_rows(self):  # parity: P-01
        self.assertEqual(itermapi.screen_text(_Contents(types.SimpleNamespace(lines=['a', '', 'b']))),
                         'a\n\nb')

    def test_merge_attaches_text_in_layout_order(self):  # parity: P-01
        def info(uid, ix):
            return SessionInfo(window_id=7, tab_index=1, session_index=ix,
                               uid=uid, tty='t', is_processing=True,
                               name='n', text='')
        layout = ItermSnapshot(sessions=(info('B', 1), info('A', 2)), at=1.0)
        snap = itermapi.merge(layout, {'A': 'aa', 'B': 'bb'}, at=2.0)
        self.assertEqual([(s.uid, s.text) for s in snap.sessions],
                         [('B', 'bb'), ('A', 'aa')])
        self.assertEqual(snap.at, 2.0)
        self.assertTrue(snap.sessions[0].is_processing)

    def test_merge_unreadable_session_keeps_empty_text(self):  # parity: P-01
        layout = ItermSnapshot(sessions=(SessionInfo(
            7, 1, 1, 'X', 't', False, 'n', ''),))
        snap = itermapi.merge(layout, {})
        self.assertEqual(snap.sessions[0].text, '')


class TestClient(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.client = itermapi.ApiClient(monotonic=self.clock, timeout=5)
        self.addCleanup(self.client.close)

    def _patched(self, screens=None, paths=None, create=None):
        return mock.patch.dict(sys.modules, _fake_iterm2(
            screens or {}, paths, create))

    def test_fetch_texts_reads_each_guid(self):  # parity: P-04
        with self._patched({'AAA': ['x', 'y'], 'BBB': ['z']}):
            got = self.client.run(
                lambda c: itermapi.fetch_texts(c, ['AAA', 'BBB', 'GONE']))
        self.assertEqual(got, {'AAA': 'x\ny', 'BBB': 'z'})

    def test_fetch_text_one_session_or_none(self):  # parity: W-10
        with self._patched({'AAA': ['hi']}):
            self.assertEqual(self.client.run(
                lambda c: itermapi.fetch_text(c, 'AAA')), 'hi')
            self.assertIsNone(self.client.run(
                lambda c: itermapi.fetch_text(c, 'GONE')))

    def test_fetch_paths_missing_variable_is_empty(self):  # parity: P-04
        with self._patched({'AAA': [], 'BBB': [], 'CCC': []},
                           paths={'AAA': '"/work"', 'BBB': 'null'}):
            pairs = self.client.run(
                lambda c: itermapi.fetch_path_pairs(
                    c, ['AAA', 'BBB', 'CCC', 'GONE']))
        self.assertEqual(pairs, [('AAA', '/work'), ('BBB', ''), ('CCC', '')])

    def test_connection_is_reused(self):  # parity: P-60
        created = []
        with self._patched(create=lambda: created.append(1)):
            self.client.run(lambda c: itermapi.fetch_texts(c, []))
            self.client.run(lambda c: itermapi.fetch_texts(c, []))
        self.assertEqual(len(created), 1)
        self.assertTrue(self.client.active)

    def test_package_missing_is_unavailable(self):  # parity: P-60
        with mock.patch.dict(sys.modules, {'iterm2': None}):
            self.assertFalse(self.client.usable())
            with self.assertRaises(ColorApiUnavailable):
                self.client.run(lambda c: itermapi.fetch_texts(c, []))

    def test_failure_backs_off_then_reconnects(self):  # parity: P-60
        calls = []

        def create():
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionRefusedError('off')
        read = lambda c: itermapi.fetch_texts(c, ['A'])
        with self._patched({'A': ['t']}, create=create):
            with self.assertRaises(itermapi.ApiError) as cm:
                self.client.run(read)
            self.assertIsInstance(cm.exception.__cause__,
                                  ConnectionRefusedError)
            self.assertFalse(self.client.usable())
            with self.assertRaises(itermapi.ApiError) as cm:  # skipped
                self.client.run(read)
            self.assertIsInstance(cm.exception.__cause__,
                                  ConnectionRefusedError)
            self.assertEqual(len(calls), 1)
            self.clock.now += itermapi.MIN_BACKOFF + 1
            self.assertTrue(self.client.usable())
            self.assertEqual(self.client.run(read), {'A': 't'})
        self.assertEqual(len(calls), 2)

    def test_backoff_doubles_up_to_cap(self):  # parity: P-60
        def boom():
            raise OSError('x')
        waits = []
        with self._patched(create=boom):
            for _ in range(8):
                with self.assertRaises(itermapi.ApiError):
                    self.client.run(lambda c: itermapi.fetch_texts(c, []))
                waits.append(self.client._retry_at - self.clock.now)
                self.clock.now += 1000
        self.assertEqual(waits[:3], [2, 4, 8])
        self.assertEqual(waits[-1], itermapi.MAX_BACKOFF)

    def test_close_is_idempotent_and_final(self):  # parity: P-60
        read = lambda c: itermapi.fetch_texts(c, ['A'])
        with self._patched({'A': ['t']}):
            self.client.run(read)
            self.client.close()
            self.client.close()
            with self.assertRaises(itermapi.ApiError):
                self.client.run(read)

    def test_call_error_does_not_back_off(self):  # parity: P-60
        async def bad(conn):
            raise KeyError('rpc')
        with self._patched({'A': ['t']}):
            with self.assertRaises(itermapi.ApiError):
                self.client.run(bad)
            self.assertTrue(self.client.usable())
            self.assertEqual(self.client.run(
                lambda c: itermapi.fetch_texts(c, ['A'])), {'A': 't'})

    def test_exit_from_iterm2_becomes_api_error(self):  # parity: P-60
        def create():
            raise SystemExit(1)
        with self._patched(create=create):
            with self.assertRaises(itermapi.ApiError):
                self.client.run(lambda c: itermapi.fetch_texts(c, []))
            self.assertFalse(self.client.usable())


class FakeApi:
    """ApiClient stand-in for RealSource tests."""

    def __init__(self, texts=None, error=None):
        self.texts = texts
        self.error = error
        self.last_error = ''
        self.calls = 0

    usable_now = True

    def usable(self):
        return self.usable_now

    def run(self, fn):
        self.calls += 1
        if self.error:
            raise self.error
        return self.texts

    def close(self):
        pass


LAYOUT_RAW = '\x1f'.join(['7', '1', '1', 'U1', '/dev/ttys001', 'false',
                          'zsh', ''])
FULL_RAW = '\x1f'.join(['7', '1', '1', 'U1', '/dev/ttys001', 'false', 'zsh',
                        'scrollback\nvisible'])


class TestRealSourceFallback(unittest.TestCase):
    def _run(self, script, args=(), **kw):
        return LAYOUT_RAW if 'text of' not in script else FULL_RAW

    def test_snapshot_uses_api_text(self):  # parity: P-01
        api = FakeApi(texts={'U1': 'visible'})
        src = RealSource(run=self._run, api=api)
        snap = src.fetch_snapshot(at=1.0)
        self.assertEqual(snap.sessions[0].text, 'visible')
        self.assertEqual(src.screen_source, 'api')

    def test_unavailable_package_falls_back_without_layout_call(self):  # parity: P-01
        api = FakeApi(error=ColorApiUnavailable('no pkg'))
        api.usable_now = False
        run = mock.Mock(side_effect=self._run)
        src = RealSource(run=run, api=api)
        snap = src.fetch_snapshot()
        self.assertEqual(snap.sessions[0].text, 'scrollback\nvisible')
        self.assertEqual(run.call_count, 1)
        self.assertEqual(src.screen_source, 'applescript')
        self.assertTrue(src.screen_source_detail)

    def test_unreadable_session_keeps_api_path(self):  # parity: P-01
        src = RealSource(run=self._run, api=FakeApi(texts={}))
        self.assertEqual(src.fetch_snapshot().sessions[0].text, '')
        self.assertEqual(src.screen_source, 'api')

    def test_api_drop_then_recovery(self):  # parity: P-60
        api = FakeApi(texts={'U1': 'v'})
        src = RealSource(run=self._run, api=api)
        self.assertEqual(src.fetch_snapshot().sessions[0].text, 'v')
        api.error = itermapi.ApiError('dropped')
        self.assertEqual(src.fetch_snapshot().sessions[0].text,
                         'scrollback\nvisible')
        self.assertEqual(src.screen_source, 'applescript')
        api.error = None
        self.assertEqual(src.fetch_snapshot().sessions[0].text, 'v')
        self.assertEqual(src.screen_source, 'api')

    def test_backoff_skips_api_and_layout(self):  # parity: P-60
        api = FakeApi(texts={'U1': 'v'})
        api.usable_now = False
        api.last_error = 'refused'
        run = mock.Mock(side_effect=self._run)
        src = RealSource(run=run, api=api)
        src.fetch_snapshot()
        self.assertEqual(api.calls, 0)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(src.screen_source_detail, 'refused')

    def test_not_running_propagates(self):  # parity: P-08
        src = RealSource(run=lambda s, **k: '__NOT_RUNNING__',
                         api=FakeApi(texts={}))
        from everwatch.engine.iterm import ItermNotRunning
        with self.assertRaises(ItermNotRunning):
            src.fetch_snapshot()

    def test_paths_via_api_and_fallback(self):  # parity: P-04
        api = FakeApi(texts=[('U1', '/w')])
        src = RealSource(run=lambda s, **k: 'U9\x1f/fb', api=api)
        # no snapshot yet -> no session ids -> AppleScript
        self.assertEqual(src.fetch_paths(at=2.0).paths, (('U9', '/fb'),))
        src._uids = ['U1']
        self.assertEqual(src.fetch_paths(at=2.0).paths, (('U1', '/w'),))
        api.error = itermapi.ApiError('x')
        self.assertEqual(src.fetch_paths(at=2.0).paths, (('U9', '/fb'),))

    def test_screen_via_api_and_fallback(self):  # parity: W-10
        api = FakeApi(texts='hello')
        src = RealSource(run=lambda s, **k: 'ok\x1ffb', api=api)
        self.assertEqual(src.fetch_screen('U1', (7, 1, 1)), 'hello')
        api.error = itermapi.ApiError('x')
        self.assertEqual(src.fetch_screen('U1', (7, 1, 1)), 'fb')

    def test_colors_reraise_original_connection_error(self):  # parity: P-60
        err = itermapi.ApiError('refused')
        err.__cause__ = ConnectionRefusedError('off')
        src = RealSource(run=mock.Mock(), api=FakeApi(error=err))
        with self.assertRaises(ConnectionRefusedError):
            src.fetch_colors()


if __name__ == '__main__':
    unittest.main()
