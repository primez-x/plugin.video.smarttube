"""Kodi keeps the plugin interpreter across an add-on update (reuselanguageinvoker).

Failure mode: the entry script runs again, but Python serves the modules of the previous version from sys.modules.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = '''
import runpy, sys, types
sys.dont_write_bytecode = True
root, entry, module = sys.argv[1:4]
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
assert invoke("new version")[0] == "new version", "an update must load the new modules"
'''


class InvokerUpdateTests(unittest.TestCase):
    def test_update_loads_the_new_modules_without_a_kodi_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "resources/lib").mkdir(parents=True)
            entry = root / "resources/lib/default.py"
            entry.write_bytes((ROOT / "resources/lib/default.py").read_bytes())
            (root / "resources/lib/invoker.py").write_bytes((ROOT / "resources/lib/invoker.py").read_bytes())
            result = subprocess.run([sys.executable, "-c", SCRIPT, tmp, str(entry), str(root / "resources/lib/plugin.py")],
                                    capture_output=True, text=True, cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr[-800:])


if __name__ == "__main__":
    unittest.main()
