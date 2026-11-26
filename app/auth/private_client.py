import os
from ipaddress import ip_address

from fastapi import HTTPException, Request


def private_auth_client(request: Request) -> None:
    configured_proxy_values = [
        value.strip()
        for value in os.getenv("TAILSCALE_SERVE_PROXY_IPS", "").split(",")
        if value.strip()
    ]

    try:
        trusted_proxy_addresses = {
            ip_address(value) for value in configured_proxy_values
        }
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail="Authentication proxy configuration is invalid.",
        ) from None

    host = request.client.host if request.client else None

    try:
        address = ip_address(host) if host else None
    except (TypeError, ValueError):
        address = None

    if address is None:
        raise HTTPException(
            status_code=403,
            detail="Authentication is available only to local/private clients.",
        )

    if not (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address in trusted_proxy_addresses
    ):
        raise HTTPException(
            status_code=403,
            detail="Authentication is available only to local/private clients.",
        )
