"""One loopback dashboard. Each configured app owns its process and data sockets."""
import argparse
import asyncio
import configparser
from contextlib import suppress
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser

from ._config import Settings
from ._gateway import Gateway
from .server import App, _AppServer, _authority, _run_blocking

START_NOTICE = 10
# Includes aiohttp's three-second request drain, worker completion and hook cleanup.
STOP_TIMEOUT = 10


def choose_folder(venv=False):
    """Use a separate process so the native dialog owns its GUI thread."""
    title = "Choose a virtual environment folder" if venv else "Choose a pyserver app folder"
    if sys.platform == "darwin":
        command = ["/usr/bin/osascript", "-e", f"""try
            return POSIX path of (choose folder with prompt "{title}")
        on error number -128
            return ""
        end try"""]
    else:
        command = [sys.executable, "-I", "-X", "utf8", str(Path(__file__).with_name("_picker.py")), title]
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                check=True, timeout=180 if sys.platform == "win32" else None)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Folder picker timed out. Try Browse again or paste the full path.") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", None) or str(exc)).strip()
        print(f"Folder picker failed: {detail}", file=sys.stderr)
        if "No module named" in detail and "tkinter" in detail:
            raise ValueError("This Python installation needs Tkinter to browse folders. "
                             "Install Tcl/Tk or paste the full path.") from exc
        raise ValueError("Could not open the folder picker. Check the pyserver terminal "
                         "or paste the full path.") from exc
    return result.stdout.rstrip("\r\n") or None


class Child:
    """Manage one app process and its private, per-launch status connection."""
    def __init__(self, entry, notify):
        self.name = entry.name
        self.script = entry.directory / "main.py"
        self.python, self.venv = entry.python, entry.venv
        self.notify = notify
        self.lock = asyncio.Lock()
        self.ready = asyncio.Event()
        self.gateway_token = None
        self.process = self.monitor = self.writer = None
        self.state, self.error = "stopped", ""
        self.port = self.clients = 0
        self.elapsed = None
        self.notice = self._problem()

    def _problem(self):
        if self.script.is_symlink() or not self.script.is_file():
            return f"Expected a regular entry file: {self.script}"
        if not self.python.is_file() or not os.access(self.python, os.X_OK):
            return f"Missing or non-executable interpreter: {self.python}"
        return ""

    def info(self):
        return dict(name=self.name, state=self.state, error=self.error, notice=self.notice,
                    clients=self.clients, port=self.port or None,
                    pid=self.process.pid if self.process else None,
                    environment=str(self.python), path=str(self.script), ms=self.elapsed)

    def _env(self, control_port, token):
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYSERVER_GATEWAY_TOKEN=self.gateway_token,
                   PYSERVER_CONTROL_PORT=str(control_port), PYSERVER_CONTROL_TOKEN=token)
        env["PATH"] = str(self.python.parent) + os.pathsep + env.get("PATH", "")
        if self.venv or self.python != Path(sys.executable):
            for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
                env.pop(key, None)
            if self.venv:
                env["VIRTUAL_ENV"] = str(self.venv)
        return env

    async def start(self):
        if self.process:
            return
        self.error = self.notice = ""
        self.elapsed = None
        self.ready.clear()
        self.gateway_token = secrets.token_urlsafe(32)
        self.started = time.monotonic()
        listener = None
        try:
            if problem := self._problem():
                raise ValueError(problem)
            token = secrets.token_hex(24)
            launched = asyncio.Event()
            listener = await asyncio.start_server(
                lambda r, w: self._status(r, w, listener, token, launched), "127.0.0.1", 0, limit=128)
            env = self._env(listener.sockets[0].getsockname()[1], token)
            flags = (dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt"
                     else dict(start_new_session=True))
            # Inherit the terminal directly. Process exit never waits for log pipe EOF.
            self.process = await asyncio.create_subprocess_exec(
                str(self.python), "-u", "-B", str(self.script), cwd=self.script.parent,
                env=env, stdin=subprocess.DEVNULL, **flags)
        except (OSError, ValueError) as exc:
            if listener:
                listener.close()
            self.state, self.error = "failed", str(exc)
            self.notify(self)
            raise ValueError(self.error) from exc
        self.listener = listener
        self.state = "starting"
        launched.set()
        self.monitor = asyncio.create_task(self._watch())
        self.notify(self)

    async def _status(self, reader, writer, listener, token, launched):
        try:
            hello = await asyncio.wait_for(reader.readline(), 3)
            if hello != (token + "\n").encode():
                return
            await launched.wait()
            if (listener is not self.listener
                    or self.state != "starting" or self.writer):
                return
            self.writer = writer
            listener.close()
            while line := await reader.readline():
                if self.writer is not writer or self.state == "stopping":
                    return
                if line == b"failed\n":
                    self.state = "failed"
                    self.error = "Managed task failed. Check the pyserver terminal for details."
                    self.ready.set()
                    self.notify(self)
                    await self._wait_for_exit(self.process)
                    return
                port, clients = map(int, line.split())
                if not 1 <= port <= 65535 or clients < 0:
                    raise ValueError("Invalid status")
                self.port, self.clients = port, clients
                if self.state == "starting":
                    self.elapsed = round((time.monotonic() - self.started) * 1000)
                    self.state = "running"
                    self.ready.set()
                    self.notice = ""
                self.notify(self)
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    def _slow_start(self):
        if self.state == "starting":
            self.notice = ("Still waiting for the app. Check for a folder dialog, terminal errors "
                           "or an outdated pyserver installation in the app environment.")
            self.notify(self)

    async def _watch(self):
        timer = asyncio.get_running_loop().call_later(START_NOTICE, self._slow_start)
        try:
            code = await self.process.wait()
        finally:
            timer.cancel()
            self.listener.close()
            if self.writer:
                self.writer.close()
                self.writer = None
        if self.state == "failed" or (code and self.state != "stopping"):
            self.state = "failed"
            self.error = self.error or f"Exit {code}. Check the pyserver terminal for details."
        else:
            self.state = "stopped"
        self.process = None
        self.ready.set()
        self.notice = ""
        self.port = self.clients = 0
        self.notify(self)

    async def stop(self):
        proc = self.process
        if not proc:
            self.state, self.error = "stopped", ""
            self.notify(self)
            return
        self.state, self.notice = "stopping", ""
        self.notify(self)
        self.listener.close()
        if self.writer:
            self.writer.close()
        else:
            # The script may be blocked before starting its web server.
            with suppress(ProcessLookupError):
                proc.terminate()
        await self._wait_for_exit(proc)

    async def _wait_for_exit(self, proc):
        monitor = self.monitor
        try:
            await asyncio.wait_for(asyncio.shield(monitor), STOP_TIMEOUT)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await monitor


