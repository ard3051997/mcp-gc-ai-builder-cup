"""ASGI app that hosts the web-capable MCP-GC connectors behind one OAuth sign-in.

Every connector keeps its own MCP server and tools; this module only mounts each
one's streamable-HTTP app at ``/<name>/mcp`` and puts bearer-token checks in front.

Required environment (the app refuses to start without them):

* ``MCP_GC_PUBLIC_URL``      https URL the service is reached at (no trailing slash)
* ``MCP_GC_AUTH_SECRET``     random string, 32+ characters, signs every token
* ``MCP_GC_OWNER_PASSWORD``  password typed on the sign-in page, 16+ characters

Optional:

* ``MCP_GC_READ_ONLY``               "1" (default) hides tools that change anything
* ``MCP_GC_CONNECTORS``              comma list to host a subset, e.g. "play-store,admob"
* ``MCP_GC_ALLOWED_REDIRECT_HOSTS``  default "claude.ai,claude.com"

Each connector's own API keys are read from the environment exactly as when it
runs locally. See docs/hosted.md for the full list.
"""

from __future__ import annotations

import importlib
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route

from mcp_gc_hosted.auth import SCOPE, OwnerOAuthProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from mcp.server.fastmcp import FastMCP
    from starlette.requests import Request


@dataclass(frozen=True)
class Connector:
    """One hosted connector: URL slug, server module, and its tools that change things."""

    slug: str
    title: str
    module: str
    write_tools: frozenset[str] = field(default_factory=frozenset)
    # Tools that need a file on the server's own disk, so they cannot work hosted.
    local_only_tools: frozenset[str] = field(default_factory=frozenset)


CONNECTORS: tuple[Connector, ...] = (
    Connector(
        "play-store",
        "Google Play Console",
        "play_store_mcp.server",
        write_tools=frozenset(
            {
                "promote_release",
                "halt_release",
                "update_rollout",
                "reply_to_review",
                "update_listing",
                "update_testers",
                "update_listing_images",
                "create_store_listing_experiment",
            }
        ),
        local_only_tools=frozenset({"deploy_app", "deploy_app_multilang", "batch_deploy"}),
    ),
    Connector(
        "revenuecat",
        "RevenueCat",
        "revenuecat_mcp.server",
        write_tools=frozenset(
            {
                "grant_entitlement",
                "revoke_entitlement",
                "refund_purchase",
                "create_offering",
                "update_offering",
                "create_package",
                "attach_product",
            }
        ),
    ),
    Connector("analytics", "Google Analytics (GA4)", "analytics_mcp.server"),
    Connector("admob", "AdMob", "admob_mcp.server"),
    Connector("aso", "ASO keywords", "aso_keyword_mcp.server"),
    Connector(
        "app-store",
        "App Store Connect",
        "app_store_mcp.server",
        write_tools=frozenset({"reply_to_review", "update_listing"}),
    ),
    Connector(
        "fcm-push",
        "Firebase push (FCM)",
        "fcm_push_mcp.server",
        write_tools=frozenset(
            {"send_push_notification", "send_push_to_token", "send_push_to_condition"}
        ),
    ),
)


class ConfigError(RuntimeError):
    """Raised when the gateway's own required settings are missing or weak."""


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def load_settings() -> dict[str, Any]:
    """Read and check the gateway's own settings (not the connectors' keys)."""
    public_url = os.environ.get("MCP_GC_PUBLIC_URL", "").strip().rstrip("/")
    auth_secret = os.environ.get("MCP_GC_AUTH_SECRET", "")
    password = os.environ.get("MCP_GC_OWNER_PASSWORD", "")
    problems = []
    parsed = urlparse(public_url)
    local = parsed.hostname in {"localhost", "127.0.0.1"}
    if not public_url or parsed.scheme not in ({"https", "http"} if local else {"https"}):
        problems.append("MCP_GC_PUBLIC_URL must be the service's https:// address")
    if len(auth_secret) < 32:
        problems.append("MCP_GC_AUTH_SECRET must be at least 32 characters")
    if len(password) < 16:
        problems.append("MCP_GC_OWNER_PASSWORD must be at least 16 characters")
    if problems:
        raise ConfigError("; ".join(problems))

    wanted = os.environ.get("MCP_GC_CONNECTORS", "").strip()
    slugs = {c.slug for c in CONNECTORS}
    selected = [s.strip() for s in wanted.split(",") if s.strip()] if wanted else sorted(slugs)
    unknown = set(selected) - slugs
    if unknown:
        raise ConfigError(f"Unknown MCP_GC_CONNECTORS entries: {', '.join(sorted(unknown))}")

    hosts = os.environ.get("MCP_GC_ALLOWED_REDIRECT_HOSTS", "claude.ai,claude.com").split(",")
    return {
        "public_url": public_url,
        "auth_secret": auth_secret,
        "owner_password": password,
        "connectors": [c for c in CONNECTORS if c.slug in selected],
        "redirect_hosts": hosts,
    }


