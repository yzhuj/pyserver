import asyncio
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch
import tempfile
import unittest

from aiohttp import ClientSession

from PyServer.manager import Manager
from PyServer._config import Settings


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = self.root / "apps.ini"
        self.config.write_text("[one]\npath=one\n[two]\npath=two\n", encoding="utf-8")
        self.manager = Manager(Settings(self.config))
        self.apps = self.manager.apps
        self.addAsyncCleanup(self.manager.close, None)
        self.source = """from PyServer import App
app = App('.')
@app.api
def version():
    return 'first'
app.run()
"""
        for app in self.apps.values():
            app.script.parent.mkdir()
            app.script.write_text(self.source)
            (app.script.parent / "index.html").write_text("ok")
        # Include a source checkout in the child path when running without installation.
        prior = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
        if prior is None:
            self.addCleanup(os.environ.pop, "PYTHONPATH")
        else:
            self.addCleanup(os.environ.__setitem__, "PYTHONPATH", prior)

    async def ready(self, name):
        async def wait():
            app = self.apps[name]
            while app.state == "starting":
                await asyncio.sleep(.01)
            self.assertEqual(app.state, "running", app.error)
            return f"http://127.0.0.1:{app.port}"
        return await asyncio.wait_for(wait(), 10)

    async def test_concurrent_start_restart_and_stop(self):
        control = self.manager.control
        starts = await asyncio.gather(*(control("one", "start") for _ in range(8)))
        self.assertEqual(len({s["pid"] for s in starts}), 1)
        second = await control("two", "start")
        url, other = await asyncio.gather(self.ready("one"), self.ready("two"))
        self.assertNotEqual(url, other)
        self.assertNotEqual(second["pid"], starts[0]["pid"])
        async with ClientSession() as session:
            async def version(url):
                async with session.post(url + "/api/version", json={}) as response:
                    return await response.json()
            self.assertEqual(await version(url), "first")
            self.apps["one"].script.write_text(self.source.replace("first", "newer"))
            new = await control("one", "restart")
            self.assertNotEqual(new["pid"], starts[0]["pid"])
            self.assertEqual(await self.ready("one"), url)
            self.assertEqual(await version(url), "newer")
            self.assertEqual(await version(other), "first")
            self.assertEqual(self.apps["two"].process.pid, second["pid"])
            await control("one", "stop")
            self.assertIsNone(self.apps["one"].process)
            self.assertEqual(await version(other), "first")

    async def test_stop_all_keeps_manager_available(self):
        await self.manager.control("one", "start")
        await self.ready("one")
        self.apps["two"].script.write_text("import time; time.sleep(30)")
        await self.manager.control("two", "start")
        self.assertEqual(self.apps["two"].state, "starting")
        await self.manager.stop_all()
        for app in self.apps.values():
            self.assertIsNone(app.process)
            self.assertEqual(app.state, "stopped")
        await self.manager.control("one", "start")
        await self.ready("one")

    async def test_origin_and_reporting(self):
        await self.manager.control("one", "start")
        url = await self.ready("one")
        async with ClientSession() as session:
            headers = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
                       "Sec-Fetch-Site": "same-site", "Referer": "http://localhost:8000/"}
            async with session.get(url, headers=headers) as response:
                self.assertEqual(response.status, 200)
            async with session.post(url + "/api/version", headers=headers, json={}) as response:
                self.assertEqual(response.status, 403)
            headers["Referer"] = "http://localhost:9000/"
            async with session.get(url, headers=headers) as response:
                self.assertEqual(response.status, 403)
            async with session.ws_connect(url + "/ws"):
                for _ in range(100):
                    if self.apps["one"].clients:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(self.apps["one"].clients, 1)

    async def test_exit_and_invalid_paths(self):
        with self.assertRaises(ValueError):
            await self.manager.control("missing", "start")
        self.apps["one"].script.write_text("raise SystemExit(17)")
        await self.manager.control("one", "start")
        await asyncio.wait_for(self.apps["one"].monitor, 5)
        self.assertIn("17", self.apps["one"].error)
        self.assertEqual(self.apps["one"].state, "failed")
        self.apps["one"].python = self.root / "nonexistent"
        with self.assertRaisesRegex(ValueError, "interpreter"):
            await self.manager.control("one", "start")

    def test_environment(self):
        self.assertEqual(self.apps["one"].python, Path(sys.executable))
        self.config.write_text("[app]\npath=code folder\nvenv=.venv\n")
        apps = Settings(self.config).apps
        self.assertEqual(apps["app"].venv, self.root / ".venv")
        self.assertEqual(apps["app"].python.name, "python.exe" if os.name == "nt" else "python")
        self.config.write_text("[a]\npath=app\n[b]\npath=./app\n")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            Settings(self.config)

    async def test_register_and_remove(self):
        folder = self.root / "A 100% app"
        folder.mkdir()
        script = folder / "main.py"
        script.write_text(self.source)
        original = self.apps["one"]
        await self.manager.register("paper", str(folder))
        self.assertIs(self.apps["one"], original)
        self.assertIsNone(self.apps["paper"].venv)
        self.assertEqual(self.apps["paper"].python, Path(sys.executable))
        self.assertEqual(Settings(self.config).apps["paper"].directory / "main.py", script.resolve())
        for name, path in (("paper", folder), ("dup", folder), ("new", script),
                           ("server", folder), ("bad\n[section]", folder), ("new", self.root)):
            with self.assertRaises(ValueError):
                await self.manager.register(name, str(path))
        async with self.apps["paper"].lock:
            with self.assertRaisesRegex(ValueError, "Stop"):
                await self.manager.unregister("paper")
        await self.manager.unregister("paper")
        self.assertTrue(script.is_file())
        self.assertNotIn("paper", self.apps)
        self.assertNotIn("paper", Settings(self.config).apps)
        with self.assertRaises(ValueError):
            await self.manager.unregister("paper")

    async def test_register_with_venv(self):
        folder = self.root / "paper"
        folder.mkdir()
        (folder / "main.py").write_text(self.source)
        venv = self.root / "my env"
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        original = self.config.read_bytes()
        for invalid in (str(venv), "relative", str(venv) + "\n[other]", 42):
            with self.assertRaisesRegex(ValueError, "virtual environment"):
                await self.manager.register("paper", str(folder), invalid)
            self.assertEqual(self.config.read_bytes(), original)
            self.assertNotIn("paper", self.apps)
        python.touch(mode=0o755)
        await self.manager.register("paper", str(folder), str(venv))
        for app in (self.apps["paper"], Settings(self.config).apps["paper"]):
            self.assertEqual(app.venv, venv)
            self.assertEqual(app.python, python)

    async def test_external_edit_is_preserved(self):
        self.config.write_text("# edited externally\n[server]\nport = 9000\n")
        with self.assertRaisesRegex(ValueError, "changed on disk"):
            await self.manager.unregister("one")
        self.assertIn("one", self.apps)
        self.assertIn("edited externally", self.config.read_text())

    def test_first_run(self):
        path = self.root / ".pyserver.ini"
        self.assertEqual(Settings(path).port, 8000)
        self.assertTrue(path.is_file())
        path.write_text("[server]\nport = 9001\n")
        self.assertEqual(Settings(path).port, 9001)

    def test_ini_view_uses_active_path(self):
        ini = self.manager.view_ini()
        self.assertEqual(ini["path"], str(self.config))
        self.assertEqual(ini["text"], self.config.read_text())
        self.assertFalse(ini["changed"])
        self.config.unlink()
        restored = self.manager.view_ini()
        self.assertTrue(restored["changed"])
        self.assertEqual(restored["text"], self.config.read_text())
        self.assertEqual(Settings(self.config).apps, {})

    async def test_partial_log_and_inherited_stdout(self):
        app = self.apps["one"]
        app.script.write_text('''import sys, subprocess
from PyServer import App
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4.5)"])
print("Initializing...", end="", flush=True)
with App(".").server() as server:
    server.serve_forever()
''')
        await app.start()
        await self.ready("one")
        await asyncio.wait_for(app.stop(), 2)
        self.assertIsNone(app.process)

    async def test_slow_start_and_busy_port(self):
        app = self.apps["one"]
        app.script.write_text("import time; time.sleep(.2)\n" + self.source)
        with socket.create_server(("127.0.0.1", 0)) as occupied:
            port = occupied.getsockname()[1]
            with patch("PyServer._process.START_NOTICE", .01):
                await app.start(port)
                await asyncio.sleep(.06)
                self.assertIn("waiting", app.notice)
                await self.ready("one")
            self.assertNotEqual(app.port, port)
            self.assertIn("busy", app.notice)

    def test_directory_only(self):
        self.config.write_text("[one]\npath=one/main.py\n")
        with self.assertRaisesRegex(ValueError, "folder"):
            Settings(self.config)

    async def test_independent_updates(self):
        sub = self.manager._messages.subscribe()
        self.addCleanup(sub.close)
        self.manager.notify(self.apps["two"])
        _, items = await sub.read()
        self.assertEqual(len(items), 1)
        self.assertIn('"topic":"app/two"', items[0][1])
        await self.manager.unregister("two")
        self.assertNotIn("app/two", self.manager._messages.latest)
