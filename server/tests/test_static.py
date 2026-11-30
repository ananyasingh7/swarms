# ABOUTME: Static dashboard transfer tests: ETag revalidation to 304, cache lifetimes per asset kind,
# ABOUTME: and gzip on the real app (large responses compressed, small and SSE responses left alone).
import gzip

import httpx
import pytest

from swarm.config import Settings
from swarm.main import create_app

LARGE_JS = b"console.log('swarm');\n" * 400  # about 9 KB, well above the 500-byte gzip threshold
PAGE = b"<!doctype html><html><body>dashboard</body></html>"
SMALL_ASSET = b"<svg/>"


@pytest.fixture
def web_dist(tmp_path):
    dist = tmp_path / "out"
    (dist / "_next" / "static" / "chunks").mkdir(parents=True)
    (dist / "fonts").mkdir()
    (dist / "icons").mkdir()
    (dist / "index.html").write_bytes(PAGE)
    (dist / "_next" / "static" / "chunks" / "main.js").write_bytes(LARGE_JS)
    (dist / "fonts" / "Geist.ttf").write_bytes(b"\x00\x01" * 4000)
    (dist / "icons" / "tiny.svg").write_bytes(SMALL_ASSET)
    (dist / "halftone-sunset.png").write_bytes(b"\x89PNG" + b"\x00" * 4000)
    return dist


@pytest.fixture
async def client(web_dist):
    app = create_app(Settings(web_dist=web_dist))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        yield http


async def test_revalidating_with_a_matching_etag_returns_304_without_a_body(client):
    first = await client.get("/fonts/Geist.ttf")
    assert first.status_code == 200
    etag = first.headers["etag"]

    second = await client.get("/fonts/Geist.ttf", headers={"If-None-Match": etag})

    assert second.status_code == 304
    assert second.content == b""
    assert second.headers["etag"] == etag


async def test_stale_or_wildcard_etags_still_get_the_full_body(client):
    first = await client.get("/halftone-sunset.png")
    etag = first.headers["etag"]

    stale = await client.get("/halftone-sunset.png", headers={"If-None-Match": '"not-this-one"'})
    assert stale.status_code == 200
    assert stale.content == first.content

    wildcard = await client.get("/halftone-sunset.png", headers={"If-None-Match": "*"})
    assert wildcard.status_code == 304

    listed = await client.get("/halftone-sunset.png", headers={"If-None-Match": f'"other", {etag}'})
    assert listed.status_code == 304


async def test_pages_revalidate_with_304_too(client):
    first = await client.get("/")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-cache"

    again = await client.get("/", headers={"If-None-Match": first.headers["etag"]})

    assert again.status_code == 304


async def test_cache_lifetimes_per_asset_kind(client):
    chunk = await client.get("/_next/static/chunks/main.js")
    font = await client.get("/fonts/Geist.ttf")
    icon = await client.get("/icons/tiny.svg")
    image = await client.get("/halftone-sunset.png")
    page = await client.get("/")

    assert chunk.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert font.headers["cache-control"] == "public, max-age=86400, must-revalidate"
    assert icon.headers["cache-control"] == "public, max-age=86400, must-revalidate"
    assert image.headers["cache-control"] == "public, max-age=86400, must-revalidate"
    assert page.headers["cache-control"] == "no-cache"


async def test_etags_are_weak_because_gzip_changes_the_wire_bytes(client):
    response = await client.get("/fonts/Geist.ttf")

    assert response.headers["etag"].startswith('W/"')


async def test_large_static_responses_are_gzipped(client):
    response = await client.get("/_next/static/chunks/main.js", headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in response.headers["vary"].lower()
    assert response.content == LARGE_JS


async def test_gzip_bytes_on_the_wire_are_smaller_than_the_file(client):
    async with client.stream(
        "GET", "/_next/static/chunks/main.js", headers={"Accept-Encoding": "gzip"}
    ) as response:
        wire = b"".join([chunk async for chunk in response.aiter_raw()])

    assert gzip.decompress(wire) == LARGE_JS
    assert len(wire) < len(LARGE_JS) / 5


async def test_small_json_responses_are_sent_uncompressed(client):
    response = await client.get("/health", headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.json() == {"ok": True}


async def test_304_responses_are_not_gzipped(client):
    first = await client.get("/_next/static/chunks/main.js")

    revalidated = await client.get(
        "/_next/static/chunks/main.js",
        headers={"Accept-Encoding": "gzip", "If-None-Match": first.headers["etag"]},
    )

    assert revalidated.status_code == 304
    assert "content-encoding" not in revalidated.headers
