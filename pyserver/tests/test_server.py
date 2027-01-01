import asyncio
import json
import os
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import aiohttp
from pyserver import App
from pyserver.server import _AppServer


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.app = App(Path(__file__).resolve().parents[1] / 'dashboard', history_size=50)
        self.server = _AppServer(self.app, admin_port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, body=None, **headers):
        conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)
        self.addCleanup(conn.close)
        conn.request('GET' if body is None else 'POST', path, body,
                     {'Content-Type': 'application/json', **headers})
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def test_files(self):
        self.assertEqual(self.request('/').status, 200)
        self.assertIn(b'function connect', self.request('/pyserver.js').read())
        self.assertEqual(self.request('/%2e%2e/manager.py').status, 404)
        self.assertEqual(self.request('/', Host='other.test').status, 403)

    def test_address(self):
        host = f"localhost:{self.server.server_port}"
        self.assertEqual(self.request('/', Host=host, Origin='http://' + host).status, 200)
        self.assertEqual(self.request('/', Host='localhost:0').status, 403)
        self.assertEqual(self.request('/', Host=host, Origin='http://other.test').status, 403)

    def test_run_requires_manager_before_binding(self):
        for env in ({}, {"PYSERVER_CONTROL_PORT": "1234"},
                    {"PYSERVER_CONTROL_PORT": "abc", "PYSERVER_CONTROL_TOKEN": "t",
                     "PYSERVER_GATEWAY_TOKEN": "g"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), \
                    patch("pyserver.server.socket.create_server") as bind:
                with self.assertRaisesRegex(SystemExit, "python -m pyserver"):
                    self.app.run()
                bind.assert_not_called()
        self.assertFalse(hasattr(self.app, "server"))
        with self.assertRaises(TypeError):
            self.app.run(port=8000)
        with self.assertRaises(TypeError):
            self.app.run(ip="localhost")

    def test_commands(self):
        @self.app.api
        def double(x):
            return x * 2
        path = '/api/double'
        self.assertEqual(self.request(path, '{}').status, 400)
        self.assertEqual(self.request(path, '{}', Origin='https://other.test').status, 403)
        self.assertEqual(self.request('/api/missing', '{}').status, 404)
        self.assertEqual(json.load(self.request(path, '{"x": 5}')), 10)

    def test_websocket(self):
        asyncio.run(asyncio.wait_for(self.check_clients(), 5))

    async def check_clients(self):
        url = f'http://127.0.0.1:{self.server.server_port}/ws'
        self.app.publish('state', 0)
        self.app.publish('state', 1)
        self.app.emit('log', 'before')
        async with aiohttp.ClientSession() as session:
            with self.assertRaises(aiohttp.WSServerHandshakeError) as error:
                await session.ws_connect(url, origin="http://other.test")
            self.assertEqual(error.exception.status, 403)
            async with session.ws_connect(url) as a, session.ws_connect(url) as b:
                for client in (a, b):
                    self.assertEqual((await client.receive_json())['value'], 1)
                for i in range(49):
                    self.app.emit('log', i)
                self.app.publish('wave', bytearray(b'abc'))
                self.app.emit('block', memoryview(b'xyz'))
                for client in (a, b):
                    for i in range(49):
                        self.assertEqual(await client.receive_json(),
                                         dict(topic='log', kind='emit', value=i))
                    for topic, kind, value in [('wave', 'publish', b'abc'), ('block', 'emit', b'xyz')]:
                        buf = await client.receive_bytes()
                        end = int.from_bytes(buf[:4], 'big') + 4
                        self.assertEqual(json.loads(buf[4:end]), dict(topic=topic, kind=kind))
                        self.assertEqual(buf[end:], value)
                async with session.ws_connect(url) as late:
                    self.assertEqual((await late.receive_json())['value'], 1)
                    await late.receive_bytes()
                    self.app.emit('log', 'new')
                    self.assertEqual((await late.receive_json())['value'], 'new')

    def test_binary_frames_snapshot_buffers(self):
        from pyserver.server import _encode

        data = bytearray(b"abcdef")
        for source in (data, memoryview(data), memoryview(data)[::2], memoryview(data).cast("H")):
            with self.subTest(source=source):
                expected = bytes(source)
                frame = _encode("publish", "frame", source)
                data[0] += 1
                self.assertIsInstance(frame, bytes)
                self.assertEqual(frame[4 + int.from_bytes(frame[:4], "big"):], expected)

    def test_overflow(self):
        # Synchronous burst inside the event loop forces a deterministic backlog.
        @self.app.api
        async def burst():
            for i in range(49):
                self.app.emit('log', i)
            self.app.publish('state', 2)
            self.app.emit('log', 3)
            self.app.publish('state', 4)
            self.app.emit('log', 5)

        async def check():
            url = f'http://127.0.0.1:{self.server.server_port}'
            async with aiohttp.ClientSession() as session, session.ws_connect(url + '/ws') as client:
                async with session.post(url + '/api/burst', json={}) as result:
                    self.assertEqual(result.status, 200)
                self.assertEqual(await client.receive_json(), dict(kind='gap', missed=1))
                values = [(await client.receive_json())['value'] for _ in range(51)]
                self.assertEqual(values, [*range(1, 49), 3, 4, 5])

        asyncio.run(asyncio.wait_for(check(), 5))

    def test_queue_options(self):
        for invalid in ('', '   ', 42):
            with self.assertRaises(ValueError):
                self.app.api(queue=invalid)
        with self.assertRaises(ValueError):
            self.app.api(queue='device', concurrent=True)

    def test_default_fifo(self):
        self.check_fifo('default')

    def test_named_fifo(self):
        self.check_fifo('device')

    def check_fifo(self, name):
        from concurrent.futures import ThreadPoolExecutor

        # Observe queue admission on the server loop, without timing assumptions.
        admitted = threading.Event()
        release = threading.Event()
        started = threading.Event()
        trace = []

        class ObservedLock(asyncio.Lock):
            async def acquire(self):
                admitted.set()
                return await super().acquire()

        self.server._queues[name] = ObservedLock()
        register = self.app.api if name == 'default' else self.app.api(queue=name)

        @register
        def hold():
            trace.append('hold')
            started.set()
            if not release.wait(5):
                raise RuntimeError('Test did not release worker')
            trace.append('released')

        @self.app.api(queue=name)
        async def record(value):
            trace.append(value)
            await asyncio.sleep(0)
            if value == 2:
                raise ValueError('expected failure')
            return value

        @self.app.api(queue='independent')
        def ping():
            return 'pong'

        @self.app.api(concurrent=True)
        def free():
            return 'free'

        def post(action, data):
            conn = HTTPConnection('127.0.0.1', self.server.server_port, timeout=6)
            try:
                conn.request('POST', '/api/' + action, json.dumps(data),
                             {'Content-Type': 'application/json'})
                response = conn.getresponse()
                return response.status, json.load(response)
            finally:
                conn.close()

        with ThreadPoolExecutor(max_workers=4) as clients:
            first = clients.submit(post, 'hold', {})
            try:
                self.assertTrue(started.wait(2))
                waiting = []
                for value in (1, 2, 3):
                    admitted.clear()
                    waiting.append(clients.submit(post, 'record', {'value': value}))
                    self.assertTrue(admitted.wait(2))
                self.assertEqual(post('ping', {}), (200, 'pong'))
                self.assertEqual(post('free', {}), (200, 'free'))
                self.assertEqual(trace, ['hold'])
            finally:
                release.set()
            self.assertEqual(first.result(), (200, None))
            self.assertEqual([r.result() for r in waiting], [
                (200, 1), (400, {'error': 'expected failure'}), (200, 3)])
            self.assertEqual(trace, ['hold', 'released', 1, 2, 3])

    def test_duplicate_actions_and_cached_signature(self):
        from unittest.mock import patch

        @self.app.api
        def unique(x):
            return x

        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.app.api(unique)
        with patch("pyserver.server.inspect.signature", side_effect=AssertionError):
            self.assertEqual(json.load(self.request("/api/unique", '{"x": 7}')), 7)
            self.assertEqual(self.request("/api/unique", "{}").status, 400)


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_byte_budget_and_order(self):
        from pyserver.server import Messages, _encode
        size = len(_encode("emit", "test", b"abc"))
        m = Messages(5, history_bytes=2 * size)
        sub = m.subscribe()
        self.addCleanup(sub.close)
        m.write("publish", "p", "old")
        m.write("emit", "test", b"abc")
        m.write("emit", "test", b"def")
        m.write("publish", "p", "new")
        m.write("emit", "test", b"ghi")
        lost, items = await sub.read()
        self.assertEqual((lost, [n for n, _ in items]), (1, [3, 4, 5]))
        with self.assertRaisesRegex(ValueError, "history_bytes"):
            m.write("emit", "test", bytes(2 * size))
        self.assertEqual(m.stored_bytes, 2 * size)
        m.write("publish", "other", 1)
        m.write("publish", "p", 2)
        self.assertEqual([n for n, _ in (await sub.read())[1]], [6, 7])
        m.write("emit", "test", b"jkl")
        self.assertEqual([n for n, _ in (await sub.read())[1]], [8])
        with self.assertRaises(ValueError):
            Messages(5, history_bytes=0)
