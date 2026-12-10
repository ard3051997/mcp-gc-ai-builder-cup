"""Tests for the hosted gateway: sign-in flow, token checks and read-only tool hiding."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from mcp_gc_hosted import app as hosted
from mcp_gc_hosted.auth import SignedBlob

PUBLIC_URL = "https://mcp-gc.example.run.app"
PASSWORD = "correct horse battery staple"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def client() -> TestClient:
    mp = pytest.MonkeyPatch()
    mp.setenv("MCP_GC_PUBLIC_URL", PUBLIC_URL)
    mp.setenv("MCP_GC_AUTH_SECRET", "s" * 48)
    mp.setenv("MCP_GC_OWNER_PASSWORD", PASSWORD)
    mp.setenv("MCP_GC_READ_ONLY", "1")
    mp.setenv("MCP_GC_CONNECTORS", "play-store,revenuecat")
    app = hosted.create_app()
    with TestClient(app, base_url=PUBLIC_URL) as tc:
        yield tc
    mp.undo()


def _sse_json(text: str) -> dict:
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


def _sign_in(client: TestClient) -> str:
    reg = client.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude"})
    assert reg.status_code == 201, reg.text
    info = reg.json()
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    auth = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": info["client_id"],
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "resource": f"{PUBLIC_URL}/play-store/mcp",
        },
        follow_redirects=False,
    )
    assert auth.status_code == 302, auth.text
    req = parse_qs(urlparse(auth.headers["location"]).query)["req"][0]

    page = client.get("/login", params={"req": req})
    assert page.status_code == 200 and "password" in page.text

    done = client.post("/login", data={"req": req, "password": PASSWORD}, follow_redirects=False)
    assert done.status_code == 302
    back = urlparse(done.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == CALLBACK
    query = parse_qs(back.query)
    assert query["state"] == ["xyz"]

    token = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": CALLBACK,
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text
    body = token.json()
    assert body["refresh_token"]

    # The same code cannot be used twice.
    again = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": CALLBACK,
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "code_verifier": verifier,
        },
    )
    assert again.status_code == 400
    return body["access_token"]


def test_settings_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_GC_PUBLIC_URL", raising=False)
    monkeypatch.setenv("MCP_GC_AUTH_SECRET", "short")
    monkeypatch.setenv("MCP_GC_OWNER_PASSWORD", "short")
    with pytest.raises(hosted.ConfigError) as err:
        hosted.load_settings()
    assert "MCP_GC_PUBLIC_URL" in str(err.value)
    assert "MCP_GC_AUTH_SECRET" in str(err.value)
    assert "MCP_GC_OWNER_PASSWORD" in str(err.value)


def test_signed_blob_rejects_tampering() -> None:
    signer = SignedBlob("x" * 40)
    token = signer.sign("at", {"cid": "a"})
    assert signer.verify("at", token) == {"cid": "a"}
    assert signer.verify("rt", token) is None
    typ, body, mac = token.split(".")
    assert signer.verify("at", f"{typ}.{body}x.{mac}") is None
    assert SignedBlob("y" * 40).verify("at", token) is None


def test_endpoint_needs_sign_in(client: TestClient) -> None:
    resp = client.post(
        "/play-store/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
    )
    assert resp.status_code == 401
    assert "oauth-protected-resource/play-store/mcp" in resp.headers["www-authenticate"]

    bad = client.post(
        "/play-store/mcp",
        headers={**MCP_HEADERS, "Authorization": "Bearer at.forged.token"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )
    assert bad.status_code == 401


def test_metadata_points_to_this_server(client: TestClient) -> None:
    meta = client.get("/.well-known/oauth-protected-resource/play-store/mcp").json()
    assert meta["authorization_servers"] == [f"{PUBLIC_URL}/"]
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"] == f"{PUBLIC_URL}/register"


def test_only_allowed_redirect_hosts_register(client: TestClient) -> None:
    resp = client.post("/register", json={"redirect_uris": ["https://evil.example/cb"]})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


def test_wrong_password_is_refused(client: TestClient) -> None:
    reg = client.post("/register", json={"redirect_uris": [CALLBACK]}).json()
    auth = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": CALLBACK,
            "code_challenge": "a" * 43,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    req = parse_qs(urlparse(auth.headers["location"]).query)["req"][0]
    resp = client.post("/login", data={"req": req, "password": "nope"}, follow_redirects=False)
    assert resp.status_code == 401


def test_signed_in_client_sees_read_only_tools(client: TestClient) -> None:
    token = _sign_in(client)
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}"}
    init = client.post(
        "/play-store/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        },
    )
    assert init.status_code == 200, init.text
    assert _sse_json(init.text)["result"]["serverInfo"]["name"]

    listed = client.post(
        "/play-store/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )
    names = {t["name"] for t in _sse_json(listed.text)["result"]["tools"]}
    assert "get_reviews" in names
    assert "update_listing" not in names  # write tool hidden in read-only mode
    assert "deploy_app" not in names  # needs a local file, never hosted

    rc = client.post(
        "/revenuecat/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    )
    rc_names = {t["name"] for t in _sse_json(rc.text)["result"]["tools"]}
    assert "get_overview_metrics" in rc_names
    assert "refund_purchase" not in rc_names

    assert client.get("/healthz").json() == {"status": "ok", "read_only": True}
