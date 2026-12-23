"""Local browser applications with HTTP actions and WebSocket updates."""
import asyncio
import inspect
import json
import logging
import socket
import threading
from collections import defaultdict
from contextlib import nullcontext, suppress
from ipaddress import ip_address
from pathlib import Path

from aiohttp import web

from ._messages import Messages


def _authority(ip, port):
    host = f"[{ip}]" if ":" in ip else ip
    return host if port == 80 else f"{host}:{port}"


class App:
    def __init__(self, directory, *, history_size=1000):
        self.root = Path(directory).resolve(strict=True)
        self.actions = {}
        self._messages = Messages(history_size)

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
            self.actions[action.__name__] = (action, name)
            return action

        return register if function is None else register(function)

    def publish(self, topic, value):
        """Replace the current value of a topic. New clients get the latest state."""
        self._messages.write("publish", topic, value)

    def emit(self, topic, value):
        """Send an ordered event to current clients, subject to the history limit."""
        self._messages.write("emit", topic, value)

    def server(self, port=8000, *, ip="127.0.0.1"):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Port must be an integer from 0 to 65535")
        address = ip_address("127.0.0.1" if ip == "localhost" else ip)
        return _AppServer(address, port, self)

    def run(self, port=8000, *, ip="127.0.0.1"):
        with self.server(port, ip=ip) as server:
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


@web.middleware
async def _local_origin(request, handler):
    ip, port = request.transport.get_extra_info("sockname")[:2]
    hosts = {_authority(ip, port)}
    if ip in ("127.0.0.1", "::1"):
        hosts.add(_authority("localhost", port))
    host = request.headers.get("Host")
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
    def __init__(self, address, port, app):
        self.app = app
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self.socket = socket.create_server((str(address), port), family=family)
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]
        self.clients = set()
        # asyncio.Lock wakes waiters in FIFO order, without a worker per queue.
        self._queues = defaultdict(asyncio.Lock)
        self._started = threading.Event()
        self._done = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.server_close()

    def server_close(self):
        self.socket.close()

    def serve_forever(self, poll_interval=0.5):
        # poll_interval is accepted for compatibility. The event loop wakes on demand.
        try:
            asyncio.run(self._serve())
        finally:
            self._done.set()

    def shutdown(self):
        """Stop the server from a different thread."""
        self._started.wait()
        if not self._done.is_set():
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._stop.set)
            self._done.wait()

    async def _serve(self):
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._started.set()
        site = web.Application(middlewares=[_local_origin], client_max_size=1048577)
        site.on_response_prepare.append(_headers)
        site.on_shutdown.append(self._close_clients)
        site.router.add_post("/api/{name}", self._command)
        site.router.add_get("/ws", self._websocket)
        site.router.add_get("/{path:.*}", self._file)
        runner = web.AppRunner(site, shutdown_timeout=3)
        await runner.setup()
        try:
            await web.SockSite(runner, self.socket).start()
            await self._stop.wait()
        finally:
            await runner.cleanup()

    async def _close_clients(self, site):
        await asyncio.gather(*(ws.close(code=1001) for ws in tuple(self.clients)))

    async def _file(self, request):
        name = request.match_info["path"] or "index.html"
        if name == "PyServer.js":
            path = Path(__file__).with_name(name)
        else:
            try:
                path = (self.app.root / name).resolve()
                if not path.is_relative_to(self.app.root) or not path.is_file():
                    raise ValueError
            except (ValueError, OSError, RuntimeError):
                raise web.HTTPNotFound()
        headers = {"Content-Type": "text/javascript"} if path.suffix == ".js" else {}
        return web.FileResponse(path, headers=headers)

    async def _command(self, request):
        registration = self.app.actions.get(request.match_info["name"])
        if registration is None:
            return web.json_response({"error": "Unknown action"}, status=404)
        action, queue = registration
        if request.content_type != "application/json":
            return web.json_response({"error": "Expected JSON"}, status=415)
        try:
            args = json.loads(await request.read())
            inspect.signature(action).bind(**args)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "Expected at most 1 MiB"}, status=413)
        except (TypeError, ValueError, RecursionError):
            return web.json_response({"error": "Invalid JSON arguments"}, status=400)
        gate = self._queues[queue] if queue is not None else nullcontext()
        try:
            async with gate:
                if inspect.iscoroutinefunction(action):
                    result = await action(**args)
                else:
                    # Cancelling an HTTP task cannot stop a running Python thread.
                    # Keep the queue occupied until the worker actually finishes.
                    worker = asyncio.create_task(asyncio.to_thread(action, **args))
                    try:
                        result = await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        await worker
                        raise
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
            sender = asyncio.create_task(self._send(ws, sub))
            try:
                async for message in ws:
                    # Commands use HTTP. aiohttp handles ping/pong and close frames.
                    await ws.close(code=1003, message=b"Use HTTP POST for commands")
            finally:
                sender.cancel()
                with suppress(asyncio.CancelledError, ConnectionError):
                    await sender
        finally:
            sub.close()
            self.clients.discard(ws)
        return ws

    async def _send(self, ws, sub):
        items, sub.initial = sub.initial, []
        try:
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
        finally:
            if not ws.closed:
                await ws.close()
