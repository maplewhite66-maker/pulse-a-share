"""Bound public requests and enforce host/origin rules behind Railway TLS."""
import asyncio
import os
import time
from collections import OrderedDict, deque
from urllib.parse import parse_qs

from starlette.responses import PlainTextResponse

from backend.local_access import BODY_LIMIT, SYNC_LIMIT, WS_CLIENT_LIMIT


class CloudAccess:
    def __init__(self, app):
        self.app = app
        self.hosts = {h.strip().lower() for h in os.getenv("PULSE_ALLOWED_HOSTS", "").split(",") if h.strip()}
        for env_key in ("RAILWAY_PUBLIC_DOMAIN", "RAILWAY_PRIVATE_DOMAIN"):
            value = (os.getenv(env_key) or "").strip().lower()
            if value:
                self.hosts.add(value)
        self.websockets = 0
        self.rates = OrderedDict()

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = scope["headers"]
        hosts = [v.decode("latin1").lower() for k, v in headers if k == b"host"]
        origins = [v.decode("latin1") for k, v in headers if k == b"origin"]
        host = hosts[0] if len(hosts) == 1 else ""
        path = scope["path"]
        normalized_path = path.rstrip("/")
        protected = kind == "websocket" or normalized_path == "/api" or path.startswith(("/api/", "/ws/"))
        query = parse_qs(scope.get("query_string", b"").decode("ascii", "replace"))
        demo = any(value.lower() == "demo" for value in query.get("mode", []))
        allowed_host = host in self.hosts
        # Railway probes do not promise a public Host header. This route reveals no state.
        probe = path == "/healthz" and kind == "http"
        allowed_origin = not origins or origins == [f"https://{host}"]
        fetch_site = {v for k, v in headers if k == b"sec-fetch-site"}
        allowed = (allowed_host or probe) and (not protected or allowed_origin and fetch_site <= {b"same-origin", b"none"})
        if demo or normalized_path in {"/docs", "/openapi.json"}:
            allowed = False
        # Cloud execution does not grant access to the account through public routes.
        if normalized_path == "/api/paper" or path.startswith("/api/paper/"):
            if kind == "http":
                return await PlainTextResponse(
                    "公网不提供模拟账户明细", 403,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
                )(scope, receive, send)
            allowed = False
        if not allowed:
            if kind == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await PlainTextResponse(
                "Host, origin or data mode is not allowed.", 403,
                headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
            )(scope, receive, send)
        if kind == "websocket":
            if self.websockets >= WS_CLIENT_LIMIT:
                return await send({"type": "websocket.close", "code": 1013})
            self.websockets += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                self.websockets -= 1
        if protected:
            # One shared ceiling also bounds spoofed X-Forwarded-For values.
            # Check all buckets before recording so a rate-limited peer cannot drain the global budget.
            current = time.monotonic()
            peer = scope.get("client", ("unknown",))[0]
            buckets = []
            for key, maximum in (("all", 900), (peer, 240)):
                queue = self.rates.setdefault(key, deque())
                while queue and queue[0] <= current - 60:
                    queue.popleft()
                if len(queue) >= maximum:
                    self.rates.move_to_end(key)
                    return await PlainTextResponse(
                        "Too many requests", 429,
                        headers={"Retry-After": "60", "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
                    )(scope, receive, send)
                buckets.append((key, queue))
            for key, queue in buckets:
                queue.append(current)
                self.rates.move_to_end(key)
            while len(self.rates) > 2000:
                self.rates.popitem(last=False)

        immutable_asset = path.startswith("/assets/") and scope["method"] in {"GET", "HEAD"}

        async def secured_send(message):
            if message["type"] == "http.response.start":
                status = message.get("status", 200)
                if protected:
                    cache_control = b"no-store"
                elif immutable_asset and status == 200:
                    cache_control = b"public, max-age=31536000, immutable"
                else:
                    cache_control = b"no-cache"
                message["headers"] += [
                    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"cross-origin-resource-policy", b"same-origin"),
                    (b"strict-transport-security", b"max-age=31536000"),
                    (b"content-security-policy", ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                     "img-src 'self' data: blob:; font-src 'self'; connect-src 'self' wss://" + host +
                     "; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; upgrade-insecure-requests").encode("ascii")),
                    (b"cache-control", cache_control)]
            await send(message)

        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            if scope["method"] != "POST" or normalized_path not in {"/api/stocks/screen", "/api/user/sync"}:
                return await PlainTextResponse("Method not allowed", 405)(scope, receive, secured_send)
            body = bytearray()
            try:
                async with asyncio.timeout(5):
                    while True:
                        part = await receive()
                        if part["type"] == "http.disconnect":
                            return
                        chunk = part.get("body", b"")
                        if len(body) + len(chunk) > (SYNC_LIMIT if normalized_path == "/api/user/sync" else BODY_LIMIT):
                            return await PlainTextResponse("Request body too large", 413)(scope, receive, secured_send)
                        body.extend(chunk)
                        if not part.get("more_body"):
                            break
            except TimeoutError:
                return await PlainTextResponse("Request timeout", 408)(scope, receive, secured_send)
            delivered = False

            async def buffered():
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await self.app(scope, buffered, secured_send)
        return await self.app(scope, receive, secured_send)
