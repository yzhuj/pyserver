"""Route all listeners to the same private children. Only the local site registers admin APIs."""
import asyncio
from contextlib import AsyncExitStack, suppress
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector, WSMsgType, web
from yarl import URL

from ._auth import BrowserAuth
from .server import _headers, _stream_updates, _update_socket

ROOT = Path(__file__).with_name("dashboard")
AUTH = web.AppKey("browser_auth", BrowserAuth)
CONNECTIONS_PER_POOL = 100
APP_PATH = "/{name:[a-z0-9][a-z0-9_-]*}"
REMOTE_TOKEN = web.RequestKey("remote_token", str)
REQUEST_HEADERS = ("Content-Type", "Range", "If-Range", "Accept")
RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges",
                    "Content-Disposition", "Content-Encoding", "ETag", "Last-Modified")


def _https_bind_address(origin):
    # Local testing still uses the remote authentication policy.
    host = URL(origin).raw_host
    return "127.0.0.1" if host in ("localhost", "127.0.0.1") else "0.0.0.0"


def _upstream_client():
    return ClientSession(connector=TCPConnector(limit=CONNECTIONS_PER_POOL),
                         cookie_jar=DummyCookieJar(), auto_decompress=False,
                         timeout=ClientTimeout(total=None, connect=5))


