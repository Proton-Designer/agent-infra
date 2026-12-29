"""A stand-in for brain-mcp behind the public endpoint. It asks the hub about each token as the real one does (POST /v1/auth/introspect with
an identity of its own), so 200 proves that the token arrived, is active and was made for the Brain's address. No test needs the real one."""

from __future__ import annotations

from typing import Any

import httpx

from hub.agents import service as agents


async def fake_brain(app: Any, origin: str) -> tuple[httpx.AsyncClient, list[str]]:
    """(the client to give create_public_app, the agents whose calls it took)."""
    svc = await agents.create_permanent(
        app.state.db,
        None,
        id="brain-svc",
        kind="sdk_worker",
        tier="local",
        scopes=["auth:introspect"],  # fmt: skip
    )
    hub = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://hub")
    took: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked = {
            "token": request.headers.get("authorization", "").removeprefix("Bearer "),
            "resource": request.headers.get("x-hub-resource", f"{origin}/brain/mcp"),
        }
        r = await hub.post("/v1/auth/introspect", json=asked, headers={"Authorization": f"Bearer {svc.token}"})  # fmt: skip
        if not r.json().get("active"):
            return httpx.Response(401, stream=httpx.ByteStream(b'{"error":"invalid_token"}'))
        took.append(r.json()["agent_id"])
        return httpx.Response(200, stream=httpx.ByteStream(b'{"jsonrpc":"2.0","id":1,"result":{}}'))

    return httpx.AsyncClient(transport=httpx.MockTransport(answer)), took
