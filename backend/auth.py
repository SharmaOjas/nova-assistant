"""Authentication helpers for X-Nova-Key protection."""

import secrets
from fastapi import Header, HTTPException, Request, status


def verify_key_value(provided: str | None, expected: str) -> bool:
    if not expected or not provided:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_nova_key(
    request: Request,
    x_nova_key: str | None = Header(default=None, alias="X-Nova-Key"),
) -> str:
    settings = request.app.state.settings
    if not settings.nova_api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="NOVA_API_KEY is not configured on the server",
        )
    if not verify_key_value(x_nova_key, settings.nova_api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Nova-Key header",
        )
    return x_nova_key
