"""Single-owner OAuth 2.1 authorization server for the hosted connectors.

Claude's custom connectors sign in with OAuth (dynamic client registration +
authorization code with PKCE). This provider implements the MCP SDK's
``OAuthAuthorizationServerProvider`` so the SDK's own /register, /authorize,
/token and /revoke handlers do the protocol work.

Design choices:

* **One owner.** The /login page asks for ``MCP_GC_OWNER_PASSWORD``. Nobody
  without it can get a token, so nobody else can call the connectors.
* **Stateless.** Client registrations, authorization codes and tokens are
  HMAC-signed with ``MCP_GC_AUTH_SECRET`` instead of being stored, so they
  survive Cloud Run restarts and work across instances. Rotating the secret
  signs every client out.
* **Redirect allowlist.** Only redirect URIs on ``MCP_GC_ALLOWED_REDIRECT_HOSTS``
  (default: claude.ai, claude.com) can register, so a stranger cannot point the
  sign-in page at their own site.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

ACCESS_TOKEN_TTL = 60 * 60  # 1 hour
REFRESH_TOKEN_TTL = 30 * 24 * 60 * 60  # 30 days
AUTH_CODE_TTL = 5 * 60
LOGIN_REQUEST_TTL = 10 * 60
MAX_CLIENT_PAYLOAD = 2048
SCOPE = "mcp"


class SignedBlob:
    """Tiny HMAC-SHA256 signer for typed JSON payloads (not encrypted, only signed)."""

    def __init__(self, secret: str) -> None:
        self._key = hashlib.sha256(secret.encode()).digest()

    @staticmethod
    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    @staticmethod
    def _unb64(data: str) -> bytes:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))

    def _mac(self, typ: str, body: str) -> str:
        return self._b64(hmac.new(self._key, f"{typ}.{body}".encode(), hashlib.sha256).digest())

    def sign(self, typ: str, payload: dict[str, Any]) -> str:
        body = self._b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        return f"{typ}.{body}.{self._mac(typ, body)}"

    def verify(self, typ: str, token: str | None) -> dict[str, Any] | None:
        """Return the payload if ``token`` is a valid, unexpired blob of type ``typ``."""
        if not token or token.count(".") != 2:
            return None
        got_typ, body, mac = token.split(".")
        if got_typ != typ or not hmac.compare_digest(mac, self._mac(typ, body)):
            return None
        try:
            payload = json.loads(self._unb64(body))
        except (ValueError, json.JSONDecodeError):
            return None
        exp = payload.get("exp")
        if exp is not None and time.time() > float(exp):
            return None
        return dict(payload)


class OwnerOAuthProvider:
    """OAuthAuthorizationServerProvider for a single owner, with signed stateless tokens."""

    def __init__(
        self,
        *,
        public_url: str,
        auth_secret: str,
        owner_password: str,
        allowed_redirect_hosts: list[str],
    ) -> None:
        self.public_url = public_url.rstrip("/")
        self._signer = SignedBlob(auth_secret)
        self._secret_key = hashlib.sha256(b"client-secret:" + auth_secret.encode()).digest()
        self._owner_password = owner_password
        self._allowed_hosts = {h.strip().lower() for h in allowed_redirect_hosts if h.strip()}
        # Best-effort, per-instance replay and revocation memory.
        self._used_codes: dict[str, float] = {}
        self._revoked: dict[str, float] = {}
        self._failed_logins = 0

    # ----------------------------------------------------------------- helpers
    def _client_secret_for(self, client_id: str) -> str:
        return hmac.new(self._secret_key, client_id.encode(), hashlib.sha256).hexdigest()

    def _redirect_allowed(self, uri: str) -> bool:
        parsed = urlparse(uri)
        host = (parsed.hostname or "").lower()
        if host in {"localhost", "127.0.0.1"} and host in self._allowed_hosts:
            return parsed.scheme in {"http", "https"}
        return parsed.scheme == "https" and host in self._allowed_hosts

    def _prune(self) -> None:
        now = time.time()
        for store in (self._used_codes, self._revoked):
            for key in [k for k, exp in store.items() if exp < now]:
                store.pop(key, None)

    def _is_revoked(self, payload: dict[str, Any]) -> bool:
        return str(payload.get("jti")) in self._revoked

    # ------------------------------------------------------ client registration
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        payload = self._signer.verify("c1", client_id)
        if payload is None:
            return None
        meta = payload["meta"]
        secret = None
        if meta.get("token_endpoint_auth_method", "client_secret_post") != "none":
            secret = self._client_secret_for(client_id)
        return OAuthClientInformationFull(
            **meta,
            client_id=client_id,
            client_secret=secret,
            client_id_issued_at=payload.get("iat"),
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        bad = [u for u in uris if not self._redirect_allowed(u)]
        if bad:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="Redirect URI host is not allowed: " + ", ".join(bad),
            )
        meta = client_info.model_dump(
            mode="json",
            exclude_none=True,
            exclude={
                "client_id",
                "client_secret",
                "client_id_issued_at",
                "client_secret_expires_at",
            },
        )
        if len(json.dumps(meta)) > MAX_CLIENT_PAYLOAD:
            raise RegistrationError(
                error="invalid_client_metadata", error_description="Client metadata is too large"
            )
        client_id = self._signer.sign("c1", {"meta": meta, "iat": int(time.time())})
        # The SDK returns this same object to the client, so the stateless id and
        # its derived secret replace the random ones it generated.
        client_info.client_id = client_id
        if client_info.client_secret is not None:
            client_info.client_secret = self._client_secret_for(client_id)
        client_info.client_secret_expires_at = None

    # ------------------------------------------------------------ authorization
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        request = self._signer.sign(
            "lr",
            {
                "cid": client.client_id,
                "ru": str(params.redirect_uri),
                "rx": params.redirect_uri_provided_explicitly,
                "st": params.state,
                "sc": params.scopes or [SCOPE],
                "cc": params.code_challenge,
                "rs": params.resource,
                "exp": time.time() + LOGIN_REQUEST_TTL,
            },
        )
        return f"{self.public_url}/login?req={request}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        payload = self._signer.verify("ac", authorization_code)
        if payload is None or payload["cid"] != client.client_id:
            return None
        if payload["jti"] in self._used_codes:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=payload["sc"],
            expires_at=payload["exp"],
            client_id=payload["cid"],
            code_challenge=payload["cc"],
            redirect_uri=payload["ru"],
            redirect_uri_provided_explicitly=payload["rx"],
            resource=payload.get("rs"),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        payload = self._signer.verify("ac", authorization_code.code)
        if payload is None or payload["jti"] in self._used_codes:
            raise TokenError(
                error="invalid_grant", error_description="Authorization code already used"
            )
        self._prune()
        self._used_codes[payload["jti"]] = time.time() + AUTH_CODE_TTL
        return self._issue_tokens(
            client.client_id or "", authorization_code.scopes, authorization_code.resource
        )

    def _issue_tokens(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = time.time()
        access = self._signer.sign(
            "at",
            {
                "cid": client_id,
                "sc": scopes,
                "rs": resource,
                "exp": int(now + ACCESS_TOKEN_TTL),
                "jti": secrets.token_hex(8),
            },
        )
        refresh = self._signer.sign(
            "rt",
            {
                "cid": client_id,
                "sc": scopes,
                "rs": resource,
                "exp": int(now + REFRESH_TOKEN_TTL),
                "jti": secrets.token_hex(8),
            },
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # noqa: S106 - OAuth token type, not a password
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    # ------------------------------------------------------------ refresh tokens
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        payload = self._signer.verify("rt", refresh_token)
        if payload is None or payload["cid"] != client.client_id or self._is_revoked(payload):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=payload["cid"],
            scopes=payload["sc"],
            expires_at=payload["exp"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        payload = self._signer.verify("rt", refresh_token.token)
        if payload is None or self._is_revoked(payload):
            raise TokenError(error="invalid_grant", error_description="Refresh token is not valid")
        # Rotate: the old refresh token stops working on this instance.
        self._prune()
        self._revoked[str(payload["jti"])] = float(payload["exp"])
        return self._issue_tokens(
            client.client_id or "", scopes or refresh_token.scopes, payload.get("rs")
        )

    # ------------------------------------------------------------- access tokens
    async def load_access_token(self, token: str) -> AccessToken | None:
        payload = self._signer.verify("at", token)
        if payload is None or self._is_revoked(payload):
            return None
        return AccessToken(
            token=token,
            client_id=payload["cid"],
            scopes=payload["sc"],
            expires_at=payload["exp"],
            resource=payload.get("rs"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        for typ in ("at", "rt"):
            payload = self._signer.verify(typ, token.token)
            if payload is not None:
                self._prune()
                self._revoked[str(payload["jti"])] = float(payload["exp"])

    # ------------------------------------------------------------------ login UI
    async def login_page(self, request: Request) -> Response:
        """GET shows the password form; POST checks it and returns to the client."""
        if request.method == "GET":
            req = request.query_params.get("req")
            return self._render_login(req, error=None)

        form = await request.form()
        req = str(form.get("req") or "")
        password = str(form.get("password") or "")
        pending = self._signer.verify("lr", req)
        if pending is None:
            return self._render_login(None, error=None)

        if not hmac.compare_digest(password.encode(), self._owner_password.encode()):
            self._failed_logins += 1
            # Slow down guessing: 1s, 2s, 4s ... capped at 30s per failed attempt.
            await asyncio.sleep(min(30, 2 ** min(self._failed_logins - 1, 5)))
            return self._render_login(req, error="That password is not right.", status=401)
        self._failed_logins = 0

        code = self._signer.sign(
            "ac",
            {
                "cid": pending["cid"],
                "ru": pending["ru"],
                "rx": pending["rx"],
                "sc": pending["sc"],
                "cc": pending["cc"],
                "rs": pending.get("rs"),
                "exp": time.time() + AUTH_CODE_TTL,
                "jti": secrets.token_hex(12),
            },
        )
        target = construct_redirect_uri(pending["ru"], code=code, state=pending.get("st"))
        return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

    def _render_login(self, req: str | None, *, error: str | None, status: int = 200) -> Response:
        pending = self._signer.verify("lr", req)
        if pending is None:
            body = (
                "<p>This sign-in link has expired. Start again from the app you are connecting.</p>"
            )
            return HTMLResponse(_page(body), status_code=400)
        target_host = html.escape(urlparse(pending["ru"]).hostname or "")
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""
<p>Sign in to let <b>{target_host}</b> use your MCP-GC connectors.</p>
{err}
<form method="post" action="/login">
  <input type="hidden" name="req" value="{html.escape(req or "")}">
  <label>Owner password <input type="password" name="password" autofocus required></label>
  <button type="submit">Sign in</button>
</form>"""
        return HTMLResponse(_page(body), status_code=status, headers={"Cache-Control": "no-store"})


def _page(body: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MCP-GC sign-in</title>
<style>body{{font-family:system-ui,sans-serif;max-width:420px;margin:12vh auto;padding:0 20px}}
input[type=password]{{display:block;width:100%;padding:8px;margin:8px 0 16px;box-sizing:border-box}}
button{{padding:8px 16px}}.err{{color:#b00020}}</style></head>
<body><h2>MCP-GC</h2>{body}</body></html>"""


__all__ = ["AuthorizeError", "OwnerOAuthProvider", "SignedBlob"]
