import asyncio
from base64 import b64encode
from pathlib import Path
import tempfile
import unittest
from unittest.mock import ANY, patch

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer, unused_port
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from pyserver._config import Settings
from pyserver._gateway import _https_bind_address
from pyserver.manager import Manager


def browser():
    private = ec.generate_private_key(ec.SECP256R1())
    encoded = private.public_key().public_bytes(serialization.Encoding.DER,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    return private, b64encode(encoded).decode()


def sign(private, text):
    der = private.sign(text.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    return b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "apps.ini"
        self.path.write_text("[remote]\norigin = https://direct.example:8443\n"
                             "[proxy]\norigin = https://apps.example\n[app:demo]\npath = demo\n[app:other]\npath = other\n")
        self.settings = Settings(self.path)
        self.private, self.key = browser()
        self.settings.save_user("alice", {"laptop": self.key}, ["demo"])
        self.manager = Manager(self.settings)
        self.gateway = self.manager.gateway
        self.auth = self.gateway.auth
        self.addAsyncCleanup(self.manager.close, None)

    def remote_client(self, site=None):
        if site is None:
            site = self.gateway.remote_site(self.auth)
        return TestClient(TestServer(site), headers={"Host": "direct.example:8443"})

    def test_https_listener_scope(self):
        for origin in ("https://localhost:1111", "https://localhost", "https://127.0.0.1:8443"):
            self.assertEqual(_https_bind_address(origin), "127.0.0.1")
        self.assertEqual(_https_bind_address("https://apps.example.com:8443"), "0.0.0.0")

    def test_permissions(self):
        self.assertFalse(self.settings.remote)
        self.assertEqual(Settings(self.path).users, self.settings.users)
        original = self.path.read_bytes()
        for name, keys, apps in [("", {"pc": self.key}, []), ("bob", {"pc": self.key}, []),
                                 ("alice", {"pc": "bad"}, []), ("alice", {"pc": self.key}, ["x"]),
                                 ("alice", {"bad\nkey": self.key}, [])]:
            with self.assertRaises(ValueError):
                self.settings.save_user(name, keys, apps)
            self.assertEqual(self.path.read_bytes(), original)
        self.settings.remove("demo")
        self.assertEqual(Settings(self.path).users["alice"]["apps"], [])

    async def test_username_round_trip(self):
        name = "Dr. María O'Neil • 王小明 🌿 (Research & Development)"
        _, key = browser()
        await self.manager.save_user(name, ["demo"], True)
        await self.manager.authorize_browser(name, key, "pc")
        self.assertIn(f"[user:{name}]", self.path.read_text(encoding="utf-8"))
        original = self.path.read_bytes()
        for other in (name, name.upper(), name.replace("í", "i\u0301")):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "already exists"):
                await self.manager.save_user(other, [], True)
        self.assertEqual(self.path.read_bytes(), original)
        reloaded = Settings(self.path)
        self.assertEqual(reloaded.users[name]["apps"], ["demo"])
        reloaded.save_user(name, {"pc": key}, ["other"])
        self.assertEqual(Settings(self.path).users[name]["apps"], ["other"])
        reloaded.remove_user(name)
        self.assertEqual(list(Settings(self.path).users), ["alice"])

    def test_invalid_username_keeps_ini_intact(self):
        _, key = browser()
        original = self.path.read_bytes()
        for name in ("", "  ", " a", "a ", "A[B", "a]b", "a\nb", "a\rb", "a\x00", "a\u2028b"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.settings.save_user(name, {"pc": key}, [])
            self.assertEqual(self.path.read_bytes(), original)

    async def test_challenge_and_revocation(self):
        other, key = browser()
        with self.assertRaises(ValueError):
            self.auth.challenge(key)
        text = self.auth.challenge(self.key)
        with self.assertRaises(ValueError):
            self.auth.verify(text, sign(other, text))
        text = self.auth.challenge(self.key)
        sig = sign(self.private, text)
        token = self.auth.verify(text, sig)
        with self.assertRaises(ValueError):
            self.auth.verify(text, sig)
        self.assertTrue(self.auth.allowed(token, "demo"))
        self.assertFalse(self.auth.allowed(token, "other"))
        self.auth.sessions[token] = (0, self.key)
        self.assertFalse(self.auth.allowed(token, "demo"))
        await self.manager.authorize_browser("alice", key, "phone")
        text = self.auth.challenge(key)
        second = self.auth.verify(text, sign(other, text))
        self.assertTrue(self.auth.allowed(second, "demo"))
        await self.manager.revoke_browser("alice", key)
        self.assertFalse(self.auth.allowed(second, "demo"))

    def test_challenge_checks_expiry_and_ownership_before_cleanup(self):
        for key in (None, [], {}):
            with self.assertRaises(ValueError):
                self.auth.challenge(key)
        expired = self.auth.challenge(self.key)
        self.auth.pending[expired] = (0, self.key)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.auth.verify(expired, sign(self.private, expired))
        pending = self.auth.challenge(self.key)
        self.settings.revoke_browser("alice", self.key)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.auth.verify(pending, sign(self.private, pending))

    def test_owner_index_follows_only_committed_edits(self):
        _, key = browser()
        with self.assertRaisesRegex(ValueError, "already registered"):
            self.settings.save_user("alice", {"pc": key, "phone": key}, [])
        original = self.path.read_bytes()
        self.path.write_bytes(original + b"# manual edit")
        with self.assertRaisesRegex(ValueError, "changed on disk"):
            self.settings.save_user("alice", {"pc": key}, [])
        self.assertEqual(self.settings.owner(self.key), "alice")
        self.assertIsNone(self.settings.owner(key))
        self.path.write_bytes(original)
        self.settings.save_user("alice", {"pc": key}, ["other"])
        self.assertIsNone(self.settings.owner(self.key))
        self.assertEqual(self.settings.owner(key), "alice")
        self.settings.remove_user("alice")
        self.settings.save_user("ALICE", {"pc": key}, [])
        self.assertEqual(self.settings.owner(key), "ALICE")
        self.assertEqual(Settings(self.path).owner(key), "ALICE")

    def test_removing_app_preserves_other_ini_fields(self):
        text = ("[app:demo]\npath=demo\n[app:other]\npath=other\n"
                "[user:first]\n  APPS: demo, other\n  ; browser comment\n"
                f"  key_pc: {self.key}\n[user:second]\napps=demo\n"
                "[user:third]\napps = *\n")
        self.path.write_bytes(text.replace("\n", "\r\n").encode())
        settings = Settings(self.path)
        settings.remove("demo")
        self.assertIn(f"  ; browser comment\r\n  key_pc: {self.key}\r\n".encode(), settings.data)
        self.assertNotIn(b"\n", settings.data.replace(b"\r\n", b""))
        users = Settings(self.path).users
        self.assertEqual(users, settings.users)
        self.assertEqual([u["apps"] for u in users.values()], [["other"], [], ["*"]])

    async def test_independent_app_and_browser_changes(self):
        manager = self.manager
        await manager.save_user("sam", ["demo"], True)
        self.assertEqual(Settings(self.path).users["sam"], {"apps": ["demo"], "keys": {}})
        _, key = browser()
        _, other = browser()
        await asyncio.gather(manager.authorize_browser("sam", key),
                             manager.save_user("sam", ["other"], False))
        await manager.authorize_browser("sam", other)
        user = Settings(self.path).users["sam"]
        self.assertEqual(user["keys"], {"browser-1": key, "browser-2": other})
        self.assertEqual(user["apps"], ["other"])
        with self.assertRaisesRegex(ValueError, "already in use"):
            await manager.authorize_browser("sam", browser()[1], "browser-1")
        with self.assertRaisesRegex(ValueError, "already registered"):
            await manager.authorize_browser("alice", key)
        with self.assertRaises(ValueError):
            await manager.revoke_browser("sam", self.key)
        await manager.revoke_browser("sam", key)
        await manager.revoke_browser("sam", other)
        self.assertEqual(Settings(self.path).users["sam"], {"apps": ["other"], "keys": {}})
        self.assertIn("laptop", Settings(self.path).users["alice"]["keys"])

    async def test_all_apps_tracks_registration_and_can_be_restricted(self):
        await self.manager.save_user("alice", ["*"], False)
        self.assertIn("apps = *", self.path.read_text())
        self.assertEqual(Settings(self.path).users["alice"]["apps"], ["*"])
        for invalid in (["*", "demo"], ["*", "*"], ["unknown"], "*"):
            with self.subTest(apps=invalid), self.assertRaises(ValueError):
                await self.manager.save_user("alice", invalid, False)
        self.assertFalse(self.auth.allowed("missing-session", "demo"))
        challenge = self.auth.challenge(self.key)
        token = self.auth.verify(challenge, sign(self.private, challenge))
        for target in ("api", "auth", "missing", "*"):
            self.assertFalse(self.auth.allowed(token, target))
        await self.manager.save_user("fixed", ["demo", "other"], True)
        folder = self.path.parent / "new"
        folder.mkdir()
        (folder / "main.py").touch()
        await self.manager.register("new", str(folder))
        self.assertTrue(self.auth.allowed(token, "new"))
        self.assertNotIn("new", self.settings.apps_for("fixed"))
        async with self.remote_client() as client:
            headers = {"Cookie": "__Host-pyserver=" + token, "Origin": self.settings.origin}
            result = await client.get("/auth/apps", headers=headers)
            self.assertEqual((await result.json())["apps"], ["demo", "new", "other"])
            self.assertEqual((await client.post("/api/view_ini", headers=headers)).status, 403)
        await self.manager.unregister("new")
        self.assertFalse(self.auth.allowed(token, "new"))
        self.assertEqual(Settings(self.path).users["alice"]["apps"], ["*"])
        await self.manager.save_user("alice", ["demo"], False)
        self.assertFalse(self.auth.allowed(token, "other"))
        self.assertTrue(self.auth.allowed(token, "demo"))

    async def test_forget_revokes_only_authenticated_browser(self):
        async with self.remote_client() as client:
            headers = {"Origin": self.settings.origin}

            def session(private, key):
                challenge = self.auth.challenge(key)
                return self.auth.verify(challenge, sign(private, challenge))

            private, other = browser()
            await self.manager.authorize_browser("alice", other, "phone")
            token = session(self.private, self.key)
            second = session(self.private, self.key)
            phone = session(private, other)
            pending = self.auth.challenge(self.key)
            self.assertEqual((await client.post("/auth/forget", headers=headers)).status, 401)
            headers["Cookie"] = "__Host-pyserver=" + token
            self.assertEqual((await client.post("/auth/forget", headers=headers,
                                                json={"key": other})).status, 200)
            self.assertIsNone(self.auth.user(token))
            self.assertIsNone(self.auth.user(second))
            self.assertTrue(self.auth.allowed(phone, "demo"))
            self.assertNotIn(pending, self.auth.pending)
            self.assertEqual(Settings(self.path).users["alice"]["keys"], {"phone": other})
            self.assertEqual((await client.post("/auth/forget", headers=headers)).status, 401)
            headers["Cookie"] = "__Host-pyserver=" + phone
            original = self.path.read_bytes()
            self.path.write_bytes(original + b"# new edit")
            self.assertEqual((await client.post("/auth/forget", headers=headers)).status, 409)
            self.assertTrue(self.auth.allowed(phone, "demo"))
            self.path.write_bytes(original)
            self.assertEqual((await client.post("/auth/forget", headers=headers)).status, 200)
            self.assertEqual(Settings(self.path).users["alice"], {"keys": {}, "apps": ["demo"]})

    @patch("pyserver._gateway.CONNECTIONS_PER_POOL", 1)
    async def test_socket_cannot_block_http(self):
        async def updates(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive()
            return ws

        async def index(request):
            return web.Response(text="ready")

        app = web.Application()
        app.router.add_get("/ws", updates)
        app.router.add_get("/", index)
        site = web.Application()
        self.manager._configure(site)
        async with TestServer(app) as upstream, TestClient(TestServer(site)) as client:
            child = self.manager.apps["demo"]
            child.state, child.port, child.gateway_token = "running", upstream.port, "private"
            async with client.ws_connect("/demo/ws"):
                result = await asyncio.wait_for(client.get("/demo/"), 2)
                self.assertEqual(await result.text(), "ready")

    async def test_startup_diagnostics_are_local(self):
        site = web.Application()
        self.gateway.routes(site)
        child = self.manager.apps["demo"]
        challenge = self.auth.challenge(self.key)
        token = self.auth.verify(challenge, sign(self.private, challenge))
        headers = {"Cookie": "__Host-pyserver=" + token}
        async with TestClient(TestServer(site)) as local, self.remote_client() as remote:
            result = await local.get("/demo/")
            self.assertEqual(result.status, 503)
            self.assertIn(str(child.script), await result.text())
            result = await remote.get("/demo/", headers=headers)
            self.assertEqual(result.status, 503)
            self.assertNotIn(str(child.script), await result.text())
            with patch.object(self.manager, "control"):
                child.error = "Exit 17. Check the pyserver terminal for details."
                child.ready.set()
                self.assertIn("Exit 17", await (await local.get("/demo/")).text())
                self.assertNotIn("Exit 17", await (await remote.get("/demo/", headers=headers)).text())
                with patch.object(child.ready, "wait", side_effect=asyncio.TimeoutError):
                    result = await local.get("/demo/")
                    self.assertIn("folder dialog", await result.text())
                    result = await remote.get("/demo/", headers=headers)
                    self.assertNotIn("folder dialog", await result.text())

    async def test_permission_rechecked_after_start(self):
        challenge = self.auth.challenge(self.key)
        token = self.auth.verify(challenge, sign(self.private, challenge))
        site = self.gateway.remote_site(self.auth)
        child = self.manager.apps["demo"]

        async def start(name, action):
            await self.manager.save_user("alice", [], False)
            child.state = "running"
            child.ready.set()

        async with self.remote_client(site) as client:
            with patch.object(self.manager, "control", start):
                result = await client.get("/demo/", headers={"Cookie": "__Host-pyserver=" + token})
                self.assertEqual(result.status, 403)
                self.assertTrue(child.ready.is_set())

    async def test_proxy_only_listener(self):
        port = unused_port()
        self.path.write_text(f"[proxy]\nenabled = true\nport = {port}\norigin = https://apps.example\n")
        manager = Manager(Settings(self.path))
        site = web.Application()
        manager._configure(site)
        with patch("pyserver._gateway.web.TCPSite", wraps=web.TCPSite) as listen:
            async with TestServer(site), ClientSession() as client:
                listen.assert_called_once_with(ANY, "127.0.0.1", port, ssl_context=None)
                url = f"http://127.0.0.1:{port}"
                headers = {"Host": "apps.example"}
                self.assertEqual((await client.get(url + "/", headers=headers)).status, 200)
                self.assertEqual((await client.get(url + "/auth/apps", headers=headers)).status, 401)
                self.assertEqual((await client.get(url + "/")).status, 403)

    async def test_proxy_isolates_origins_and_shares_revocation(self):
        proxy_auth = self.gateway.proxy_auth
        site = self.gateway.remote_site(proxy_auth)
        async with self.remote_client() as direct, TestClient(TestServer(site)) as proxy:
            headers = {"Host": "apps.example", "Origin": self.settings.proxy_origin}
            direct_headers = {"Origin": self.settings.origin}
            spoof = {"Host": "localhost:8000", "X-Forwarded-Host": "apps.example",
                     "X-Forwarded-For": "127.0.0.1"}
            self.assertEqual((await proxy.get("/", headers=spoof)).status, 403)
            self.assertEqual((await proxy.get("/", headers=headers)).status, 200)
            for origin in (None, "http://apps.example", self.settings.origin):
                bad = {"Host": "apps.example"}
                if origin:
                    bad["Origin"] = origin
                res = await proxy.post("/auth/challenge", headers=bad, json={"key": self.key})
                self.assertEqual(res.status, 403)

            result = await proxy.post("/auth/challenge", headers=headers, json={"key": self.key})
            text = (await result.json())["challenge"]
            self.assertIn(self.settings.proxy_origin, text)
            payload = {"challenge": text, "signature": sign(self.private, text)}
            result = await direct.post("/auth/verify", headers=direct_headers, json=payload)
            self.assertEqual(result.status, 403)
            result = await proxy.post("/auth/verify", headers=headers, json=payload)
            cookie = result.cookies[proxy_auth.cookie]
            self.assertTrue(cookie["secure"] and cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Strict")
            challenge = self.auth.challenge(self.key)
            token = self.auth.verify(challenge, sign(self.private, challenge))
            for client, auth, other, hdr in ((proxy, proxy_auth, token, headers),
                                             (direct, self.auth, cookie.value, direct_headers)):
                res = await client.get("/auth/apps", headers={**hdr, "Cookie": auth.cookie + "=" + other})
                self.assertEqual(res.status, 401)

            headers["Cookie"] = proxy_auth.cookie + "=" + cookie.value
            result = await proxy.get("/auth/apps", headers=headers)
            self.assertEqual((await result.json())["apps"], ["demo"])
            for path in ("/api/edit_ini", "/api/users", "/api/view_ini", "/api/control", "/other/"):
                self.assertEqual((await proxy.post(path, headers=headers, json={})).status, 403)
            await self.manager.revoke_browser("alice", self.key)
            self.assertNotIn(token, self.auth.sessions)
            self.assertNotIn(cookie.value, proxy_auth.sessions)

    async def test_remote_policy_and_streaming(self):
        # A remote username has no effect on access to the manager.
        self.settings.remove_user("alice")
        self.settings.save_user("admin", {"laptop": self.key}, ["demo"])
        app = web.Application()
        child = self.manager.apps["demo"]
        child.gateway_token = "private"
        seen = []

        async def endpoint(request):
            seen.append(dict(request.headers))
            return web.Response(body=await request.read(), headers={"Set-Cookie": "untrusted=1"})

        async def stream(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_bytes(b"data")
            await ws.receive()
            return ws

        app.router.add_post("/api/echo", endpoint)
        app.router.add_get("/ws", stream)
        site = self.gateway.remote_site(self.auth)
        site.cleanup_ctx.append(self.gateway.lifecycle)
        async with TestServer(app) as upstream, self.remote_client(site) as client:
            child.state, child.port = "running", upstream.port
            headers = {"Origin": self.settings.origin}
            self.assertEqual((await client.get("/demo/")).status, 401)
            self.assertEqual((await client.post("/auth/challenge", json={"key": self.key})).status, 403)
            async with client.post("/auth/challenge", json={"key": self.key}, headers=headers) as result:
                text = (await result.json())["challenge"]
            payload = {"challenge": text, "signature": sign(self.private, text)}
            result = await client.post("/auth/verify", json=payload, headers=headers)
            self.assertEqual(result.status, 200)
            cookie = result.cookies["__Host-pyserver"]
            self.assertTrue(cookie["secure"] and cookie["httponly"])
            headers["Cookie"] = "__Host-pyserver=" + cookie.value
            self.assertEqual(self.auth.user(cookie.value), "admin")
            for path in ["/other/", "/api/view_ini", "/api/edit_ini", "/api/users", "/api/control"]:
                self.assertEqual((await client.post(path, headers=headers)).status, 403)
            result = await client.post("/demo/api/echo", data=b"test", headers=headers)
            self.assertEqual(await result.read(), b"test")
            self.assertNotIn("Set-Cookie", result.headers)
            self.assertNotIn("Cookie", seen[0])
            self.assertEqual(seen[0]["X-Pyserver-Child"], child.gateway_token)
            async with client.ws_connect("/demo/ws", headers=headers) as ws:
                self.assertEqual(await ws.receive_bytes(), b"data")
                revoke = asyncio.create_task(self.manager.remove_user("admin"))
                msg = await asyncio.wait_for(ws.receive(), 3)
                self.assertEqual(msg.type, WSMsgType.CLOSE)
                await revoke
            self.assertEqual((await client.get("/demo/", headers=headers)).status, 401)
