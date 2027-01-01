import asyncio
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch
import tempfile
import unittest

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from pyserver.manager import Manager, choose_folder
from pyserver._picker import select_directory
from pyserver._config import Settings
from pyserver.server import _AppServer, TOPIC_PROTOCOL


class FolderPickerTests(unittest.TestCase):
    def test_windows_dialog_has_mapped_topmost_owner(self):
        tk = Mock()
        root = tk.Tk.return_value
        picker = tk.filedialog.askdirectory
        picker.return_value = "C:/项目/My App"
        with patch.dict(sys.modules, tkinter=tk), patch("sys.platform", "win32"):
            self.assertEqual(select_directory("Pick"), picker.return_value)
            root.withdraw.assert_not_called()
            root.attributes.assert_any_call("-topmost", True)
            root.update.assert_called_once()
            picker.assert_called_once_with(parent=root, title="Pick", mustexist=True)
            root.destroy.assert_called_once()
            picker.side_effect = RuntimeError("Cannot show picker")
            with self.assertRaises(RuntimeError):
                select_directory("Pick")
            self.assertEqual(root.destroy.call_count, 2)

    @patch("sys.platform", "win32")
    @patch("subprocess.run")
    def test_windows_selection_cancel_and_timeout(self, launch):
        launch.return_value.stdout = "C:/项目/My App\r\n"
        self.assertEqual(choose_folder(), "C:/项目/My App")
        self.assertEqual(launch.call_args.kwargs["encoding"], "utf-8")
        self.assertGreater(launch.call_args.kwargs["timeout"], 0)
        self.assertIn("app folder", launch.call_args.args[0][-1])
        launch.return_value.stdout = "\n"
        self.assertIsNone(choose_folder(venv=True))
        self.assertIn("virtual environment", launch.call_args.args[0][-1])
        launch.side_effect = subprocess.TimeoutExpired("picker", 180)
        with self.assertRaisesRegex(ValueError, "timed out"):
            choose_folder()

    @patch("sys.stderr")
    @patch("subprocess.run")
    def test_picker_launch_error(self, launch, stderr):
        launch.side_effect = subprocess.CalledProcessError(1, "picker", stderr="No module named '_tkinter'")
        with self.assertRaisesRegex(ValueError, "Tkinter"):
            choose_folder()
        stderr.write.assert_any_call("Folder picker failed: No module named '_tkinter'")
        launch.side_effect = OSError("Cannot launch")
        with self.assertRaisesRegex(ValueError, "paste the full path"):
            choose_folder()


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = self.root / "apps.ini"
        self.config.write_text("[app:one]\npath=one\n[app:two]\npath=two\n", encoding="utf-8")
        self.manager = Manager(Settings(self.config))
        self.apps = self.manager.apps
        self.addAsyncCleanup(self.manager.close, None)
        self.source = """from pyserver import App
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
                child = self.apps["two" if url == other else "one"]
                headers = {"X-Pyserver-Child": child.gateway_token}
                async with session.post(url + "/api/version", json={}, headers=headers) as response:
                    return await response.json()
            self.assertEqual(await version(url), "first")
            self.apps["one"].script.write_text(self.source.replace("first", "newer"))
            new = await control("one", "restart")
            self.assertNotEqual(new["pid"], starts[0]["pid"])
            restarted = await self.ready("one")
            self.assertEqual(await version(restarted), "newer")
            self.assertEqual(await version(other), "first")
            self.assertEqual(self.apps["two"].process.pid, second["pid"])
            await control("one", "stop")
            self.assertIsNone(self.apps["one"].process)
            self.assertEqual(await version(other), "first")

    async def test_gateway_capture_and_subscriptions(self):
        app = self.apps["one"]
        app.script.write_text('''from pyserver import App
app = App(".")
app.publish("ignore", "private preview")
app.publish("camera", b"snapshot")
app.publish("sync", True)
@app.api
def capture():
    return bytes(range(256)) * 5000
@app.api
def interested():
    app.emit("ignore", 1)
    app.emit("camera", 2)
    return app.has_subscribers("camera")
app.run()
''')
        site = web.Application()
        self.manager._configure(site)
        async with TestClient(TestServer(site)) as client:
            await app.start()
            await self.ready("one")
            response = await client.post("/one/api/capture", json={})
            self.assertEqual(response.content_type, "application/octet-stream")
            self.assertEqual(await response.read(), bytes(range(256)) * 5000)
            self.assertEqual(app.clients, 0)
            async with client.ws_connect("/one/ws", protocols=[TOPIC_PROTOCOL]) as ws:
                self.assertEqual(ws.protocol, TOPIC_PROTOCOL)
                await ws.send_json({"subscribe": "camera"})
                self.assertTrue((await ws.receive_bytes(timeout=3)).endswith(b"snapshot"))
                self.assertTrue(await (await client.post("/one/api/interested", json={})).json())
                self.assertEqual((await ws.receive_json(timeout=3))["value"], 2)
                await ws.send_json({"unsubscribe": "camera"})
                await ws.send_json({"subscribe": "sync"})
                self.assertEqual((await ws.receive_json(timeout=3))["topic"], "sync")
                self.assertFalse(await (await client.post("/one/api/interested", json={})).json())
                await ws.send_json({"command": "capture"})
                self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)

    async def test_background_failure_visible_before_cleanup(self):
        app = self.apps["one"]
        app.script.write_text('''import asyncio, logging
from pyserver import App
logging.basicConfig(filename="monitor.log")
app = App(".")
@app.lifecycle
async def connect():
    yield
    await asyncio.Event().wait()
@app.background
async def monitor():
    raise RuntimeError("monitor stopped")
app.run()
''')
        with patch("pyserver.manager.STOP_TIMEOUT", .3):
            await app.start()
            await asyncio.wait_for(app.ready.wait(), 5)
            await asyncio.wait_for(asyncio.shield(app.monitor), 5)
        self.assertEqual(app.state, "failed")
        self.assertIn("Managed task failed", app.error)
        self.assertIn("monitor stopped", app.script.with_name("monitor.log").read_text())
        self.assertIsNone(app.process)
        self.assertEqual(app.port, 0)

    async def test_stop_deadline_and_restart(self):
        app = self.apps["one"]
        app.script.write_text('''import asyncio
from pyserver import App
app = App(".")
@app.lifecycle
async def connect():
    yield
    await asyncio.Event().wait()
app.run()
''')
        await app.start()
        await self.ready("one")
        with patch("pyserver.manager.STOP_TIMEOUT", .2):
            await asyncio.wait_for(app.stop(), 3)
        self.assertIsNone(app.process)
        app.script.write_text(self.source)
        await app.start()
        await self.ready("one")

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
        async with ClientSession(headers={"X-Pyserver-Child": self.apps["one"].gateway_token}) as session:
            async with ClientSession() as untrusted:
                async with untrusted.get(url) as response:
                    self.assertEqual(response.status, 403)
            headers = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document",
                       "Sec-Fetch-Site": "same-site", "Referer": "http://localhost:8000/"}
            async with session.get(url, headers=headers) as response:
                self.assertEqual(response.status, 403)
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
        self.config.write_text("[app:app]\npath=code folder\nvenv=.venv\n")
        apps = Settings(self.config).apps
        self.assertEqual(apps["app"].venv, self.root / ".venv")
        self.assertEqual(apps["app"].python.name, "python.exe" if os.name == "nt" else "python")
        self.config.write_text("[app:custom]\npath=custom\npython=tools/python\n")
        custom = Settings(self.config).apps["custom"]
        self.assertEqual(custom.python, self.root / "tools/python")
        self.assertIsNone(custom.venv)
        self.config.write_text("[app:a]\npath=app\n[app:b]\npath=./app\n")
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
        self.assertEqual(path.read_text().split("\n\n")[0], "[server]\nport = 8000")
        self.assertIn("origin =\nhttps_cert =\nhttps_key =\n", path.read_text())
        self.assertIn("[proxy]\nenabled = false\nport = 9000\norigin =\n", path.read_text())
        self.assertNotIn("Remote access requires", path.read_text())
        path.write_text("[server]\nport = 9001\n")
        self.assertEqual(Settings(path).port, 9001)

    async def test_network_snapshot(self):
        self.config.write_text("[server]\nport = 8100\n[remote]\nport = 1111\n"
                               "origin = https://localhost:1111\n[proxy]\nenabled = true\n"
                               "port = 9123\norigin = https://apps.example.org\n")
        manager = Manager(Settings(self.config))
        sub = manager._messages.subscribe()
        self.addCleanup(sub.close)
        state = next(json.loads(data)["value"] for _, data in sub.initial
                     if json.loads(data)["topic"] == "network")
        self.assertEqual(state["admin"], dict(enabled=True, host="127.0.0.1", port=8100))
        self.assertEqual(state["remote"], dict(enabled=False, host="127.0.0.1", port=1111,
                                                origin="https://localhost:1111"))
        self.assertEqual(state["proxy"], dict(enabled=True, host="127.0.0.1", port=9123,
                                               origin="https://apps.example.org"))
        self.assertEqual(self.manager.gateway.network_info()["remote"]["host"], "0.0.0.0")
        self.assertEqual(manager.users(), {"users": {}})

    def test_admin_address_is_fixed(self):
        self.config.write_text("[server]\nhost = 0.0.0.0\nport = 9001\n")
        with self.assertRaisesRegex(ValueError, "host"):
            Settings(self.config)
        with _AppServer(self.manager, admin_port=0) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")

    def test_add_missing_listener_settings_once(self):
        apps = b"[app:one]\r\npath = one\r\n; keep this comment\r\n"
        self.config.write_bytes(b"[server]\r\nport = 9001\r\n\r\n" + apps)
        settings = Settings(self.config)
        self.assertFalse(settings.remote)
        self.assertEqual((settings.port, settings.remote_port), (9001, 8443))
        expected = (b"[server]\r\nport = 9001\r\n\r\n[remote]\r\nenabled = false\r\n"
                    b"port = 8443\r\n"
                    b"origin =\r\nhttps_cert =\r\nhttps_key =\r\n\r\n"
                    b"[proxy]\r\nenabled = false\r\nport = 9000\r\norigin =\r\n\r\n" + apps)
        self.assertEqual(settings.data, expected)
        self.assertEqual(Settings(self.config).data, expected)
        self.config.write_text("[remote]\nport = 9443")
        settings = Settings(self.config)
        self.assertEqual((settings.port, settings.remote_port), (8000, 9443))
        self.assertIn("[remote]\nenabled = false\nport = 9443", self.config.read_text())
        self.assertEqual(Settings(self.config).data, settings.data)

    def test_proxy_independent_of_remote(self):
        for origin in ("https://apps.example.org", "https://apps.example.org:7443"):
            self.config.write_text(f"[proxy]\nenabled = true\norigin = {origin}\n")
            settings = Settings(self.config)
            self.assertTrue(settings.proxy)
            self.assertFalse(settings.remote)
            self.assertEqual(settings.proxy_port, 9000)
            self.assertEqual(settings.proxy_origin, origin)
            self.assertEqual(Settings(self.config).data, settings.data)

    def test_edit_ini_uses_active_path_only(self):
        path = str(self.manager.settings.path)
        self.assertIn("edit_ini", self.manager.actions)
        for platform, command in (("darwin", ["/usr/bin/open", "-t"]), ("linux", ["xdg-open"])):
            with patch("sys.platform", platform), patch("subprocess.run") as launch:
                self.manager.edit_ini()
                launch.assert_called_once_with([*command, path], check=True, capture_output=True)
        with patch("sys.platform", "win32"), patch("os.startfile", create=True) as launch:
            self.manager.edit_ini()
            launch.assert_called_once_with(path)
        with patch("sys.platform", "linux"), patch("subprocess.run", side_effect=OSError):
            with self.assertRaisesRegex(ValueError, "manually"):
                self.manager.edit_ini()

    def test_reject_invalid_settings_before_writing(self):
        for text, error in (
            ("[server\nport = 9001", "section"),
            ("[server]\nport = 1111\nport = 2222", "port"),
            ("[server]\nprot = 8001", "prot"),
            ("[server]\nport = abc", "port"),
            ("[proxy]\nenabled = true", "origin"),
            ("[proxy]\nenabled = yes\nport = 8000\norigin = https://apps.example", "port"),
            ("[proxy]\nenabled = yes\nport = 8443\norigin = https://apps.example\n"
             "[remote]\nenabled = yes", "port"),
            ("[proxy]\nport = 0", "port"),
            ("[proxy]\nenabled = sometimes", "enabled"),
            ("[proxy]\nhost = 0.0.0.0", "host"),
            ("[proxy]\norigin = http://apps.example", "origin"),
            ("[proxy]\norigin = https://apps.example:65536", "origin"),
            ("[proxy]\norigin = https://apps.example:443", "origin"),
            ("[proxy]\norigin = https://apps.example/path", "origin"),
            ("[remote]\nport = 65536", "port"),
            ("[remote]\nenabled = maybe", "enabled"),
            ("[remote]\nsession_minutes = 0", "session_minutes"),
            ("[remote]\nenabled = yes\nport = 8000", "port"),
            ("[remote]\nenabled = yes\nport = 1111", "origin, https_cert, https_key"),
            ("[remote]\nenabled = yes\norigin = https://localhost:8444\nhttps_cert=x\nhttps_key=y", "origin"),
            ("[remote]\nenabled = yes\norigin = https://localhost:8443", "https_cert, https_key"),
            ("[remote]\nenabled = yes\norigin = https://localhost:8443\nhttps_cert = x", "https_key"),
            ("[remote]\nenabled = yes\norigin = https://localhost:8443\nhttps_cert=no\nhttps_key=no", "https_cert"),
            ("[remote]\ncert = old", "Unknown setting 'cert'"),
            ("[remote]\nkey = old", "Unknown setting 'key'"),
            ("[proxy]\npath = old-app", "Unknown setting 'path'"),
            ("[one]\npath = one", "Unknown section"),
            ("[app:one]\npath = one\n[app:one]\npath = two", "app:one"),
            ("[app:one]\npath = one\nvnev = env", "vnev"),
            ("[user:alice]\napps = missing", "alice"),
        ):
            with self.subTest(text=text):
                self.config.write_bytes(text.encode())
                with self.assertRaisesRegex((ValueError, configparser.Error), error):
                    Settings(self.config)
                self.assertEqual(self.config.read_bytes(), text.encode())

    def test_unavailable_apps_report_startup_warnings(self):
        self.config.write_text("[app:absent]\npath = missing\n[app:one]\npath = one\nvenv = missing\n")
        apps = Manager(Settings(self.config)).apps
        self.assertIn("main.py", apps["absent"].notice)
        self.assertIn("interpreter", apps["one"].notice)
        self.assertEqual(apps["one"].state, "stopped")

    def test_ini_view_uses_active_path(self):
        ini = self.manager.view_ini()
        self.assertEqual(ini["path"], str(self.config))
        self.assertEqual(ini["text"].encode("utf-8"), self.config.read_bytes())
        self.assertFalse(ini["changed"])
        edit = b"# manual edit\r\n"
        self.config.write_bytes(edit)
        ini = self.manager.view_ini()
        self.assertTrue(ini["changed"])
        self.assertEqual(ini["text"].encode("utf-8"), edit)
        self.assertEqual(self.config.read_bytes(), edit)
        self.config.unlink()
        with self.assertRaisesRegex(ValueError, "Cannot read"):
            self.manager.view_ini()
        self.assertFalse(self.config.exists())

    async def test_partial_log_and_inherited_stdout(self):
        app = self.apps["one"]
        app.script.write_text('''import sys, subprocess
from pyserver import App
# Inherit stdout without keeping the temporary app directory locked on Windows.
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4.5)"], cwd=sys.base_prefix)
print("Initializing...", end="", flush=True)
App(".").run()
''')
        await app.start()
        await self.ready("one")
        await asyncio.wait_for(app.stop(), 2)
        self.assertIsNone(app.process)

    async def test_slow_start_notice(self):
        app = self.apps["one"]
        app.script.write_text("import time; time.sleep(.2)\n" + self.source)
        with patch("pyserver.manager.START_NOTICE", .01):
            await app.start()
            await asyncio.sleep(.06)
            self.assertIn("waiting", app.notice)
            await self.ready("one")
        self.assertEqual(app.notice, "")

    async def test_direct_launch_explains_how_to_open_app(self):
        script = self.apps["one"].script
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", script.name, cwd=script.parent,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 5)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(out, b"")
        self.assertIn(b"python -m pyserver", err)
        self.assertNotIn(b"Traceback", err)

    def test_directory_only(self):
        self.config.write_text("[app:one]\npath=one/main.py\n")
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
