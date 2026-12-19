import re
import secrets
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from epochvane.config import SecretResolver
from epochvane.resources.models import ModelProviderSpec

from .gateway import ModelLease, Traffic

REDACTED = "[redacted]"
_STRIPPED_REQUEST = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "cookie",
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_STRIPPED_RESPONSE = {
    "content-length",
    "content-encoding",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "set-cookie",
}
_CREDENTIAL_SHAPES = re.compile(
    r"(?i)(bearer\s+)[^\s\"',]+"
    r"|\bsk-[A-Za-z0-9_\-]{8,}"
    r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|(\"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|secret)\"\s*:\s*\")[^\"]*"
)
_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


class GatewayError(ValueError):
    pass


@dataclass(frozen=True)
class _Grant:
    run: str
    provider_name: str
    provider: ModelProviderSpec
    origin: str
    prefix: str
    traffic: Traffic

    def allows(self, path: str) -> bool:
        segments = path.split("/")
        return path.startswith(self.prefix) and not {".", ".."} & set(segments)


class ModelProxy:
    def __init__(
        self,
        secrets: SecretResolver,
        public_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secrets = secrets
        self._public_url = public_url.rstrip("/")
        self._grants: dict[str, _Grant] = {}
        self._http = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=httpx.Timeout(600, connect=10),
        )
        self.app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        self.app.add_api_route("/{path:path}", self._forward, methods=_METHODS)

    @asynccontextmanager
    async def lease(
        self, run: str, provider_name: str, provider: ModelProviderSpec
    ) -> AsyncIterator[ModelLease]:
        endpoint = urlsplit(provider.endpoint)
        base = endpoint.path.rstrip("/")
        if not endpoint.scheme or not endpoint.netloc or not base:
            raise GatewayError(f"model endpoint needs a scheme, host and path: {provider_name}")
        token = f"epv_{secrets.token_urlsafe(32)}"
        origin = f"{endpoint.scheme}://{endpoint.netloc}"
        traffic = Traffic()
        self._grants[token] = _Grant(run, provider_name, provider, origin, f"{base}/", traffic)
        try:
            yield ModelLease(base_url=f"{self._public_url}{base}", token=token, traffic=traffic)
        finally:
            self._grants.pop(token, None)

    async def serve(self, host: str, port: int) -> None:
        config = uvicorn.Config(
            self.app, host=host, port=port, access_log=False, log_level="warning"
        )
        await uvicorn.Server(config).serve()

    async def _forward(self, request: Request) -> Response:
        token = _bearer(request.headers.get("authorization", ""))
        grant = self._grants.get(token) if token else None
        if grant is None:
            return JSONResponse({"error": "unknown or revoked token"}, status_code=401)
        path = request.url.path
        if not grant.allows(path):
            return JSONResponse({"error": "path not allowed"}, status_code=404)
        outbound = self._http.build_request(
            request.method,
            f"{grant.origin}{path}",
            params=request.url.query or None,
            headers=self._headers(request, grant),
            content=await request.body(),
        )
        grant.traffic.opened()
        try:
            upstream = await self._http.send(outbound, stream=True)
        except httpx.HTTPError:
            grant.traffic.closed()
            return JSONResponse({"error": "upstream unreachable"}, status_code=502)
        if upstream.is_redirect:
            await upstream.aclose()
            grant.traffic.closed()
            return JSONResponse({"error": "upstream redirect refused"}, status_code=502)
        headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in _STRIPPED_RESPONSE
        }
        if upstream.status_code >= 400:
            body = await upstream.aread()
            await upstream.aclose()
            grant.traffic.closed()
            scrubbed = self._scrub(body.decode(errors="replace"), grant, token)
            return Response(scrubbed, status_code=upstream.status_code, headers=headers)
        return StreamingResponse(
            _observed(upstream.aiter_bytes(), grant.traffic),
            status_code=upstream.status_code,
            headers=headers,
            background=BackgroundTask(upstream.aclose),
        )

    def _headers(self, request: Request, grant: _Grant) -> dict[str, str]:
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in _STRIPPED_REQUEST
        }
        key = self._key(grant)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _key(self, grant: _Grant) -> str | None:
        credentials = grant.provider.credentials
        return self._secrets.resolve(credentials.secret_ref) if credentials else None

    def _scrub(self, text: str, grant: _Grant, token: str) -> str:
        for secret in filter(None, (self._key(grant), token)):
            text = text.replace(secret, REDACTED)
        return _CREDENTIAL_SHAPES.sub(lambda m: f"{m.group(1) or m.group(2) or ''}{REDACTED}", text)


async def _observed(chunks: AsyncIterable[bytes], traffic: Traffic) -> AsyncIterator[bytes]:
    try:
        async for chunk in chunks:
            traffic.touch()
            yield chunk
    finally:
        traffic.closed()


def _bearer(value: str) -> str | None:
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None
