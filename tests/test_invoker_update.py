"""Kodi keeps the plugin interpreter across an add-on update (reuselanguageinvoker).

Failure mode: the entry script runs again, but Python serves the modules of the previous version from sys.modules.

A click on a video must also start without the imports of plugin.py: the entry script asks the service for the stream.
"""
import ast
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'resources/lib'))
import dash  # noqa: E402

# invoker.py of version 0.5.8: this module stays loaded across the update that adds fast_play().
OLD_INVOKER = '''
import os
import sys

import xbmcaddon

_LIB_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_version = None


def drop_old_modules():
    global _version
    version = xbmcaddon.Addon().getAddonInfo('version')
    if version != _version and 'plugin' in sys.modules:
        for name, module in list(sys.modules.items()):
            path = getattr(module, '__file__', None) or ''
            if name not in ('__main__', __name__) and path.startswith(_LIB_DIR):
                del sys.modules[name]
    _version = version
'''

SCRIPT = '''
import runpy, sys, types
sys.dont_write_bytecode = True
root, entry, module = sys.argv[1:4]
updated_invoker, _, updated_entry = sys.stdin.read().partition("# ENTRY\\n")
version = {"now": "1.0.0"}
xbmcaddon = types.ModuleType("xbmcaddon")
xbmcaddon.Addon = lambda *_a: types.SimpleNamespace(getAddonInfo=lambda key: version["now"])
sys.modules["xbmcaddon"] = xbmcaddon
sys.path.insert(0, root + "/resources/lib")
sys.argv = ["plugin://plugin.video.smarttube/", "7", ""]
out = []
sys.modules["probe"] = types.SimpleNamespace(out=out)
def invoke(text=None):
    if text:
        open(module, "w").write("import probe\\nLOADED = object()\\ndef main():\\n    probe.out.append((%r, LOADED))\\n" % text)
    runpy.run_path(entry, run_name="__main__")
    return out[-1]
first = invoke("old")
assert invoke() == first, "the same version must reuse the loaded modules"
version["now"] = "1.0.1"
if updated_invoker:
    open(root + "/resources/lib/invoker.py", "w").write(updated_invoker)
    open(entry, "w").write(updated_entry)
assert invoke("new version")[0] == "new version", "an update must load the new modules"
assert hasattr(sys.modules["invoker"], "fast_play"), "an update must load the new invoker"
assert invoke() == out[-2], "the updated modules must stay loaded"
'''


class InvokerUpdateTests(unittest.TestCase):
    INVOKER = (ROOT / "resources/lib/invoker.py").read_text()
    ENTRY = (ROOT / "resources/lib/default.py").read_text()

    def test_update_loads_the_new_modules_without_a_kodi_restart(self):
        self.update(self.INVOKER, self.ENTRY)

    def test_update_from_the_version_without_fast_play(self):
        self.update(OLD_INVOKER, "import invoker\ninvoker.drop_old_modules()\nimport plugin\nplugin.main()\n",
                    self.INVOKER + "# ENTRY\n" + self.ENTRY)

    def update(self, invoker, entry_text, updated=""):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "resources/lib").mkdir(parents=True)
            entry = root / "resources/lib/default.py"
            entry.write_text(entry_text)
            (root / "resources/lib/invoker.py").write_text(invoker)
            result = subprocess.run([sys.executable, "-c", SCRIPT, tmp, str(entry), str(root / "resources/lib/plugin.py")],
                                    input=updated, capture_output=True, text=True, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr[-800:])


# A cold interpreter with recording Kodi modules. plugin is a stub that records the fallback.
PLAY_SCRIPT = '''
import sys, runpy
sys.dont_write_bytecode = True
lib, port, token, base, query = sys.argv[1:6]
calls = []
kind = type(sys)
class Recorder(object):
    def __init__(self, name):
        self._name = name
    def __getattr__(self, name):
        def call(*args, **kwargs):
            calls.append((self._name + "." + name, args, kwargs))
            return Recorder(name)
        return call
    def __repr__(self):
        return repr(self._name)
def module(name, **attributes):
    sys.modules[name] = kind(name)
    sys.modules[name].__dict__.update(attributes)
class Window(object):
    def __init__(self, number):
        assert number == 10000
    def getProperty(self, key):
        return {"SmartTube.ManifestPort": port, "SmartTube.ServerToken": token}.get(key, "")
def list_item(path="", offscreen=False):
    calls.append(("ListItem", path))
    return Recorder("item")
module("xbmcaddon", Addon=lambda *_: kind("addon"))
sys.modules["xbmcaddon"].Addon = lambda *_: type("Addon", (), {"getAddonInfo": lambda self, key: key})()
module("xbmcgui", Window=Window, ListItem=list_item, Dialog=lambda: Recorder("dialog"))
module("xbmcplugin", setResolvedUrl=lambda handle, ok, item: calls.append(("resolved", handle, ok)))
class Fallback(object):
    def find_spec(self, name, path=None, target=None):
        if name == "plugin":
            calls.append(("plugin",))
            module("plugin", main=lambda: None)
            from importlib.machinery import ModuleSpec
            class Loader(object):
                def create_module(self, spec):
                    return sys.modules["plugin"]
                def exec_module(self, module):
                    pass
            return ModuleSpec(name, Loader())
sys.meta_path.insert(0, Fallback())
before = set(sys.modules)
sys.path.insert(0, lib)
sys.argv = [base, "7", query, "resume:false"]
source = open(lib + "/default.py").read()
exec(compile(source, "default.py", "exec"), {"__name__": "__main__"})
print(repr((calls, sorted(set(sys.modules) - before))))
'''


