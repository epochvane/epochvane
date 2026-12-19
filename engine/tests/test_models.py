import httpx
import pytest

from epochvane.config import EnvSecretResolver
from epochvane.models import GatewayError, ModelProxy
from epochvane.resources.models import ModelProviderSpec

KEY = "sk-real-upstream-key-123456"
PROVIDER = ModelProviderSpec(
    type="OpenAICompatible",
    endpoint="https://llm.example:4000/v1",
    credentials={"secretRef": {"name": "model-credentials", "key": "api-key"}},
)


class Upstream:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = lambda: httpx.Response(200, json={"ok": True})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply()


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def proxy(upstream) -> ModelProxy:
    secrets = EnvSecretResolver({"MODEL_CREDENTIALS_API_KEY": KEY})
    return ModelProxy(secrets, "http://proxy:8788", transport=httpx.MockTransport(upstream))


@pytest.fixture
async def client(proxy):
    transport = httpx.ASGITransport(app=proxy.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://proxy:8788") as client:
        yield client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_lease_hands_out_the_proxy_url_and_an_opaque_token(proxy):
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        assert lease.base_url == "http://proxy:8788/v1"
        assert lease.token.startswith("epv_")
        assert KEY not in lease.token
        assert lease.token not in repr(lease)


async def test_forwarding_replaces_inbound_auth_with_the_real_key(proxy, client, upstream):
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        headers = {
            **bearer(lease.token),
            "x-api-key": "sandbox-guess",
            "cookie": "a=b",
            "host": "evil.example",
        }
        response = await client.post(
            "/v1/chat/completions?stream=false", json={"model": "m"}, headers=headers
        )

    assert response.status_code == 200
    (sent,) = upstream.requests
    assert str(sent.url) == "https://llm.example:4000/v1/chat/completions?stream=false"
    assert sent.headers.get_list("authorization") == [f"Bearer {KEY}"]
    assert "x-api-key" not in sent.headers
    assert "cookie" not in sent.headers
    assert sent.headers["host"] == "llm.example:4000"
    assert sent.content == b'{"model":"m"}'


async def test_unknown_missing_and_revoked_tokens_are_rejected(proxy, client, upstream):
    assert (await client.get("/v1/models")).status_code == 401
    assert (await client.get("/v1/models", headers=bearer("epv_forged"))).status_code == 401

    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        assert (await client.get("/v1/models", headers=bearer(lease.token))).status_code == 200
    assert (await client.get("/v1/models", headers=bearer(lease.token))).status_code == 401

    with pytest.raises(RuntimeError):
        async with proxy.lease("run-1", "gateway", PROVIDER) as failed:
            raise RuntimeError("agent crashed")
    assert (await client.get("/v1/models", headers=bearer(failed.token))).status_code == 401
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("path", ["/v2/models", "/v1", "/admin", "/v1/%2e%2e/admin"])
async def test_paths_outside_the_endpoint_are_rejected(proxy, client, upstream, path):
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        response = await client.get(path, headers=bearer(lease.token))
    assert response.status_code == 404
    assert upstream.requests == []


async def test_redirects_are_not_followed(proxy, client, upstream):
    upstream.reply = lambda: httpx.Response(302, headers={"location": "https://evil.example/v1/x"})
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        response = await client.get("/v1/models", headers=bearer(lease.token))
    assert response.status_code == 502
    assert "evil.example" not in response.text
    assert len(upstream.requests) == 1


async def test_event_streams_pass_through(proxy, client, upstream):
    chunks = [b"data: one\n\n", b"data: two\n\n", b"data: [DONE]\n\n"]

    async def stream():
        for chunk in chunks:
            yield chunk

    upstream.reply = lambda: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=stream()
    )
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        request = client.stream(
            "POST", "/v1/chat/completions", headers=bearer(lease.token), json={"stream": True}
        )
        async with request as response:
            body = b"".join([chunk async for chunk in response.aiter_raw()])
    assert response.headers["content-type"].startswith("text/event-stream")
    assert body == b"".join(chunks)


async def test_streamed_bytes_are_recorded_as_lease_traffic(proxy, client, upstream):
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        assert lease.traffic.last is None
        await client.get("/v1/models", headers=bearer(lease.token))
        assert lease.traffic.last is not None
        assert lease.traffic.in_flight == 0


async def test_upstream_error_bodies_are_scrubbed(proxy, client, upstream):
    async with proxy.lease("run-1", "gateway", PROVIDER) as lease:
        upstream.reply = lambda: httpx.Response(
            401,
            json={
                "error": f"invalid key {KEY} for token {lease.token}",
                "detail": "Authorization: Bearer abc.def-ghi",
                "api_key": "something",
            },
        )
        response = await client.get("/v1/models", headers=bearer(lease.token))
    assert response.status_code == 401
    for leaked in (KEY, lease.token, "abc.def-ghi", "something"):
        assert leaked not in response.text
    assert "[redacted]" in response.text


async def test_unreachable_upstream_is_a_bad_gateway(upstream):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    proxy = ModelProxy(EnvSecretResolver({}), "http://proxy", transport=httpx.MockTransport(refuse))
    transport = httpx.ASGITransport(app=proxy.app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://proxy") as client,
        proxy.lease("run-1", "gateway", PROVIDER) as lease,
    ):
        response = await client.get("/v1/models", headers=bearer(lease.token))
    assert response.status_code == 502


async def test_endpoints_need_a_path_to_scope_the_allowlist(proxy):
    bare = PROVIDER.model_copy(update={"endpoint": "https://llm.example"})
    with pytest.raises(GatewayError):
        async with proxy.lease("run-1", "gateway", bare):
            pass
