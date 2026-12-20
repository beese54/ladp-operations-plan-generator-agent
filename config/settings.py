import logging
from functools import lru_cache
from typing import Any, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from openai import AzureOpenAI, OpenAI

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Azure OpenAI
    azure_openai_api_key: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_api_version: str = "2024-12-01-preview"
    azure_openai_chat_deployment_name: str = "gpt-5.4-mini-pub"

    # Together.ai
    together_api_key: str = ""
    together_model: str = "meta-llama/Llama-3.3-70B-Instruct-Turbo"
    together_base_url: str = "https://api.together.xyz/v1"

    # GroqCloud (OpenAI-compatible). Free tier used as the automatic fallback
    # when Azure is unavailable. Env names match the .env block the user set:
    # GROQ_API_KEY / GROQ_ENDPOINT / GROQ_MODEL_NAME.
    groq_api_key: str = Field(default="", validation_alias="GROQ_API_KEY")
    groq_base_url: str = Field(
        default="https://api.groq.com/openai/v1",
        validation_alias="GROQ_ENDPOINT",
    )
    groq_model: str = Field(
        default="llama-3.3-70b-versatile",
        validation_alias="GROQ_MODEL_NAME",
    )

    # Neo4j
    neo4j_uri: str = ""
    neo4j_username: str = "neo4j"
    neo4j_password: str = ""

    # ChromaDB
    chroma_persist_dir: str = "./data/chroma_db"

    # SQLite
    sqlite_db_path: str = "./data/calendar.db"

    # FastAPI
    fastapi_host: str = "0.0.0.0"
    fastapi_port: int = 8000

    # Logging
    log_level: str = "INFO"

    # Per-agent LLM provider overrides (env: AGENT_PROVIDER_SOP_AGENT etc.)
    agent_provider_sop_agent: Literal["azure", "together"] = "together"
    agent_provider_historical_agent: Literal["azure", "together"] = "together"
    agent_provider_general_response: Literal["azure", "together"] = "azure"

    @property
    def azure_available(self) -> bool:
        """Azure is usable only if both a key and an endpoint are configured.
        This is a config check, not a live ping — the actual call still has a
        try/except fallback in chat_completion()."""
        return bool(self.azure_openai_api_key and self.azure_openai_endpoint)

    @property
    def groq_available(self) -> bool:
        return bool(self.groq_api_key)

    def _resolve(self, configured: str) -> str:
        """Map a configured provider to one that is actually usable.

        If a node wants Azure but Azure has no key, fall back to Groq (then
        Together) automatically, so a missing Azure key does not break the app.
        """
        if configured == "none":
            return "none"
        if configured == "azure" and not self.azure_available:
            if self.groq_available:
                return "groq"
            if self.together_api_key:
                return "together"
        if configured == "groq" and not self.groq_available:
            if self.azure_available:
                return "azure"
        if configured == "together" and not self.together_api_key:
            if self.azure_available:
                return "azure"
            if self.groq_available:
                return "groq"
        return configured

    @property
    def agent_providers(self) -> dict[str, str]:
        raw = {
            "intent_parser":       "azure",
            "neo4j_agent":         "azure",
            "ops_plan_generator":  "azure",
            "orchestrator_resp":   "azure",
            "sop_agent":           self.agent_provider_sop_agent,
            "historical_agent":    self.agent_provider_historical_agent,
            "general_response":    self.agent_provider_general_response,
            "calendar_agent":      "none",
        }
        return {agent: self._resolve(p) for agent, p in raw.items()}

    def model_for(self, provider: str) -> str:
        """The model/deployment name to send for a given provider."""
        return {
            "azure":    self.azure_openai_chat_deployment_name,
            "groq":     self.groq_model,
            "together": self.together_model,
        }.get(provider, self.azure_openai_chat_deployment_name)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def get_azure_openai_client() -> AzureOpenAI:
    s = get_settings()
    return AzureOpenAI(
        api_key=s.azure_openai_api_key,
        azure_endpoint=s.azure_openai_endpoint,
        api_version=s.azure_openai_api_version,
    )


def get_together_client() -> OpenAI:
    s = get_settings()
    return OpenAI(api_key=s.together_api_key, base_url=s.together_base_url)


def get_groq_client() -> OpenAI:
    """Groq is OpenAI-compatible — same client, different base URL."""
    s = get_settings()
    return OpenAI(api_key=s.groq_api_key, base_url=s.groq_base_url)


def _client_for(provider: str) -> AzureOpenAI | OpenAI | None:
    if provider == "azure":
        return get_azure_openai_client()
    if provider == "groq":
        return get_groq_client()
    if provider == "together":
        return get_together_client()
    return None


def get_llm_client(agent_name: str) -> AzureOpenAI | OpenAI | None:
    """Return the resolved client for an agent, or None for deterministic agents."""
    return _client_for(get_settings().agent_providers.get(agent_name, "azure"))


# Errors that mean "this provider can't serve the request" and we should try the
# fallback rather than surface the failure. Auth/connection/rate-limit qualify;
# a bad-request (malformed prompt) does not, because the fallback would fail too.
_FALLBACK_ERROR_MARKERS = (
    "authenticationerror", "permissiondenied", "apiconnectionerror",
    "ratelimit", "quota", "insufficient", "unauthorized", "forbidden",
    "invalid api key", "deployment", "not found",
)


def _is_fallback_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return any(m in text for m in _FALLBACK_ERROR_MARKERS)


def chat_completion(agent_name: str, *, messages: list[dict], **kwargs) -> Any:
    """Run a chat completion for an agent, with automatic provider fallback.

    Tries the agent's resolved primary provider. If that provider raises an
    auth / connection / quota style error, retries once on the fallback chain
    (Azure -> Groq -> Together, skipping any without credentials). The correct
    model name for whichever provider actually answers is filled in here, so
    callers never pass a model — that was the bug risk, since a model name is
    provider-specific.
    """
    s = get_settings()
    primary = s.agent_providers.get(agent_name, "azure")

    # Build the ordered try-list: primary first, then the others that have creds.
    order = [primary]
    for p in ("azure", "groq", "together"):
        if p not in order and _client_for(p) is not None and getattr(
            s, {"azure": "azure_available", "groq": "groq_available"}.get(p, ""),
            bool({"together": s.together_api_key}.get(p, False)),
        ):
            order.append(p)

    last_exc: Exception | None = None
    for provider in order:
        client = _client_for(provider)
        if client is None:
            continue
        try:
            resp = client.chat.completions.create(
                model=s.model_for(provider), messages=messages, **kwargs)
            if provider != primary:
                logger.warning(
                    "LLM fallback: %s served '%s' after primary '%s' failed.",
                    provider, agent_name, primary)
            return resp
        except Exception as e:  # noqa: BLE001 — we classify below
            last_exc = e
            if _is_fallback_error(e):
                logger.warning(
                    "Provider '%s' failed for '%s' (%s) — trying next.",
                    provider, agent_name, type(e).__name__)
                continue
            raise  # a non-fallback error (e.g. bad request) — don't mask it
    raise RuntimeError(
        f"All LLM providers failed for '{agent_name}'. Last error: {last_exc}"
    ) from last_exc