class Manager(App):
    def __init__(self, settings):
        super().__init__(Path(__file__).with_name("dashboard"))
        self.settings = settings
        self.apps = {name: Child(entry, self.notify) for name, entry in settings.apps.items()}
        self.gateway = Gateway(self)
        self.closing = False
        self._ini_lock = asyncio.Lock()
        for action in (self.users, self.save_user, self.remove_user, self.authorize_browser,
                       self.revoke_browser, self.view_ini, self.register, self.unregister):
            self.api(action)
        self.api(choose_folder, queue="picker")
        self.api(self.edit_ini, queue="editor")
        self.api(self.control, concurrent=True)
        self.api(self.stop_all, concurrent=True)
        self.publish("network", self.gateway.network_info())
        self.publish("apps", list(self.apps))
        for app in self.apps.values():
            self.notify(app)

    def users(self):
        return {"users": self.settings.users}

    async def _write_ini(self, operation, *args):
        # Remote self-revocation and dashboard edits share one file, but different HTTP queues.
        async with self._ini_lock:
            return await _run_blocking(operation, *args)

    async def _update_users(self, operation, *args):
        await self._write_ini(operation, *args)
        self.emit("users_changed", True)
        await self.gateway.revoke()

    async def save_user(self, name, apps, create):
        await self._update_users(self.settings.set_access, name, apps, create)

    async def authorize_browser(self, name, key, label=""):
        await self._update_users(self.settings.authorize_browser, name, key, label)

    async def revoke_browser(self, name, key):
        await self._update_users(self.settings.revoke_browser, name, key)

    async def remove_user(self, name):
        await self._update_users(self.settings.remove_user, name)

    def notify(self, app):
        self.publish("app/" + app.name, app.info())

    def view_ini(self):
        return self.settings.view()

    def edit_ini(self):
        """Open only the active configuration on the manager computer."""
        path = str(self.settings.path)
        try:
            if sys.platform == "win32":
                os.startfile(path)
            else:
                command = ["/usr/bin/open", "-t"] if sys.platform == "darwin" else ["xdg-open"]
                subprocess.run([*command, path], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError(f"Could not open the editor. Open {path} manually.") from exc

    async def register(self, name, folder, venv=""):
        if self.closing:
            raise ValueError("Manager is shutting down")
        entry = await self._write_ini(self.settings.add, name, folder, venv)
        app = Child(entry, self.notify)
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
            await self._write_ini(self.settings.remove, name)
            del self.apps[name]
            self.emit("users_changed", True)
            await self.gateway.revoke()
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
            if action != "start":
                await app.stop()
            if action != "stop":
                await app.start()
            return app.info()

    def _configure(self, site):
        self.gateway.routes(site)
        site.cleanup_ctx.append(self.gateway.lifecycle)
        site.on_shutdown.append(self.gateway.shutdown)
        site.on_shutdown.append(self.close)

    async def close(self, site):
        self.closing = True
        await self.stop_all()

    async def stop_all(self):
        async def stop(app):
            async with app.lock:
                if app.process:
                    await app.stop()

        # A launch may hold the lock before it has a process handle.
        active = (app for app in self.apps.values() if app.process or app.lock.locked())
        await asyncio.gather(*(stop(app) for app in active))


def _open_dashboard(url):
    try:
        if webbrowser.open_new_tab(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"Could not launch the browser. Open {url} manually.", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(prog="pyserver", description=__doc__)
    parser.parse_args()
    path = Path.home() / ".pyserver.ini"
    try:
        settings = Settings(path)
    except (ValueError, OSError, RuntimeError, configparser.Error) as exc:
        parser.error(f"{path}: {exc}")
    try:
        print(f"Configuration  {settings.path}", flush=True)
        manager = Manager(settings)
        with _AppServer(manager, admin_port=settings.port) as server:
            def stop(*_):
                server.request_stop()
            signal.signal(signal.SIGINT, stop)
            signal.signal(signal.SIGTERM, stop)
            url = f"http://{_authority('127.0.0.1', server.server_port)}/"
            print(f"pyserver dashboard  {url}  (Ctrl+C to stop)", flush=True)
            for name, app in manager.apps.items():
                print(f"  /{name}  {app.script}", flush=True)
                if app.notice:
                    print(f"  Warning [app:{name}] {app.notice}", file=sys.stderr)
            # Keep the manager responsive if the browser launcher blocks.
            threading.Thread(target=_open_dashboard, args=(url,), daemon=True).start()
            server.serve_forever()
    except (ValueError, OSError, configparser.Error) as exc:
        parser.error(str(exc))
