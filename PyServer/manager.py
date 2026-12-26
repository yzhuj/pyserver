"""One loopback dashboard. Each configured app owns its process and data sockets."""
import argparse
import asyncio
import configparser
from pathlib import Path
import signal
import subprocess
import sys

from aiohttp import web

from ._config import Settings
from ._process import Child
from .server import App, _authority


def choose_folder(venv=False):
    """Use a separate process so the native dialog owns its GUI thread."""
    title = "Choose a virtual environment folder" if venv else "Choose a PyServer app folder"
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", f"""try
            return POSIX path of (choose folder with prompt "{title}")
        on error number -128
            return ""
        end try"""]
    else:
        command = [sys.executable, "-c", """import sys
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
print(filedialog.askdirectory(title=sys.argv[1], mustexist=True) or "")
""", title]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("Folder picker unavailable. Enter the full folder path instead.") from exc
    return result.stdout.rstrip("\r\n") or None


class Manager(App):
    def __init__(self, settings):
        super().__init__(Path(__file__).with_name("dashboard"))
        self.settings = settings
        self.apps = {name: Child(entry, settings.port, self.notify)
                     for name, entry in settings.apps.items()}
        self.closing = False
        self.api(queue="picker")(choose_folder)
        self.api(self.view_ini)
        self.api(self.register)
        self.api(self.unregister)
        self.api(concurrent=True)(self.control)
        self.api(concurrent=True)(self.stop_all)
        self.publish("apps", list(self.apps))
        for app in self.apps.values():
            self.notify(app)

    def notify(self, app):
        self.publish("app/" + app.name, app.info())

    def view_ini(self):
        return self.settings.view()

    async def register(self, name, folder, venv=""):
        if self.closing:
            raise ValueError("Manager is shutting down")
        entry = await asyncio.to_thread(self.settings.add, name, folder, venv)
        app = Child(entry, self.settings.port, self.notify)
        self.apps[name] = app
        self.notify(app)
        self.publish("apps", list(self.apps))
        return name

    async def unregister(self, name):
        if not isinstance(name, str) or name not in self.apps:
            raise ValueError("Unknown application")
        app = self.apps[name]
        if self.closing or app.lock.locked() or app.process:
            raise ValueError("Stop the app before removing it.")
        async with app.lock:
            await asyncio.to_thread(self.settings.remove, name)
            del self.apps[name]
            self._messages.forget("app/" + name)
            self.publish("apps", list(self.apps))
        return name

    async def control(self, name, action):
        if not isinstance(name, str) or name not in self.apps:
            raise ValueError("Unknown application")
        if action not in ("start", "restart", "stop"):
            raise ValueError("Unknown action")
        app = self.apps[name]
        async with app.lock:
            if self.apps.get(name) is not app:
                raise ValueError("Application was removed")
            if self.closing:
                raise ValueError("Manager is shutting down")
            port = app.port
            if action != "start":
                await app.stop()
            if action != "stop":
                await app.start(port if action == "restart" else 0)
            return app.info()

    def _configure(self, site):
        async def shortcut(request):
            if request.match_info["name"] not in self.apps:
                raise web.HTTPNotFound(text="Unknown app. Return to the dashboard to add it.")
            return web.FileResponse(self.root / "open.html")
        site.router.add_get("/{name:[a-z0-9][a-z0-9_-]*}", shortcut)
        site.on_shutdown.append(self.close)

    async def close(self, site):
        self.closing = True
        await self.stop_all()

    async def stop_all(self):
        async def stop(app):
            async with app.lock:
                if app.process:
                    await app.stop()
        await asyncio.gather(*(stop(app) for app in self.apps.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path.home() / ".pyserver.ini",
                        help="Dashboard configuration (default: %(default)s)")
    args = parser.parse_args()
    try:
        settings = Settings(args.config)
        print(f"Configuration  {settings.path}", flush=True)
        manager = Manager(settings)
        with manager.server(settings.port) as server:
            def stop(*_):
                server.request_stop()
            signal.signal(signal.SIGINT, stop)
            signal.signal(signal.SIGTERM, stop)
            host = _authority("127.0.0.1", settings.port)
            print(f"PyServer dashboard  http://{host}/  (Ctrl+C to stop)", flush=True)
            for name, app in manager.apps.items():
                print(f"  /{name}  {app.script}", flush=True)
            server.serve_forever()
    except (ValueError, OSError, configparser.Error) as exc:
        parser.error(str(exc))