class Gateway:
    def __init__(self, manager):
        self.manager = manager
        self.settings = manager.settings
        self.auth = BrowserAuth(self.settings, self.settings.origin, "__Host-pyserver")
        self.proxy_auth = BrowserAuth(self.settings, self.settings.proxy_origin, "__Host-pyserver-proxy")
        self.live = {}  # Remote transfers, including sockets, indexed by request task.
        self.sockets = set()

    def network_info(self):
        """Local dashboard snapshot. Show configured addresses even when disabled."""
        cfg = self.settings
        return {
            "admin": dict(host="127.0.0.1", port=cfg.port, enabled=True),
            "remote": dict(host=_https_bind_address(cfg.origin), port=cfg.remote_port,
                           enabled=cfg.remote, origin=cfg.origin),
            "proxy": dict(host="127.0.0.1", port=cfg.proxy_port,
                          enabled=cfg.proxy, origin=cfg.proxy_origin),
        }

    def routes(self, site):
        site.router.add_get(APP_PATH, self.redirect)
        site.router.add_route("*", APP_PATH + "/{tail:.*}", self.proxy)

    async def lifecycle(self, site):
        # A long-lived socket holds a connector slot until the tab disconnects.
        async with AsyncExitStack() as stack:
            self.http = await stack.enter_async_context(_upstream_client())
            self.ws_client = await stack.enter_async_context(_upstream_client())

            async def listen(auth, address, port, tls=None):
                runner = web.AppRunner(self.remote_site(auth), shutdown_timeout=3)
                await runner.setup()
                stack.push_async_callback(runner.cleanup)
                await web.TCPSite(runner, address, port, ssl_context=tls).start()

            if self.settings.remote:
                await listen(self.auth, _https_bind_address(self.auth.origin),
                             self.settings.remote_port, self.settings.tls)
                print(f"Remote dashboard  {self.auth.origin}/", flush=True)
            if self.settings.proxy:
                # Only the local connector speaks HTTP here. Browsers use HTTPS.
                await listen(self.proxy_auth, "127.0.0.1", self.settings.proxy_port)
                print(f"Proxy dashboard   {self.proxy_auth.origin}/  "
                      f"(target http://127.0.0.1:{self.settings.proxy_port})", flush=True)
            monitor = None
            if self.settings.remote or self.settings.proxy:
                monitor = asyncio.create_task(self._monitor())
            try:
                yield
            finally:
                if monitor:
                    monitor.cancel()
                    with suppress(asyncio.CancelledError):
                        await monitor

    async def shutdown(self, site):
        await asyncio.gather(*(ws.close(code=1001) for ws in tuple(self.sockets)))

    async def _monitor(self):
        while True:
            await asyncio.sleep(1)
            await self.revoke()

    async def revoke(self):
        self.auth.purge()
        self.proxy_auth.purge()
        closing = []
        for task, (auth, token, name, socket) in self.live.items():
            if not auth.allowed(token, name):
                if socket is None:
                    task.cancel()
                else:
                    closing.append(socket.close(code=4001, message=b"Access expired"))
        if closing:
            await asyncio.gather(*closing)

    def remote_site(self, auth):
        site = web.Application(middlewares=[self.authorize], client_max_size=4096)
        site[AUTH] = auth
        site.on_response_prepare.append(_headers)
        site.router.add_get("/", self.page)
        site.router.add_get("/_access.js", self.page)
        site.router.add_get("/_access.css", self.page)
        site.router.add_get("/_identity.js", self.page)
        site.router.add_post("/auth/{action:challenge|verify|forget}", self.login)
        site.router.add_get("/auth/apps", self.list_apps)
        self.routes(site)
        return site

    @web.middleware
    async def authorize(self, request, handler):
        # Only configured origins are trusted. Forwarded headers never select a role.
        auth = request.app[AUTH]
        origin = auth.origin
        supplied = request.headers.get("Origin")
        requires_origin = request.method != "GET" or "Upgrade" in request.headers
        if ("https://" + request.host != origin or supplied not in (None, origin)
                or (requires_origin and supplied is None)):
            raise web.HTTPForbidden()
        request[REMOTE_TOKEN] = request.cookies.get(auth.cookie, "")
        return await handler(request)

    async def page(self, request):
        return web.FileResponse(ROOT / {"/_identity.js": "identity.js", "/_access.js": "access.js",
                                        "/_access.css": "style.css"}.get(request.path, "access.html"))

    async def login(self, request):
        auth = request.app[AUTH]
        action = request.match_info["action"]
        if action == "forget":
            # A remote request can revoke only the key bound to its own live session.
            token = request[REMOTE_TOKEN]
            name = auth.user(token)
            if not name:
                raise web.HTTPUnauthorized()
            _, key = auth.sessions[token]
            try:
                await self.manager.revoke_browser(name, key)
            except ValueError:
                return web.json_response({"error": "Could not revoke this browser."}, status=409)
            response = web.json_response(True)
            response.set_cookie(auth.cookie, "", max_age=0, secure=True, httponly=True, samesite="Strict")
            return response
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
            if action == "challenge":
                return web.json_response({"challenge": auth.challenge(body.get("key"))})
            token = auth.verify(body.get("challenge"), body.get("signature"))
        except ValueError:
            return web.json_response({"error": "Browser is not authorized."}, status=403)
        auth.sessions.pop(request[REMOTE_TOKEN], None)
        response = web.json_response(True)
        response.set_cookie(auth.cookie, token, secure=True, httponly=True, samesite="Strict",
                            max_age=self.settings.lifetime)
        return response

    async def list_apps(self, request):
        name = request.app[AUTH].user(request[REMOTE_TOKEN])
        if not name:
            raise web.HTTPUnauthorized()
        return web.json_response(dict(name=name, apps=sorted(self.settings.apps_for(name))))

    async def redirect(self, request):
        raise web.HTTPFound(location=request.rel_url.with_path("/" + request.match_info["name"] + "/")
                            .with_query(request.query))

    async def proxy(self, request):
        name, tail = request.match_info["name"], request.match_info["tail"]
        auth = request.app.get(AUTH)
        if auth is not None:
            token = request[REMOTE_TOKEN]
            user = auth.user(token)
            if not user:
                if request.method == "GET" and request.headers.get("Sec-Fetch-Dest") == "document":
                    return await self.page(request)
                raise web.HTTPUnauthorized(headers={"X-Session": "expired"})
            if name not in self.settings.apps_for(user):
                raise web.HTTPForbidden()
        if request.method not in ("GET", "HEAD", "POST"):
            raise web.HTTPMethodNotAllowed(request.method, ["GET", "HEAD", "POST"])
        app = self.manager.apps.get(name)
        if not app or any(p in (".", "..") for p in tail.split("/")) or "\\" in tail:
            raise web.HTTPNotFound()
        task = asyncio.current_task()
        try:
            if app.state != "running":
                await self._ensure_running(request, app)
                # The app may have taken seconds to start. Recheck access after the wait.
                if auth is not None and not auth.allowed(token, name):
                    raise web.HTTPForbidden()
            if auth is not None:
                self.live[task] = (auth, token, name, None)
            target = URL.build(scheme="http", host="127.0.0.1", port=app.port, path="/" + tail)
            target = target.with_query(request.query)
            headers = {"X-Pyserver-Child": app.gateway_token}
            if "Upgrade" in request.headers:
                if tail != "ws":
                    raise web.HTTPForbidden()
                return await self._forward_socket(request, target, headers)
            return await self._forward_http(request, target, headers)
        except asyncio.TimeoutError as exc:
            raise web.HTTPServiceUnavailable(text="Application connection timed out.") from exc
        except ClientError as exc:
            raise web.HTTPBadGateway(text="Application connection closed.") from exc
        finally:
            self.live.pop(task, None)

    async def _ensure_running(self, request, app):
        if request.method != "GET" or "Upgrade" in request.headers:
            raise web.HTTPServiceUnavailable(text="Open the app from the dashboard first.")
        try:
            await self.manager.control(app.name, "start")
            await asyncio.wait_for(app.ready.wait(), 30)
        except ValueError as exc:
            # Only the local dashboard may report server paths or launch errors.
            message = "App could not start. Contact the server administrator."
            if AUTH not in request.app:
                message = f"Cannot start /{app.name}. {exc}"
            raise web.HTTPServiceUnavailable(text=message) from exc
        except asyncio.TimeoutError as exc:
            message = "App is still starting. Refresh to try again."
            if AUTH not in request.app:
                message = (f"/{app.name} is still starting after 30 seconds. Check for a folder "
                           "dialog or a message in the pyserver terminal, then refresh.")
            raise web.HTTPServiceUnavailable(text=message) from exc
        if app.state != "running" or self.manager.apps.get(app.name) is not app:
            message = "App stopped. Check the dashboard."
            if AUTH not in request.app and app.error:
                message = f"Cannot start /{app.name}. {app.error}"
            raise web.HTTPServiceUnavailable(text=message)

    async def _forward_http(self, request, target, headers):
        headers.update({key: request.headers[key] for key in REQUEST_HEADERS if key in request.headers})
        body = request.content if request.can_read_body else None
        async with self.http.request(request.method, target, headers=headers, data=body,
                                     allow_redirects=False, skip_auto_headers={"Accept-Encoding"}) as src:
            response = web.StreamResponse(status=src.status, headers={
                key: src.headers[key] for key in RESPONSE_HEADERS if key in src.headers})
            await response.prepare(request)
            async for chunk in src.content.iter_chunked(128 * 1024):
                await response.write(chunk)
            return response

    async def _forward_socket(self, request, target, headers):
        ws = _update_socket()
        protocol = ws.can_prepare(request).protocol
        protocols = (protocol,) if protocol else ()
        async with self.ws_client.ws_connect(target, headers=headers, protocols=protocols,
                                             max_msg_size=0) as source:
            if source.protocol != protocol:
                raise web.HTTPBadGateway(text="Incompatible WebSocket protocol.")
            await ws.prepare(request)
            self.sockets.add(ws)
            if AUTH in request.app:
                self.live[asyncio.current_task()] = (
                    request.app[AUTH], request[REMOTE_TOKEN], request.match_info["name"], ws)

            try:
                await _stream_updates(ws, self._relay_messages, source, forward=True)
            finally:
                self.sockets.discard(ws)
            return ws

    @staticmethod
    async def _relay_messages(ws, source):
        async for msg in source:
            if msg.type == WSMsgType.BINARY:
                await ws.send_bytes(msg.data)
            elif msg.type == WSMsgType.TEXT:
                await ws.send_str(msg.data)