class FastPlayTests(unittest.TestCase):
    ANSWER = {'ok': True, 'url': 'http://127.0.0.1:1/dash-abc.mpd', 'kind': 'dash', 'title': 'Caf\u00e9 \U0001F600 "x"',
              'author': 'One', 'duration': 754, 'is_live': False, 'plot': 'Likes 1 \u00b7 Dislikes 2',
              'subtitles': ['http://127.0.0.1:1/s/t/0/captions.en.vtt'], 'reason': ''}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.asked = []
        self.answer = dict(self.ANSWER)
        self.server = dash.ManifestServer(
            tmp.name, server_token='secret',
            on_resolve=lambda path, query, gone: self.asked.append((path, query)) or self.answer)
        self.addCleanup(self.server.close)

    def play(self, path, query, port=None, token='secret'):
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-c', PLAY_SCRIPT, str(ROOT / 'resources/lib'),
             str(self.server.port) if port is None else port, token,
             'plugin://plugin.video.smarttube/' + path, query],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr[-800:])
        calls, modules = ast.literal_eval(result.stdout)
        return calls, modules

    def test_a_click_resolves_without_the_slow_imports(self):
        calls, modules = self.play('play/', '?video_id=abc&history=1')
        self.assertEqual([('/play/', 'video_id=abc&history=1')], self.asked)
        for name in ('plugin', 'innertube', 'dash', 'net', 'ssl', 'sqlite3', 'urllib.request', 'urllib',
                     'urllib.parse', 'socket', 'json', 'http.client', 'threading', 're', 'os'):
            self.assertNotIn(name, modules)
        self.assertIn(('ListItem', self.ANSWER['url']), calls)
        for call in (('setTitle', self.ANSWER['title']), ('setWriters', ['One']), ('setDuration', 754),
                     ('setPlot', self.ANSWER['plot'])):
            self.assertIn(('getVideoInfoTag.' + call[0], call[1:], {}), calls)
        for call in (('setProperty', 'Starlight.Source', 'YouTube'), ('setProperty', 'IsLive', 'false'),
                     ('setProperty', 'inputstream', 'inputstream.adaptive'),
                     ('setProperty', 'inputstream.adaptive.manifest_type', 'mpd'),
                     ('setMimeType', 'application/dash+xml'), ('setSubtitles', self.ANSWER['subtitles'])):
            self.assertIn(('item.' + call[0], call[1:], {}), calls)
        self.assertEqual(('resolved', 7, True), calls[-1])

    def test_live_channels_and_trailers_use_the_service(self):
        self.answer.update(is_live=True, kind='hls', subtitles=[], url='https://x.test/live.m3u8')
        for path, query in (('play/', '?channel_id=UCx&live=1'), ('channel/UCx/live/', ''),
                            ('trailer/', '?title=Am%C3%A9lie+2&year=2001&media_type=movie')):
            with self.subTest(path=path):
                calls, _ = self.play(path, query)
                self.assertEqual(('/' + path, query[1:]), self.asked[-1])
                self.assertIn(('item.setProperty', ('IsLive', 'true'), {}), calls)
                self.assertIn(('item.setProperty', ('inputstream.adaptive.manifest_type', 'hls'), {}), calls)
                self.assertNotIn('item.setSubtitles', [call[0] for call in calls])

    def test_a_failure_shows_the_reason(self):
        self.answer = {'ok': False, 'reason': 'Video unavailable'}
        calls, _ = self.play('play/', '?video_id=abc')
        self.assertEqual('Video unavailable', next(
            call for call in calls if call[0] == 'dialog.notification')[1][1])
        self.assertEqual(('resolved', 7, False), calls[-1])

    def test_other_routes_and_unsafe_urls_run_the_plugin(self):
        for path, query in (('', ''), ('search/', '?q=play'), ('channel/UCx/', ''), ('playlist/x/', ''),
                            ('trailer/', '?title=x&year=2001&mode=lookup'),
                            ('play/', '?video_id=a b'), ('play/', '?video_id=a\r\nX: 1'),
                            ('play/', '?video_id=caf\u00e9')):
            with self.subTest(path=path, query=query):
                self.assertEqual([('plugin',)], self.play(path, query)[0])
        self.assertEqual([], self.asked)

    def test_the_plugin_runs_when_the_service_cannot_answer(self):
        import socket
        with socket.socket() as unused:
            unused.bind(('127.0.0.1', 0))  # bound but not listening: refused
            closed_port = str(unused.getsockname()[1])
            for name, kwargs in (('no service', {'port': ''}), ('no token', {'token': ''}),
                                 ('wrong token', {'token': 'x'}), ('refused', {'port': closed_port})):
                with self.subTest(name):
                    self.assertEqual([('plugin',)], self.play('play/', '?video_id=abc', **kwargs)[0])
        self.answer = None  # The service does not play this URL.
        self.assertEqual([('plugin',)], self.play('play/', '?playlist_id=PLx')[0])


if __name__ == "__main__":
    unittest.main()
