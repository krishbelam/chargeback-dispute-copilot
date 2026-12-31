"""Typed settings, read from environment variables or a local .env file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Role = Literal["analyst", "approver"]
EMBEDDING_DIM = 1024  # must match vector(1024) in migrations/001_init.sql
_DEV_SECRET = "dev-only-secret-change-me-0123456789abcdef"


class ApiKey(BaseModel):
    """An API credential. Only the SHA-256 of the key is ever configured."""

    key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tenant: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    user: str = Field(min_length=1, max_length=80)
    role: Role = "analyst"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: Literal["dev", "test", "production"] = "dev"
    # INFO: one line per request plus the milestones of each run, for production.
    # DEBUG: also every layer a request passes through, each query, model and tool call.
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"

    database_url: SecretStr = SecretStr("postgresql://copilot:copilot@localhost:5432/copilot")
    redis_url: str = "redis://localhost:6379/0"

    # LLM. "demo" needs no key: a small rule-based stand-in for local runs and CI.
    llm_provider: Literal["demo", "anthropic", "litellm"] = "demo"
    llm_model: str = "claude-opus-5-6"
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_max_tokens: int = 16_000
    llm_timeout_seconds: float = 120.0
    llm_max_retries: int = 3  # raise it for free tiers with tight per-minute limits
    llm_refusal_fallback: bool = True
    anthropic_api_key: SecretStr | None = None
    litellm_api_base: str | None = None
    litellm_api_key: SecretStr | None = None  # for hosted LiteLLM providers: OpenRouter, Groq

    # Embeddings. "hash" is a deterministic lexical stand-in, also for local runs and CI.
    embedding_provider: Literal["hash", "titan", "sentence-transformers"] = "hash"
    titan_model_id: str = "amazon.titan-embed-text-v2:0"
    local_embedding_model: str = "BAAI/bge-large-en-v1.5"
    aws_region: str = "us-east-1"

    # MCP: the API signs a short-lived token per tool call; the MCP server verifies it.
    mcp_url: str = "http://localhost:8001/mcp"
    mcp_shared_secret: SecretStr = SecretStr(_DEV_SECRET)
    mcp_token_ttl_seconds: int = 60

    api_keys: list[ApiKey] = Field(default_factory=list)
    rate_limit_per_minute: int = 30
    tenant_daily_token_budget: int = 2_000_000
    max_tool_calls: int = 16
    max_drafts: int = 3  # first draft plus two corrections
    run_timeout_seconds: int = 300  # raise it for slow local models

    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    otel_exporter_otlp_endpoint: str | None = None

    @model_validator(mode="after")
    def _refuse_unsafe_production(self) -> Settings:
        if self.llm_provider == "anthropic" and self.anthropic_api_key is None:
            raise ValueError("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
        if len(self.mcp_shared_secret.get_secret_value()) < 32:
            raise ValueError("MCP_SHARED_SECRET must be at least 32 characters")
        if self.environment == "production":
            if self.mcp_shared_secret.get_secret_value() == _DEV_SECRET:
                raise ValueError("MCP_SHARED_SECRET must be changed in production")
            if self.llm_provider == "demo" or self.embedding_provider == "hash":
                raise ValueError("demo LLM and hash embeddings are not allowed in production")
            if not self.api_keys:
                raise ValueError("API_KEYS must be set in production")
        return self

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
