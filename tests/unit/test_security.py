import jwt
import pytest
from pydantic import ValidationError

from copilot.security import (
    AuthError,
    Principal,
    action_digest,
    authenticate,
    mint_tool_token,
    verify_tool_token,
)
from tests.conftest import make_settings

ANA = Principal("demo-shop", "ana", "analyst")


def bearer(settings, **kwargs):
    return f"Bearer {mint_tool_token(settings, ANA, 'DSP-1', **kwargs)}"


def test_authenticate_maps_key_to_tenant_and_role():
    keys = make_settings().api_keys
    assert authenticate("omar-key", keys) == Principal("demo-shop", "omar", "approver")


@pytest.mark.parametrize("key", [None, "", "wrong"])
def test_authenticate_rejects_unknown_keys(key):
    with pytest.raises(AuthError):
        authenticate(key, make_settings().api_keys)


def test_token_names_one_dispute_and_no_approval_by_default():
    settings = make_settings()
    claims = verify_tool_token(settings, bearer(settings))
    assert (claims["tenant"], claims["dispute"], claims["sub"]) == ("demo-shop", "DSP-1", "ana")
    assert "act" not in claims


def test_expired_and_foreign_tokens_are_rejected():
    for issuer in (
        make_settings(mcp_token_ttl_seconds=-5),
        make_settings(mcp_shared_secret="x" * 40),
    ):
        with pytest.raises(AuthError):
            verify_tool_token(make_settings(), bearer(issuer))


def test_unsigned_token_is_rejected():
    claims = {
        "aud": "dispute-mcp",
        "sub": "a",
        "tenant": "t",
        "role": "approver",
        "dispute": "d",
        "exp": 9**10,
    }
    with pytest.raises(AuthError):
        verify_tool_token(make_settings(), f"Bearer {jwt.encode(claims, None, 'none')}")


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer nope"])
def test_malformed_authorization_is_rejected(header):
    with pytest.raises(AuthError):
        verify_tool_token(make_settings(), header)


def test_action_digest_changes_with_any_argument():
    base = action_digest("t", {"a": 1, "b": 2})
    assert base == action_digest("t", {"b": 2, "a": 1})
    assert base != action_digest("t", {"a": 1, "b": 3})
    assert base != action_digest("u", {"a": 1, "b": 2})


SAFE = {
    "mcp_shared_secret": "s" * 40,
    "llm_provider": "anthropic",
    "anthropic_api_key": "k",
    "embedding_provider": "titan",
}


@pytest.mark.parametrize(
    "change",
    [
        {"mcp_shared_secret": "dev-only-secret-change-me-0123456789abcdef"},
        {"llm_provider": "demo"},
        {"embedding_provider": "hash"},
        {"api_keys": []},
        {"anthropic_api_key": None},
    ],
)
def test_production_refuses_each_unsafe_setting(change):
    assert make_settings(environment="production", **SAFE)
    with pytest.raises(ValidationError):
        make_settings(environment="production", **(SAFE | change))
