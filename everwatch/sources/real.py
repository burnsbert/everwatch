"""RealSource: the ported ultrawatch I/O functions behind the DataSource
interface (docs/DESIGN.md §3.4). No logic of its own beyond delegation,
so every behavior here is the ported engine's (P-01..P-07, P-51, P-52,
P-60)."""
import subprocess

from everwatch import terminput
from everwatch.engine import agents, iterm, itermapi, itermcolor, \
    usage_claude, usage_codex
from everwatch.sources.base import ColorApiUnavailable, DataSource

ITERM_BUNDLE_ID = 'com.googlecode.iterm2'


class RealSource(DataSource):
    mode = 'real'

    def __init__(self, run=None, popen=None, api=None):
        # `run` is the osascript runner (iterm.run_osascript by default);
        # `popen` launches fire-and-forget helpers (`open`); `api` is the
        # shared iTerm2 Python API client. All injectable so tests never
        # spawn real processes or open sockets.
        self._run = run or iterm.run_osascript
        self._popen = popen
        self._api = api if api is not None else itermapi.ApiClient()
        # 'api' once a screen read went through the Python API,
        # 'applescript' when it fell back (reason in screen_source_detail).
        self._uids = []   # session GUIDs from the last snapshot
        self.screen_source = 'unknown'
        self.screen_source_detail = ''

    def close(self):
        self._api.close()

    def _via_api(self, fn, fallback):
        """Run `fn` over the API; on any API trouble run `fallback` (the
        AppleScript path) instead and record why."""
        if not self._api.usable():
            return self._fall_back(
                self._api.last_error or 'iterm2 package not available',
                fallback)
        try:
            result = fn()
        except (ColorApiUnavailable, itermapi.ApiError) as e:
            return self._fall_back(str(e), fallback)
        self.screen_source, self.screen_source_detail = 'api', ''
        return result

    def _fall_back(self, why, fallback):
        self.screen_source = 'applescript'
        self.screen_source_detail = why
        return fallback()

    def fetch_snapshot(self, at=0.0):
        def via_api():
            layout = iterm.fetch_layout(at=at, run=self._run)
            uids = [s.uid for s in layout.sessions]
            self._uids = uids
            texts = self._api.run(lambda c: itermapi.fetch_texts(c, uids))
            return itermapi.merge(layout, texts, at=at)
        return self._via_api(
            via_api, lambda: iterm.fetch_snapshot(at=at, run=self._run))

    def fetch_paths(self, at=0.0):
        # Session ids come from the last snapshot; before the first one
        # (or with no sessions) use AppleScript.
        uids = list(self._uids)
        if not uids:
            return iterm.fetch_paths(at=at, run=self._run)
        return self._via_api(
            lambda: itermapi.paths_snapshot(
                self._api.run(lambda c: itermapi.fetch_path_pairs(c, uids)),
                at=at),
            lambda: iterm.fetch_paths(at=at, run=self._run))

    def goto(self, uid):
        return iterm.goto_session(uid, run=self._run)

    def close_tab(self, window_id, tab_index):
        iterm.close_tab(window_id, tab_index, run=self._run)

    def new_tab(self):
        iterm.new_tab(run=self._run)

    def agent_ttys(self):
        return agents.get_agent_ttys()

    def tty_cwds(self, ttys):
        return agents.fill_missing_tty_cwds(ttys)

    def _colors_api(self, fn):
        try:
            return self._api.run(fn)
        except itermapi.ApiError as e:
            # keep the original error (ConnectionRefusedError means the
            # API is switched off; the engine maps that to a status)
            raise (e.__cause__ or e)

    def fetch_colors(self):
        return self._colors_api(itermcolor.async_fetch_colors)

    def set_color(self, uid, name):
        return self._colors_api(
            lambda c: itermcolor.async_set_color(c, uid, name))

    def usage_claude(self):
        return usage_claude.fetch_usage()

    def usage_codex(self):
        return usage_codex.fetch_codex_usage()

    def _spawn(self, argv):
        popen = self._popen or subprocess.Popen
        popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL)

    def open_url(self, url):
        # Only https URLs we built ourselves (the quota Gmail draft) reach
        # here; refuse anything else rather than hand it to `open`.
        if not url.startswith('https://'):
            raise ValueError('refusing to open a non-https URL')
        self._spawn(['open', url])

    def launch_iterm(self):
        self._spawn(['open', '-b', ITERM_BUNDLE_ID])

    def fetch_screen(self, uid, hint=None):
        return self._via_api(
            lambda: self._api.run(lambda c: itermapi.fetch_text(c, uid)),
            lambda: iterm.fetch_screen(uid, hint, run=self._run))

    def send_input(self, uid, items, hint=None):
        return iterm.send_input(uid, terminput.items_to_writes(items), hint,
                                run=self._run)
