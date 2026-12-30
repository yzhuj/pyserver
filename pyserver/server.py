"""Local browser applications with HTTP actions and WebSocket updates."""
import asyncio
import inspect
import json
import logging
import os
import secrets
import socket
import threading
from collections import OrderedDict, defaultdict, deque
from contextlib import nullcontext, suppress
from ipaddress import ip_address
from itertools import islice
from pathlib import Path

from aiohttp import web


def _authority(ip, port):
    host = f"[{ip}]" if ":" in ip else ip
    return host if port == 80 else f"{host}:{port}"


async def _run_blocking(function, /, *args, **kwargs):
    """Keep the caller's lock until the worker finishes, even on cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await worker
        raise


async def _stream_updates(ws, send, source):
    """Close both halves when the publisher or the browser disconnects."""
    async def publish():
        try:
            await send(ws, source)
        finally:
            await ws.close()

    sender = asyncio.create_task(publish())
    try:
        async for _ in ws:
            await ws.close(code=1003, message=b"Use HTTP POST for commands")
    finally:
        sender.cancel()
        with suppress(asyncio.CancelledError, ConnectionError):
            await sender


class App:
    def __init__(self, directory, *, history_size=1000, history_bytes=None):
        self.root = Path(directory).resolve(strict=True)
        self.actions = {}
        self._messages = Messages(history_size, history_bytes)

    def api(self, function=None, *, queue=None, concurrent=False):
        """Serialize HTTP calls by queue name, or opt out with concurrent=True."""
        if not isinstance(concurrent, bool):
            raise TypeError("concurrent must be a boolean")
        if queue is not None:
            if not isinstance(queue, str) or not queue.strip():
                raise ValueError("queue must be a nonempty name")
            if concurrent:
                raise ValueError("Choose either queue or concurrent=True")
        name = None if concurrent else (queue or "default")

        def register(action):
            if action.__name__ in self.actions:
                raise ValueError(f"Duplicate API action: {action.__name__}")
            self.actions[action.__name__] = (
                action, name, inspect.signature(action), inspect.iscoroutinefunction(action)
            )
            return action

        return register if function is None else register(function)

    def publish(self, topic, value):
        """Replace the current value of a topic. New clients get the latest state."""
        self._messages.write("publish", topic, value)

    def emit(self, topic, value):
        """Send an ordered event to current clients, subject to the history limit."""
        self._messages.write("emit", topic, value)

    def _configure(self, site):
        """Register manager routes before the static file fallback."""

    def server(self, port=8000, *, ip="127.0.0.1"):
        managed = "PYSERVER_CONTROL_PORT" in os.environ
        if managed:
            ip, port = "127.0.0.1", 0
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer from 0 to 65535")
        address = ip_address("127.0.0.1" if ip == "localhost" else ip)
        return _AppServer(address, port, self, managed)

    def run(self, port=8000, *, ip="127.0.0.1"):
        with self.server(port, ip=ip) as server:
            if not server.managed:
                address = ip_address(server.server_address[0])
                if not address.is_loopback:
                    print(f"Warning: listening on {address} without authentication or TLS.")
                if address.is_unspecified:
                    address = "::1" if address.version == 6 else "127.0.0.1"
                host = _authority(str(address), server.server_port)
                print(f"Open http://{host}/  (Ctrl+C to stop)", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


CHILD_KEY = web.AppKey("gateway_token", str)


@web.middleware
async def _local_origin(request, handler):
    ip, port = request.transport.get_extra_info("sockname")[:2]
    hosts = {_authority(ip, port)}
    if ip in ("127.0.0.1", "::1"):
        hosts.add(_authority("localhost", port))
    host = request.headers.get("Host")
    expected = request.app.get(CHILD_KEY)
    if expected is not None:
        provided = request.headers.get("X-Pyserver-Child", "")
        if not provided.isascii() or not secrets.compare_digest(expected, provided):
            raise web.HTTPForbidden(text="Use the manager URL.")
    if (host not in hosts or request.headers.get("Origin", "http://" + host) != "http://" + host
            or request.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")):
        return web.json_response({"error": "Use the printed local URL"}, status=403)
    return await handler(request)


async def _headers(request, response):
    response.headers.update({
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'",
    })


class _AppServer:
    """Synchronous server lifecycle around one aiohttp event loop."""
    def __init__(self, address, port, app, managed):
        self.managed = managed
        self.app = app
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self.socket = socket.create_server((str(address), port), family=family)
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]
        self.clients = set()
        # asyncio.Lock wakes waiters in FIFO order, without a worker per queue.
        self._control = None
        self._queues = defaultdict(asyncio.Lock)
        self._started = threading.Event()
        self._done = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.server_close()

    def server_close(self):
        self.socket.close()

    def serve_forever(self):
        try:
            asyncio.run(self._serve())
        finally:
            self._done.set()

    def request_stop(self):
        """Signal a running server without blocking its event loop."""
        if self._started.is_set() and not self._done.is_set():
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._stop.set)

    def shutdown(self):
        """Stop the server from a different thread."""
        self._started.wait()
        self.request_stop()
        self._done.wait()

    async def _serve(self):
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._started.set()
        site = web.Application(middlewares=[_local_origin], client_max_size=1048577)
        if self.managed:
            site[CHILD_KEY] = os.environ.pop("PYSERVER_GATEWAY_TOKEN")
        site.on_response_prepare.append(_headers)
        site.on_shutdown.append(self._close_clients)
        site.router.add_post("/api/{name}", self._command)
        site.router.add_get("/ws", self._websocket)
        self.app._configure(site)
        site.router.add_get("/{path:.*}", self._file)
        runner = web.AppRunner(site, shutdown_timeout=3)
        await runner.setup()
        try:
            await web.SockSite(runner, self.socket).start()
            if self.managed:
                await self._monitor_manager()
            else:
                await self._stop.wait()
        finally:
            await runner.cleanup()

    async def _monitor_manager(self):
        """The manager closes its end on stop or exit. Never parse application logs."""
        port = int(os.environ.pop("PYSERVER_CONTROL_PORT"))
        token = os.environ.pop("PYSERVER_CONTROL_TOKEN")
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self._control = writer
        writer.write((token + "\n").encode())
        self._report()
        tasks = [asyncio.create_task(reader.read(1)), asyncio.create_task(self._stop.wait())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._control = None
            writer.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _report(self):
        if self._control:
            self._control.write(f"{self.server_port} {len(self.clients)}\n".encode())

    async def _close_clients(self, site):
        await asyncio.gather(*(ws.close(code=1001) for ws in tuple(self.clients)))

    def _resolve_file(self, name):
        try:
            path = (self.app.root / name).resolve()
            if path.is_relative_to(self.app.root) and path.is_file():
                return path
        except (ValueError, OSError, RuntimeError):
            pass
        raise web.HTTPNotFound()

    async def _file(self, request):
        name = request.match_info["path"] or "index.html"
        if name == "pyserver.js":
            path = Path(__file__).with_name(name)
        else:
            # Cloud-backed app directories may stall during path and symlink checks.
            path = await asyncio.to_thread(self._resolve_file, name)
        headers = {"Content-Type": "text/javascript"} if path.suffix == ".js" else {}
        return web.FileResponse(path, headers=headers)

    async def _command(self, request):
        registration = self.app.actions.get(request.match_info["name"])
        if registration is None:
            return web.json_response({"error": "Unknown action"}, status=404)
        action, queue, signature, is_async = registration
        if request.content_type != "application/json":
            return web.json_response({"error": "Expected JSON"}, status=415)
        try:
            args = json.loads(await request.read())
            signature.bind(**args)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "Expected at most 1 MiB"}, status=413)
        except (TypeError, ValueError, RecursionError):
            return web.json_response({"error": "Invalid JSON arguments"}, status=400)
        gate = self._queues[queue] if queue is not None else nullcontext()
        try:
            async with gate:
                if is_async:
                    result = await action(**args)
                else:
                    result = await _run_blocking(action, **args)
                body = json.dumps(result, allow_nan=False)
            return web.Response(text=body, content_type="application/json")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception:
            logging.exception("Application action failed")
            return web.json_response({"error": "Application error"}, status=500)

    async def _websocket(self, request):
        ws = web.WebSocketResponse(heartbeat=30, compress=False)
        sub = self.app._messages.subscribe()
        try:
            await ws.prepare(request)
            self.clients.add(ws)
            self._report()
            await _stream_updates(ws, self._send, sub)
        finally:
            sub.close()
            self.clients.discard(ws)
            self._report()
        return ws

    @staticmethod
    async def _send(ws, sub):
        items, sub.initial = sub.initial, []
        while True:
            for _, data in items:
                if isinstance(data, bytes):
                    await ws.send_bytes(data)
                else:
                    await ws.send_str(data)
            items.clear()
            lost, items = await sub.read()
            if lost:
                await ws.send_json({"kind": "gap", "missed": lost})


def _encode(kind, topic, value):
    if not isinstance(topic, str) or not topic:
        raise ValueError("Expected a non-empty topic string")
    metadata = {"kind": kind, "topic": topic}
    if isinstance(value, (bytes, bytearray, memoryview)):
        header = json.dumps(metadata, separators=(",", ":")).encode()
        # Concatenation already copies a contiguous buffer into the immutable frame.
        if isinstance(value, memoryview) and not value.c_contiguous:
            value = value.tobytes()
        return len(header).to_bytes(4, "big") + header + value
    return json.dumps({**metadata, "value": value}, allow_nan=False, separators=(",", ":"))


class Messages:
    """One shared event history, plus replaceable state for each topic."""
    def __init__(self, history_size, history_bytes=None):
        if type(history_size) is not int or history_size < 1:
            raise ValueError("history_size must be a positive integer")
        if history_bytes is not None and (type(history_bytes) is not int or history_bytes < 1):
            raise ValueError("history_bytes must be a positive integer or None")
        self.byte_limit = history_bytes
        self.stored_bytes = 0
        self.lock = threading.Lock()
        self.latest = OrderedDict()
        self.history = deque(maxlen=history_size)
        self.version = 0
        self.event_count = 0
        self.listeners = set()

    def write(self, kind, topic, value):
        payload = _encode(kind, topic, value)
        # JSON frames use ASCII escapes, so len is the wire size for both frame types.
        if kind == "emit" and self.byte_limit and len(payload) > self.byte_limit:
            raise ValueError("Encoded event exceeds history_bytes")
        with self.lock:
            self.version += 1
            item = (self.version, payload)
            if kind == "publish":
                self.latest[topic] = item
                self.latest.move_to_end(topic)
            else:
                if self.byte_limit:
                    while (len(self.history) == self.history.maxlen or
                           self.stored_bytes + len(payload) > self.byte_limit):
                        self.stored_bytes -= len(self.history.popleft()[1])
                    self.stored_bytes += len(payload)
                self.history.append(item)
                self.event_count += 1
            for listener in self.listeners:
                listener.notify()

    def forget(self, topic):
        """Exclude a retired dashboard entry from future snapshots."""
        with self.lock:
            self.latest.pop(topic, None)

    def subscribe(self):
        with self.lock:
            listener = Subscription(self)
            self.listeners.add(listener)
            return listener


class Subscription:
    """One cursor per client. Access shared state only under the broker lock."""
    def __init__(self, messages):
        self.messages = messages
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.pending = False
        # Capture the state before the handshake. Earlier events are never replayed.
        self.initial = list(messages.latest.values())
        self.version = messages.version
        self.event_count = messages.event_count

    def close(self):
        with self.messages.lock:
            self.messages.listeners.discard(self)

    def notify(self):
        # Coalesce wakeups, including those sent by acquisition threads.
        if not self.pending:
            self.pending = True
            self.loop.call_soon_threadsafe(self.ready.set)

    async def read(self):
        await self.ready.wait()
        self.ready.clear()
        m = self.messages
        with m.lock:
            self.pending = False
            count = m.event_count - self.event_count
            lost = max(0, count - len(m.history))
            # Both tails are newest first. Never scan the already-read history.
            items = []
            for item in reversed(m.latest.values()):
                if item[0] <= self.version:
                    break
                items.append(item)
            if count:
                items.extend(islice(reversed(m.history), count - lost))
            self.version = m.version
            self.event_count = m.event_count
        items.sort()
        return lost, items
