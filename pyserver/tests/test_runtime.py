import asyncio
import json
import threading
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, WSMsgType

from pyserver import App
from pyserver.server import _AppServer, TOPIC_PROTOCOL, _run_blocking


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def running(self, app):
        with _AppServer(app, admin_port=0) as server:
            task = asyncio.create_task(server._serve())
            try:
                async with ClientSession(
                    base_url=f"http://127.0.0.1:{server.server_port}", timeout=ClientTimeout(total=5)
                ) as session:
                    yield server, session
            finally:
                server.request_stop()
                await asyncio.wait_for(task, 6)

    async def test_lifecycle_once_per_run(self):
        app = App(".")
        log = []
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        @app.lifecycle
        async def sensor():
            self.assertIs(loop, asyncio.get_running_loop())
            log.append("connect")
            try:
                yield
            finally:
                log.append("disconnect")

        @app.lifecycle
        async def stream():
            log.append("open")
            yield
            log.append("close")

        @app.background
        async def monitor():
            log.append("start")
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                log.append("stop")

        @app.api
        async def identify():
            return loop is asyncio.get_running_loop()

        for _ in range(2):
            log.clear()
            started.clear()
            async with self.running(app) as (_, client):
                await asyncio.wait_for(started.wait(), 2)
                self.assertFalse(app.has_subscribers("sensor"))
                async with client.ws_connect("/ws"), client.ws_connect("/ws"):
                    self.assertTrue(app.has_subscribers("sensor"))
                    self.assertTrue(await (await client.post("/api/identify", json={})).json())
                    self.assertEqual(log, ["connect", "open", "start"])
            self.assertFalse(app.has_subscribers("sensor"))
            self.assertEqual(log, ["connect", "open", "start", "stop", "close", "disconnect"])

    async def test_failed_setup_unwinds_without_serving(self):
        app = App(".")
        log = []

        @app.lifecycle
        async def opened():
            try:
                yield
            finally:
                log.append("closed")

        @app.lifecycle
        async def broken():
            raise RuntimeError("instrument unavailable")
            yield

        @app.background
        async def never():
            log.append("ran")

        with _AppServer(app, admin_port=0) as server, patch("pyserver.server.web.SockSite") as site:
            with self.assertRaisesRegex(RuntimeError, "instrument unavailable"):
                await server._serve()
            site.assert_not_called()
        self.assertEqual(log, ["closed"])

    async def test_registration_and_yield_count(self):
        app = App(".")
        for seconds in (0, -1, True, float("inf"), float("nan"), "1"):
            with self.assertRaises(ValueError):
                app.periodic(seconds=seconds)
        with self.assertRaises(ValueError):
            app.periodic(seconds=1, queue=" ")
        with self.assertRaises(TypeError):
            app.background(lambda: None)
        with self.assertRaises(TypeError):
            app.lifecycle(lambda: None)
        for count in (0, 2):
            app = App(".")

            @app.lifecycle
            async def bad():
                for _ in range(count):
                    yield

            with self.assertRaisesRegex(RuntimeError, "generator"):
                async with self.running(app):
                    await asyncio.sleep(0)

    async def test_task_failure_stops_app(self):
        for register in ("background", "periodic"):
            app = App(".")
            exited = asyncio.Event()

            @app.lifecycle
            async def hook():
                yield
                exited.set()

            async def failed_read():
                raise RuntimeError("sensor offline")

            if register == "background":
                app.background(failed_read)
            else:
                app.periodic(seconds=60)(failed_read)
            with self.assertLogs(level="ERROR") as logs, _AppServer(app, admin_port=0) as server:
                with self.assertRaisesRegex(RuntimeError, "sensor offline"):
                    await asyncio.wait_for(server._serve(), 3)
            self.assertTrue(exited.is_set())
            self.assertIn("failed_read", logs.output[0])

    async def test_blocking_periodic_shares_only_its_queue(self):
        app = App(".")
        loop = asyncio.get_running_loop()
        reading, waiting = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        log = []

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                if self.locked():
                    waiting.set()
                return await super().acquire()

        @app.periodic(seconds=60, queue="sensor")
        def measure():
            log.append("reading")
            loop.call_soon_threadsafe(reading.set)
            if not release.wait(5):
                raise RuntimeError("worker was never released")
            log.append("finished")

        @app.api(queue="sensor")
        async def identify():
            log.append("identified")
            return "device"

        @app.api(queue="other")
        async def ping():
            return True

        async with self.running(app) as (server, client):
            server._queues["sensor"] = ObservedLock()
            try:
                await asyncio.wait_for(reading.wait(), 2)
                request = asyncio.create_task(client.post("/api/identify", json={}))
                await asyncio.wait_for(waiting.wait(), 2)
                self.assertTrue(await (await client.post("/api/ping", json={})).json())
                self.assertEqual(log, ["reading"])
            finally:
                release.set()
            self.assertEqual(await (await request).json(), "device")
        self.assertEqual(log, ["reading", "finished", "identified"])

    async def test_cancelled_worker_keeps_lock_until_done(self):
        lock = asyncio.Lock()
        start, release = threading.Event(), threading.Event()

        def blocking():
            start.set()
            release.wait(5)

        async def read():
            async with lock:
                await _run_blocking(blocking)

        task = asyncio.create_task(read())
        try:
            self.assertTrue(await asyncio.to_thread(start.wait, 2))
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                self.assertTrue(lock.locked())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(lock.locked())

    async def test_shutdown_waits_for_blocking_sample_before_disconnect(self):
        app = App(".")
        loop = asyncio.get_running_loop()
        started, cancelling = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        log = []

        @app.lifecycle
        async def sensor():
            yield
            log.append("disconnected")

        @app.background
        async def waiting():
            try:
                await asyncio.Event().wait()
            finally:
                cancelling.set()

        @app.periodic(seconds=0.01)
        def sample():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise RuntimeError("worker was never released")
            log.append("finished")

        async with self.running(app) as (server, _):
            try:
                await asyncio.wait_for(started.wait(), 2)
                server.request_stop()
                await asyncio.wait_for(cancelling.wait(), 2)
                self.assertEqual(log, [])
                self.assertTrue(server._queues["default"].locked())
            finally:
                release.set()
        self.assertEqual(log, ["finished", "disconnected"])

    async def test_periodic_skips_missed_ticks_and_sleeps_unlocked(self):
        with _AppServer(App("."), admin_port=0) as server:
            server._stop = asyncio.Event()
            ticks = []
            now = 0

            async def sample():
                nonlocal now
                self.assertTrue(server._queues["sensor"].locked())
                ticks.append(now)
                now += 2.5

            async def sleep(delay):
                nonlocal now
                self.assertFalse(server._queues["sensor"].locked())
                now += delay
                if len(ticks) == 3:
                    server._stop.set()

            with patch("pyserver.server.asyncio.get_running_loop") as loop, patch(
                "pyserver.server.asyncio.sleep", sleep
            ):
                loop.return_value.time.side_effect = lambda: now
                await server._periodic(sample, 1, "sensor")
            self.assertEqual(ticks, [0, 3, 6])

    async def test_response_snapshots_before_releasing_queue(self):
        app = App(".")
        buffer = bytearray(b"before")

        class ReuseOnRelease(asyncio.Lock):
            def release(self):
                buffer[:] = b"after!"
                super().release()

        @app.api
        async def capture():
            return memoryview(buffer)

        async with self.running(app) as (server, client):
            server._queues["default"] = ReuseOnRelease()
            response = await client.post("/api/capture", json={})
            self.assertEqual(buffer, b"after!")
            self.assertEqual(await response.read(), b"before")

    async def test_binary_commands_without_socket(self):
        app = App(".")
        data = bytearray([0, 127, 128, 255])

        @app.api
        def capture():
            return bytes(data)

        @app.api
        async def read(mode):
            if mode == "error":
                raise ValueError("offline")
            return {
                "slice": memoryview(data)[::2],
                "zero": b"",
                "mutable": data,
                "json": {"count": 1},
                "none": None,
            }[mode]

        async with self.running(app) as (server, client):
            for action, args, expected in (
                ("capture", {}, bytes(data)),
                ("read", {"mode": "slice"}, b"\x00\x80"),
                ("read", {"mode": "zero"}, b""),
                ("read", {"mode": "mutable"}, bytes(data)),
            ):
                result = await client.post("/api/" + action, json=args)
                self.assertEqual(result.content_type, "application/octet-stream")
                self.assertEqual(await result.read(), expected)
            for mode, status, expected in (
                ("error", 400, {"error": "offline"}),
                ("json", 200, {"count": 1}),
                ("none", 200, None),
            ):
                result = await client.post("/api/read", json={"mode": mode})
                self.assertEqual(result.status, status)
                self.assertEqual(await result.json(), expected)
            self.assertFalse(server.clients)

    async def test_filtered_sockets(self):
        app = App(".")
        app.publish("a", 1)
        app.publish("b", b"two")
        app.emit("a", "old")
        async with self.running(app) as (_, client):
            async with client.ws_connect("/ws", protocols=[TOPIC_PROTOCOL]) as a, client.ws_connect(
                "/ws", protocols=[TOPIC_PROTOCOL]
            ) as b:
                self.assertFalse(app.has_subscribers("a"))
                await a.send_json({"subscribe": "a"})
                await b.send_json({"subscribe": "b"})
                self.assertEqual((await a.receive_json(timeout=2))["value"], 1)
                frame = await b.receive_bytes(timeout=2)
                self.assertEqual(frame[4 + int.from_bytes(frame[:4], "big") :], b"two")
                self.assertTrue(await asyncio.to_thread(app.has_subscribers, "a"))
                await asyncio.to_thread(app.emit, "b", 3)
                app.emit("a", b"four")
                self.assertTrue((await a.receive_bytes(timeout=2)).endswith(b"four"))
                self.assertEqual((await b.receive_json(timeout=2))["value"], 3)
                await a.send_json({"unsubscribe": "a"})
                await a.send_json({"subscribe": "b"})
                await a.receive_bytes(timeout=2)
                self.assertFalse(app.has_subscribers("a"))
                self.assertTrue(app.has_subscribers("b"))
                await a.send_str('{"subscribe":"a","subscribe":"b"}')
                self.assertEqual((await a.receive(timeout=2)).type, WSMsgType.CLOSE)
                self.assertTrue(app.has_subscribers("b"))
        self.assertFalse(app.has_subscribers("b"))

    async def test_filtered_history_and_subscription_boundary(self):
        app = App(".", history_size=2)
        sub = app._messages.subscribe(filtered=True)
        self.addCleanup(sub.close)
        app.publish("a", "snapshot")
        app.emit("a", "past")
        sub.control("subscribe", "a")
        app.publish("a", "new")
        app.emit("b", "unwanted")
        app.emit("a", "lost")
        app.emit("b", "other")
        app.emit("a", "kept")
        lost, items = await asyncio.wait_for(sub.read(), 2)
        self.assertEqual(lost, 1)
        self.assertEqual([json.loads(data)["value"] for _, data in items], ["snapshot", "new", "kept"])
        app.emit("a", "in flight")
        _, batch = await sub.read()
        sub.control("unsubscribe", "a")
        app.emit("a", "offline")
        sub.control("subscribe", "a")
        self.assertEqual(list(batch), [])
        app.emit("b", 1)
        app.emit("b", 2)
        app.emit("a", "live")
        lost, items = await sub.read()
        self.assertEqual(lost, 0)
        self.assertEqual([json.loads(data)["value"] for _, data in items], ["new", "live"])
