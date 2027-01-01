"""Local browser applications with HTTP actions and WebSocket updates."""
import asyncio
import inspect
import json
import logging
import math
import os
import secrets
import socket
import threading
from collections import OrderedDict, defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path

from aiohttp import WSMsgType, web


def _authority(ip, port):
    host = f"[{ip}]" if ":" in ip else ip
    return host if port == 80 else f"{host}:{port}"


async def _run_blocking(function, /, *args, **kwargs):
    """Keep the caller's lock until the worker finishes, even on cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        # A second cancellation (e.g. HTTP shutdown) must not release the lock.
        while not worker.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(worker)
        worker.result()
        raise


def _queue_name(queue):
    if queue is None:
        return "default"
    if not isinstance(queue, str) or not queue.strip():
        raise ValueError("queue must be a nonempty name")
    return queue


TOPIC_PROTOCOL = "pyserver.topics.v1"


def _update_socket():
    return web.WebSocketResponse(heartbeat=30, compress=False, protocols=(TOPIC_PROTOCOL,),
                                 max_msg_size=16 * 1024)


def _control_message(msg):
    if msg.type == WSMsgType.TEXT:
        # Preserve duplicate keys for validation and distinguish objects from arrays.
        pairs = json.loads(msg.data, object_pairs_hook=tuple)
        if isinstance(pairs, tuple) and len(pairs) == 1:
            action, topic = pairs[0]
            if action in ("subscribe", "unsubscribe"):
                _check_topic(topic)
                return action, topic
    raise ValueError("Expected a subscription control")


async def _stream_updates(ws, send, source, *, forward=False):
    """Close both halves when the publisher or the browser disconnects."""
    async def publish():
        try:
            await send(ws, source)
        finally:
            await ws.close()

    sender = asyncio.create_task(publish())
    try:
        async for msg in ws:
            if ws.ws_protocol != TOPIC_PROTOCOL:
                await ws.close(code=1003, message=b"Use HTTP POST for commands")
                break
            try:
                action, topic = _control_message(msg)
                if forward:
                    # Preserve the validated text and its byte size at the second hop.
                    await source.send_str(msg.data)
                else:
                    source.control(action, topic)
            except (ValueError, RecursionError):
                await ws.close(code=1008, message=b"Invalid subscription")
                break
    finally:
        sender.cancel()
        with suppress(asyncio.CancelledError, ConnectionError):
            await sender


class App:
    def __init__(self, directory, *, history_size=1000, history_bytes=None):
        self.root = Path(directory).resolve(strict=True)
        self.actions = {}
        self._messages = Messages(history_size, history_bytes)
        self._hooks = []
        self._jobs = []

    def lifecycle(self, hook):
        """Enter once at startup and unwind after all managed work stops."""
        if not inspect.isasyncgenfunction(hook):
            raise TypeError("Expected an async generator with one yield")
        inspect.signature(hook).bind()
        self._hooks.append(asynccontextmanager(hook))
        return hook

    def background(self, function):
        """Schedule one coroutine for this process, independent of open tabs."""
        if not inspect.iscoroutinefunction(function):
            raise TypeError("Expected an async function")
        inspect.signature(function).bind()
        self._jobs.append((function, None, None))
        return function

    def periodic(self, *, seconds, queue=None):
        """Run immediately, then at fixed intervals, skipping missed ticks."""
        if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                or seconds <= 0 or not math.isfinite(seconds)):
            raise ValueError("seconds must be a positive finite interval")
        name = _queue_name(queue)

        def register(function):
            if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
                raise TypeError("Expected a regular or async function")
            inspect.signature(function).bind()
            self._jobs.append((function, seconds, name))
            return function

        return register

    def api(self, function=None, *, queue=None, concurrent=False):
        """Serialize HTTP calls by queue name, or opt out with concurrent=True."""
        if not isinstance(concurrent, bool):
            raise TypeError("concurrent must be a boolean")
        if concurrent and queue is not None:
            raise ValueError("Choose either queue or concurrent=True")
        name = None if concurrent else _queue_name(queue)

        def register(action):
            if action.__name__ in self.actions:
                raise ValueError(f"Duplicate API action: {action.__name__}")
            self.actions[action.__name__] = (
                action, name, inspect.signature(action), inspect.iscoroutinefunction(action)
            )
            return action

        return register if function is None else register(function)

    def publish(self, topic, value):
        """Replace the current value of a topic. New subscribers get the latest state."""
        self._messages.write("publish", topic, value)

    def emit(self, topic, value):
        """Send an ordered event to current subscribers, subject to the history limit."""
        self._messages.write("emit", topic, value)

    def has_subscribers(self, topic):
        """Check current interest in a topic from any thread."""
        _check_topic(topic)
        with self._messages.lock:
            return any(sub.wants(topic) for sub in self._messages.listeners)

    def _configure(self, site):
        """Register manager routes before the static file fallback."""

    def run(self):
        """Serve this application until its manager stops it."""
        with _AppServer(self) as server:
            server.serve_forever()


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
    def __init__(self, app, *, admin_port=None):
        self.app = app
        self._gateway_token = None
        if admin_port is None:
            # Only the manager binds an admin listener. A child must have both
            # control credentials and the gateway token before opening a socket.
            port = os.environ.pop("PYSERVER_CONTROL_PORT", "")
            self._control_token = os.environ.pop("PYSERVER_CONTROL_TOKEN", "")
            self._gateway_token = os.environ.pop("PYSERVER_GATEWAY_TOKEN", "")
            if not (port.isascii() and port.isdecimal() and len(port) <= 5
                    and 1 <= int(port) <= 65535 and self._control_token and self._gateway_token):
                raise SystemExit("Start the manager with 'python -m pyserver', then open "
                                 "this app from the dashboard.")
            self._control_port = int(port)
        self.socket = socket.create_server(("127.0.0.1", admin_port or 0))
        self.server_address = self.socket.getsockname()
        self.server_port = self.server_address[1]
        self.clients = set()
        # asyncio.Lock wakes waiters in FIFO order, without a worker per queue.
        self._control = None
        self._queues = defaultdict(asyncio.Lock)
        self._commands = set()
        self._failure = None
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
        if self._gateway_token is not None:
            site[CHILD_KEY] = self._gateway_token
        site.on_response_prepare.append(_headers)
        site.on_shutdown.append(self._close_clients)
        site.router.add_post("/api/{name}", self._command)
        site.router.add_get("/ws", self._websocket)
        self.app._configure(site)
        site.cleanup_ctx.append(self._lifecycle)
        site.router.add_get("/{path:.*}", self._file)
        runner = web.AppRunner(site, shutdown_timeout=3)
        try:
            await runner.setup()
            await web.SockSite(runner, self.socket).start()
            if self._gateway_token is not None:
                await self._monitor_manager()
            else:
                await self._stop.wait()
        finally:
            self._stop.set()
            await runner.cleanup()
        if self._failure is not None:
            raise self._failure

    async def _lifecycle(self, site):
        async with AsyncExitStack() as stack:
            for hook in self.app._hooks:
                await stack.enter_async_context(hook())
            tasks = []
            try:
                for function, seconds, queue in self.app._jobs:
                    coro = (function() if seconds is None
                            else self._periodic(function, seconds, queue))
                    task = asyncio.create_task(coro, name=function.__name__)
                    tasks.append(task)
                    task.add_done_callback(self._job_done)
                yield
            finally:
                self._stop.set()
                for task in tasks:
                    task.cancel()
                # aiohttp can time out while a cancelled handler awaits a worker.
                await asyncio.gather(*tasks, *self._commands, return_exceptions=True)

    def _job_done(self, task):
        if task.cancelled():
            if self._stop.is_set():
                return
            error = RuntimeError("Managed task cancelled unexpectedly")
        else:
            error = task.exception()
            if error is None:
                return
        logging.error("Managed task %s failed", task.get_name(), exc_info=error)
        if self._failure is None:
            self._failure = error
            self._stop.set()
            if self._control:
                self._control.write(b"failed\n")

    async def _periodic(self, function, seconds, queue):
        clock = asyncio.get_running_loop().time
        deadline = clock()
        is_async = inspect.iscoroutinefunction(function)
        while not self._stop.is_set():
            async with self._queues[queue]:
                if self._stop.is_set():
                    return
                if is_async:
                    await function()
                else:
                    await _run_blocking(function)
            now = clock()
            deadline += seconds
            if deadline <= now:
                deadline = now + (seconds - (now - deadline) % seconds)
            await asyncio.sleep(deadline - now)

    async def _monitor_manager(self):
        """The manager closes its end on stop or exit. Never parse application logs."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self._control_port)
        self._control = writer
        writer.write((self._control_token + "\n").encode())
        if self._failure is not None:
            writer.write(b"failed\n")
        else:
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
        if self._control and not self._stop.is_set():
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
        task = asyncio.current_task()
        self._commands.add(task)
        try:
            async with gate:
                if self._stop.is_set():
                    return web.json_response({"error": "Application stopping"}, status=503)
                if is_async:
                    result = await action(**args)
                else:
                    result = await _run_blocking(action, **args)
                if isinstance(result, (bytes, bytearray, memoryview)):
                    return web.Response(body=bytes(result), content_type="application/octet-stream")
                body = json.dumps(result, allow_nan=False)
            return web.Response(text=body, content_type="application/json")
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception:
            logging.exception("Application action failed")
            return web.json_response({"error": "Application error"}, status=500)
        finally:
            self._commands.discard(task)

    async def _websocket(self, request):
        ws = _update_socket()
        sub = self.app._messages.subscribe(filtered=ws.can_prepare(request).protocol == TOPIC_PROTOCOL)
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
            del items
            lost, items = await sub.read()
            if lost:
                await ws.send_json({"kind": "gap", "missed": lost})


