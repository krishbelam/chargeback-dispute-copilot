"""Authentication, tenant identity and signed tool tokens."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any

import jwt

from copilot.config import ApiKey, Role, Settings

_ALGORITHM = "HS256"
_AUDIENCE = "dispute-mcp"


class AuthError(Exception):
    """The caller could not be identified or is not allowed to do this."""


@dataclass(frozen=True, slots=True)
class Principal:
    tenant: str
    user: str
    role: Role


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def authenticate(raw_key: str | None, keys: list[ApiKey]) -> Principal:
    """Compare against every key in constant time, so timing reveals nothing."""
    digest = hash_key(raw_key or "")
    match: ApiKey | None = None
    for candidate in keys:
        if hmac.compare_digest(candidate.key_sha256, digest):
            match = candidate
    if raw_key is None or match is None:
        raise AuthError("invalid API key")
    return Principal(tenant=match.tenant, user=match.user, role=match.role)


def action_digest(tool: str, args: dict[str, Any]) -> str:
    """Bind an approval to one exact tool call: other arguments give another digest."""
    canonical = json.dumps({"tool": tool, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def mint_tool_token(
    settings: Settings,
    principal: Principal,
    dispute_id: str,
    *,
    approved_action: str | None = None,
    approved_by: str | None = None,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "aud": _AUDIENCE,
        "iat": now,
        "exp": now + settings.mcp_token_ttl_seconds,
        "sub": principal.user,
        "tenant": principal.tenant,
        "role": principal.role,
        "dispute": dispute_id,
    }
    if approved_action:
        claims |= {"act": approved_action, "approved_by": approved_by}
    return jwt.encode(claims, settings.mcp_shared_secret.get_secret_value(), _ALGORITHM)


def verify_tool_token(settings: Settings, authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise AuthError("missing bearer token")
    try:
        return jwt.decode(
            authorization.removeprefix("Bearer "),
            settings.mcp_shared_secret.get_secret_value(),
            algorithms=[_ALGORITHM],
            audience=_AUDIENCE,
            options={"require": ["exp", "aud", "sub", "tenant", "role", "dispute"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthError("invalid tool token") from exc
