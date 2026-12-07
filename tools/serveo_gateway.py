"""Loopback-only reverse proxy normalizing HTTPS metadata for the Serveo game entrance."""

import collections.abc
import contextlib
import re

import httpx
import starlette.applications
import starlette.requests
import starlette.responses
import starlette.routing

UPSTREAM = "http://127.0.0.1:51376"
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


@contextlib.asynccontextmanager
async def lifespan(app: starlette.applications.Starlette) -> collections.abc.AsyncIterator[None]:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(90, connect=5),
        trust_env=False,
        limits=httpx.Limits(max_connections=60, max_keepalive_connections=20),
    ) as client:
        app.state.client = client
        yield


async def forward(request: starlette.requests.Request) -> starlette.responses.Response:
    # The target origin is fixed; this cannot be used as an arbitrary forward proxy.
    host = request.headers.get("host", "").split(":", 1)[0].lower()
    if not re.fullmatch(r"[a-z0-9-]+\.(?:serveousercontent\.com|serveo\.net)", host) or host != getattr(
        request.app.state, "public_host", None
    ):
        return starlette.responses.PlainTextResponse("Invalid entrance host", status_code=400)
    extra_hop = {item.strip().lower() for item in request.headers.get("connection", "").split(",")}
    remove = (
        HOP
        | extra_hop
        | {
            "host",
            "forwarded",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-forwarded-for",
            "x-forwarded-prefix",
            "content-length",
        }
    )
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in remove]
    headers.extend([("host", host), ("x-forwarded-proto", "https")])
    target = UPSTREAM + request.url.path
    if request.url.query:
        target += "?" + request.url.query
    # Forward the original bytes; do not parse or log credentials or game requests.
    body = await request.body()
    outgoing = request.app.state.client.build_request(request.method, target, headers=headers, content=body)
    try:
        response = await request.app.state.client.send(outgoing, stream=True)
    except httpx.HTTPError:
        return starlette.responses.PlainTextResponse("Test server upstream unavailable", status_code=502)

    async def content() -> collections.abc.AsyncIterator[bytes]:
        try:
            async for part in response.aiter_raw():
                yield part
        finally:
            await response.aclose()

    result = starlette.responses.StreamingResponse(content(), status_code=response.status_code)
    excluded = HOP | {item.strip().lower() for item in response.headers.get("connection", "").split(",")}
    # ASGI response header names must be lowercase; values and duplicates stay intact.
    result.raw_headers = [(k.lower(), v) for k, v in response.headers.raw if k.decode("ascii").lower() not in excluded]
    return result


app = starlette.applications.Starlette(
    routes=[
        starlette.routing.Route(
            "/{path:path}", forward, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
        )
    ],
    lifespan=lifespan,
)
