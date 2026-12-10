"""Hosted gateway: serves the MCP-GC connectors over HTTPS behind an OAuth sign-in.

Each connector is reachable at ``<MCP_GC_PUBLIC_URL>/<name>/mcp`` so it can be added
to Claude (or any MCP client) as a remote custom connector. See docs/hosted.md.
"""

from __future__ import annotations


def main() -> None:
    """Run the gateway with uvicorn (reads PORT, default 8080)."""
    import os

    import uvicorn

    uvicorn.run(
        "mcp_gc_hosted.app:create_app",
        factory=True,
        host=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104 - container entrypoint
        port=int(os.environ.get("PORT", "8080")),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
