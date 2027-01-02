"""Client ID Metadata Documents (MCP authorization spec 2026-07-28, client-registration page;
draft-ietf-oauth-client-id-metadata-document-00): the `client_id` is an https URL whose JSON document
names the client and its redirect URIs. Fetching an attacker-chosen URL from the hub is an SSRF risk,
so: https only, default port, no credentials, no IP literals, the host must resolve ONLY to public
addresses and the connection is pinned to that address (TLS name/SNI stay the host name), no
redirects, 5 s, 16 KB, JSON only, and the document's `client_id` must equal the URL exactly."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from hub.delivery.wake import _public, resolve_host

MAX_BYTES = 16 * 1024
TIMEOUT_S = 5.0
MAX_REDIRECT_URIS = 10
DEADLINE_S = (
    10.0  # the WHOLE fetch (httpx's timeout is per socket operation: a slow drip would pass)
)
MAX_INFLIGHT = 4
_inflight = 0


class ClientMetadataError(Exception):
    """Safe to show to the user (no internals)."""


def check_client_id(client_id: str) -> tuple[str, str]:
    """(host, path+query) of a valid CIMD client_id, or ClientMetadataError."""
    if not isinstance(client_id, str) or len(client_id) > 400:
        raise ClientMetadataError("client_id must be an https URL")
    u = urlsplit(client_id)
    host = (u.hostname or "").lower()
    if (
        u.scheme != "https"
        or not host
        or u.username
        or u.password
        or u.port not in (None, 443)
        or u.fragment
        or not u.path
        or u.path == "/"
        or any(seg in (".", "..") for seg in u.path.split("/"))
    ):
        raise ClientMetadataError(
            "client_id must be an https URL with a path, port 443, no credentials"
        )
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")) or _is_ip(host):
        raise ClientMetadataError("client_id must use a public host name")
    return host, u.path + (f"?{u.query}" if u.query else "")


def _is_ip(host: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


# RFC 3986 allows none of these; programs read an address with one of them in different ways
NOT_IN_A_URI = re.compile(r"[\\\s\x00-\x1f\x7f]")


def valid_redirect_uri(uri: Any) -> bool:
    """https, or http on a loopback address (native clients); no fragment, no credentials."""
    if not isinstance(uri, str) or len(uri) > 500 or NOT_IN_A_URI.search(uri):
        return False
    u = urlsplit(uri)
    if u.fragment or u.username or u.password or not u.hostname:
        return False
    if u.scheme == "https":
        return True
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")


async def fetch_client_metadata(
    client_id: str,
    *,
    resolver: Callable[[str], Awaitable[list[str]]] = resolve_host,
    client: httpx.AsyncClient | None = None,
    connect_port: int | None = None,  # tests only: a local TLS server on a random port
) -> dict[str, Any]:
    """The validated metadata: {client_id, client_name, redirect_uris[, ...]}."""
    global _inflight
    host, target = check_client_id(client_id)
    if _inflight >= MAX_INFLIGHT:
        raise ClientMetadataError("too many client lookups in progress, try again shortly")
    _inflight += 1
    try:
        async with asyncio.timeout(DEADLINE_S):
            return await _fetch(client_id, host, target, resolver, client, connect_port)
    except TimeoutError:
        raise ClientMetadataError("client metadata fetch timed out") from None
    finally:
        _inflight -= 1


async def _fetch(
    client_id: str,
    host: str,
    target: str,
    resolver: Callable[[str], Awaitable[list[str]]],
    client: httpx.AsyncClient | None,
    connect_port: int | None,
) -> dict[str, Any]:
    try:
        addrs = await resolver(host)
    except OSError:
        raise ClientMetadataError("client metadata host did not resolve") from None
    if not addrs or not all(_public(a) for a in addrs):
        raise ClientMetadataError("client metadata host is not a public address")
    ip = addrs[0]
    port = f":{connect_port}" if connect_port else ""
    ip_url = f"https://[{ip}]{port}{target}" if ":" in ip else f"https://{ip}{port}{target}"
    own = client is None
    http = client or httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False)
    try:
        req = http.build_request(
            "GET",
            ip_url,
            headers={"Host": host, "Accept": "application/json"},
            extensions={"sni_hostname": host},
        )
        resp = await http.send(req, stream=True)
        try:
            if resp.status_code != 200:
                raise ClientMetadataError("client metadata fetch failed")
            if "json" not in resp.headers.get("content-type", "").lower():
                raise ClientMetadataError("client metadata is not JSON")
            body = b""
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ClientMetadataError("client metadata document is too large")
        finally:
            await resp.aclose()
    except httpx.HTTPError:
        raise ClientMetadataError("client metadata fetch failed") from None
    finally:
        if own:
            await http.aclose()
    return validate_document(client_id, body)


def validate_document(client_id: str, body: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(body)
    except ValueError:
        raise ClientMetadataError("client metadata is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise ClientMetadataError("client metadata client_id does not match its URL")
    name = doc.get("client_name")
    uris = doc.get("redirect_uris")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise ClientMetadataError("client metadata needs a client_name")
    if (
        not isinstance(uris, list)
        or not uris
        or len(uris) > MAX_REDIRECT_URIS
        or not all(valid_redirect_uri(u) for u in uris)
    ):
        raise ClientMetadataError("client metadata redirect_uris are missing or not allowed")
    # A public client authenticates with "none". A client whose default is another method but that also
    # lists "none" in token_endpoint_auth_methods_supported (ChatGPT: private_key_jwt + none) can use it:
    # the hub's own metadata only offers "none", so that is what such a client uses at the token endpoint.
    supported = doc.get("token_endpoint_auth_methods_supported")
    can_be_public = doc.get("token_endpoint_auth_method", "none") == "none" or (
        isinstance(supported, list) and "none" in supported
    )
    if not can_be_public or "client_secret" in doc:
        raise ClientMetadataError("only public clients (no client authentication) are supported")
    return {"client_id": client_id, "client_name": " ".join(name.split()), "redirect_uris": uris}