def prepare_server(connector: Connector, *, read_only: bool) -> FastMCP:
    """Import a connector's FastMCP server and set it up for hosting."""
    server: FastMCP = importlib.import_module(connector.module).mcp
    server.settings.streamable_http_path = "/mcp"
    # Stateless so any Cloud Run instance can answer any request.
    server.settings.stateless_http = True
    # The bearer check below protects the endpoint; the SDK's DNS-rebinding guard
    # only allows localhost Host headers, which would reject the public address.
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )

    hidden = set(connector.local_only_tools)
    if read_only:
        hidden |= connector.write_tools
    existing = {t.name for t in server._tool_manager.list_tools()}  # noqa: SLF001
    for name in sorted(hidden & existing):
        server.remove_tool(name)
    return server


def create_app() -> Starlette:
    """Build the gateway. Used by uvicorn with ``--factory``."""
    settings = load_settings()
    # Writes stay off unless MCP_GC_READ_ONLY is explicitly set to 0/false.
    os.environ.setdefault("MCP_GC_READ_ONLY", "1")
    read_only = _flag("MCP_GC_READ_ONLY", "1")
    public_url: str = settings["public_url"]
    issuer = AnyHttpUrl(public_url)

    provider = OwnerOAuthProvider(
        public_url=public_url,
        auth_secret=settings["auth_secret"],
        owner_password=settings["owner_password"],
        allowed_redirect_hosts=settings["redirect_hosts"],
    )

    routes: list[Route | Mount] = list(
        create_auth_routes(
            provider,
            issuer_url=issuer,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
    )
    routes.append(Route("/login", provider.login_page, methods=["GET", "POST"]))

    servers: list[FastMCP] = []
    listing: list[tuple[Connector, str, int]] = []
    for connector in settings["connectors"]:
        server = prepare_server(connector, read_only=read_only)
        servers.append(server)
        resource_url = AnyHttpUrl(f"{public_url}/{connector.slug}/mcp")
        routes.extend(
            create_protected_resource_routes(
                resource_url=resource_url,
                authorization_servers=[issuer],
                scopes_supported=[SCOPE],
                resource_name=f"MCP-GC {connector.title}",
            )
        )
        protected = RequireAuthMiddleware(
            server.streamable_http_app(),
            required_scopes=[SCOPE],
            resource_metadata_url=build_resource_metadata_url(resource_url),
        )
        routes.append(Mount(f"/{connector.slug}", app=protected))
        listing.append((connector, str(resource_url), len(server._tool_manager.list_tools())))  # noqa: SLF001

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "read_only": read_only})

    async def index(_request: Request) -> HTMLResponse:
        rows = "".join(
            f"<li><b>{c.title}</b>: <code>{url}</code> ({n} tools)</li>" for c, url, n in listing
        )
        mode = "read-only" if read_only else "read and write"
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>MCP-GC</title>"
            "<body style='font-family:system-ui;max-width:720px;margin:40px auto'>"
            f"<h2>MCP-GC connectors ({mode})</h2><ul>{rows}</ul>"
            "<p>Add an address above as a custom connector. You will be asked to sign in.</p>"
        )

    routes.append(Route("/healthz", health, methods=["GET"]))
    routes.append(Route("/", index, methods=["GET"]))

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        # Mounted apps' own lifespans don't run, so start each session manager here.
        async with AsyncExitStack() as stack:
            for server in servers:
                await stack.enter_async_context(server.session_manager.run())
            yield

    return Starlette(
        routes=routes,
        middleware=[
            Middleware(
                AuthenticationMiddleware, backend=BearerAuthBackend(ProviderTokenVerifier(provider))
            ),
            Middleware(AuthContextMiddleware),
        ],
        lifespan=lifespan,
    )
