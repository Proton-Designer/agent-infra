import httpx

from hub.app import create_app
from hub.config import Settings


async def test_healthz() -> None:
    app = create_app(Settings(db_path=":memory:"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_default_bind_is_loopback() -> None:
    assert Settings().host == "127.0.0.1"
    assert Settings().port == 8700