def _check_topic(topic):
    if not isinstance(topic, str) or not topic:
        raise ValueError("Expected a non-empty topic string")


def _encode(kind, topic, value):
    _check_topic(topic)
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
                while (len(self.history) == self.history.maxlen or
                       (self.byte_limit and self.stored_bytes + len(payload) > self.byte_limit)):
                    version, old_topic, old = self.history.popleft()
                    self.stored_bytes -= len(old)
                    for listener in self.listeners:
                        if listener.unread(old_topic, version):
                            listener.lost += 1
                self.stored_bytes += len(payload)
                self.history.append((self.version, topic, payload))
            for listener in self.listeners:
                if listener.wants(topic):
                    listener.notify()

    def forget(self, topic):
        """Exclude a retired dashboard entry from future snapshots."""
        with self.lock:
            self.latest.pop(topic, None)

    def subscribe(self, *, filtered=False):
        with self.lock:
            listener = Subscription(self, filtered)
            self.listeners.add(listener)
            return listener


@dataclass
class _Interest:
    since: int
    active: bool = True


class Subscription:
    """One cursor per client. Access shared state only under the broker lock."""
    def __init__(self, messages, filtered):
        self.messages = messages
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.pending = False
        # Capture the state before the handshake. Earlier events are never replayed.
        self.initial = [] if filtered else list(messages.latest.values())
        self.version = messages.version
        self.lost = 0
        self.topics = {} if filtered else None
        self.snapshots = {}

    def wants(self, topic):
        return self.topics is None or topic in self.topics

    def unread(self, topic, version):
        if version <= self.version:
            return False
        return self.topics is None or (topic in self.topics and version > self.topics[topic].since)

    def control(self, action, topic):
        m = self.messages
        with m.lock:
            if action == "unsubscribe":
                interest = self.topics.pop(topic, None)
                if interest:
                    interest.active = False
                    self.snapshots.pop(topic, None)
            elif topic not in self.topics:
                if len(self.topics) >= 4096:
                    raise ValueError("Too many subscriptions")
                # This boundary includes the captured state and excludes all past events.
                self.topics[topic] = _Interest(m.version)
                if topic in m.latest:
                    self.snapshots[topic] = m.latest[topic]
                    self.notify()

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
            lost, self.lost = self.lost, 0
            # Both tails are newest first. Never scan the already-read history.
            items = [(v, data, topic) for topic, (v, data) in self.snapshots.items()]
            self.snapshots.clear()
            for topic, (version, data) in reversed(m.latest.items()):
                if version <= self.version:
                    break
                if self.unread(topic, version):
                    items.append((version, data, topic))
            for version, topic, data in reversed(m.history):
                if version <= self.version:
                    break
                if self.unread(topic, version):
                    items.append((version, data, topic))
            self.version = m.version
        items.sort()
        if self.topics is None:
            return lost, [(v, data) for v, data, _ in items]
        # Controls and sends share a loop. Invalidate outstanding frames even if
        # the same topic is removed and re-added while the socket is backpressured.
        batch = [(v, data, self.topics[topic]) for v, data, topic in items]
        return lost, ((v, data) for v, data, interest in batch if interest.active)
