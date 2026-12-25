"""Manage one app process and its private, per-launch status connection."""
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

START_NOTICE = 10
STOP_TIMEOUT = 3


class Child:
    def __init__(self, entry, manager_port, notify):
        self.name = entry.name
        self.script = entry.directory / "main.py"
        self.python, self.venv = entry.python, entry.venv
        self.manager_port, self.notify = manager_port, notify
        self.lock = asyncio.Lock()
        self.process = self.monitor = self.writer = None
        self.state, self.error, self.notice = "stopped", "", ""
        self.port = self.clients = 0
        self.elapsed = None

    def info(self):
        return dict(name=self.name, state=self.state, error=self.error, notice=self.notice,
                    clients=self.clients, port=self.port or None,
                    pid=self.process.pid if self.process else None,
                    environment=str(self.python), path=str(self.script), ms=self.elapsed)

    def _env(self, port, control_port, token):
        env = dict(os.environ, PYSERVER_MANAGER_PORT=str(self.manager_port),
                   PYSERVER_APP_PORT=str(port), PYTHONIOENCODING="utf-8",
                   PYSERVER_CONTROL_PORT=str(control_port), PYSERVER_CONTROL_TOKEN=token)
        env["PATH"] = str(self.python.parent) + os.pathsep + env.get("PATH", "")
        if self.venv or self.python != Path(sys.executable):
            for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
                env.pop(key, None)
            if self.venv:
                env["VIRTUAL_ENV"] = str(self.venv)
        return env

    async def start(self, port=0):
        if self.process:
            return
        self.error = self.notice = ""
        self.elapsed = None
        self.started = time.monotonic()
        self.requested_port = port
        listener = None
        try:
            if self.script.is_symlink() or not self.script.is_file():
                raise ValueError(f"Expected a regular entry file: {self.script}")
            if not self.python.is_file():
                raise ValueError(f"Missing interpreter: {self.python}")
            token = secrets.token_hex(24)
            launched = asyncio.Event()
            listener = await asyncio.start_server(
                lambda r, w: self._status(r, w, listener, token, launched), "127.0.0.1", 0, limit=128)
            env = self._env(port, listener.sockets[0].getsockname()[1], token)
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
                port, clients = map(int, line.split())
                if not 1 <= port <= 65535 or clients < 0:
                    raise ValueError("Invalid status")
                self.port, self.clients = port, clients
                if self.state == "starting":
                    self.elapsed = round((time.monotonic() - self.started) * 1000)
                    self.state = "running"
                    self.notice = ""
                    if self.requested_port and port != self.requested_port:
                        self.notice = "Previous port busy. Open the app again from the dashboard."
                self.notify(self)
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()

    def _slow_start(self):
        if self.state == "starting":
            self.notice = ("Still waiting for the app. Check for a folder dialog, terminal errors "
                           "or an outdated PyServer installation in the app environment.")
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
        if code and self.state != "stopping":
            self.state = "failed"
            self.error = f"Exit {code}. Check the PyServer terminal for details."
        else:
            self.state = "stopped"
        self.process = None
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
        try:
            await asyncio.wait_for(asyncio.shield(self.monitor), STOP_TIMEOUT)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await self.monitor
