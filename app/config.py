"""Settings read from environment variables, validated once at start-up.

Every provider credential lives here, on the backend only. Nothing in this
module is ever sent to the browser.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:  # fail fast with a clear message
        raise RuntimeError(f"config: {name} must be a number, got {raw!r}") from exc


def _int(name: str, default: int) -> int:
    return int(_float(name, default))


@dataclass(frozen=True)
class ProviderSpec:
    """One model behind the gateway, with the facts the router decides on."""

    name: str
    kind: str                 # "openai" (OpenAI-compatible HTTP), "anthropic" (SDK), "mock"
    model: str
    base_url: str = ""
    api_key_env: str = ""
    context_window: int = 8000     # tokens
    price_in: float = 0.0          # USD per 1M input tokens
    price_out: float = 0.0         # USD per 1M output tokens
    quality: int = 2               # 1 (basic) .. 3 (strong)
    latency: int = 2               # 1 (fast) .. 3 (slow)
    open_weight: bool = False
    supports_temperature: bool = True

    @property
    def api_key(self) -> str:
        return os.getenv(self.api_key_env, "") if self.api_key_env else ""

    def available(self) -> bool:
        if self.kind == "mock":
            return True
        if self.name == "ollama":
            return True  # self-hosted: no key, enabled explicitly
        return bool(self.api_key)

    def estimate_cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000


def _providers(mock: bool) -> list[ProviderSpec]:
    if mock:
        # Deterministic stand-ins for tests and offline demos. They are NOT the
        # three graded providers; they let every failure mode be reproduced
        # without spending money or needing network access.
        ctx = _int("MOCK_CONTEXT_TOKENS", 5000)
        return [
            ProviderSpec("mock-fast", "mock", "rule-extractor-v1", context_window=ctx,
                         price_in=0.20, price_out=0.40, quality=2, latency=1, open_weight=True),
            ProviderSpec("mock-strong", "mock", "rule-extractor-v1", context_window=ctx * 3,
                         price_in=1.00, price_out=3.00, quality=3, latency=2),
            ProviderSpec("mock-judge", "mock", "rule-extractor-v1", context_window=ctx * 3,
                         price_in=0.50, price_out=1.50, quality=3, latency=2),
        ]
    specs = [
        ProviderSpec(
            "groq", "openai", os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
            base_url="https://api.groq.com/openai/v1", api_key_env="GROQ_API_KEY",
            context_window=_int("GROQ_CONTEXT", 128_000),
            price_in=_float("GROQ_PRICE_IN", 0.59), price_out=_float("GROQ_PRICE_OUT", 0.79),
            quality=2, latency=1, open_weight=True,
        ),
        ProviderSpec(
            "gemini", "openai", os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key_env="GEMINI_API_KEY",
            context_window=_int("GEMINI_CONTEXT", 1_000_000),
            price_in=_float("GEMINI_PRICE_IN", 0.30), price_out=_float("GEMINI_PRICE_OUT", 2.50),
            quality=3, latency=2,
        ),
        # Three Claude tiers through one key: a cheap extractor, a stronger
        # verifier and the strongest arbiter. Each is a separate entry so the
        # router can keep the verifier and arbiter on a different model.
        ProviderSpec(
            "claude-haiku", "anthropic", os.getenv("CLAUDE_HAIKU_MODEL", "claude-haiku-5-5"),
            api_key_env="ANTHROPIC_API_KEY", context_window=_int("CLAUDE_CONTEXT", 1_000_000),
            price_in=_float("CLAUDE_HAIKU_PRICE_IN", 0.10), price_out=_float("CLAUDE_HAIKU_PRICE_OUT", 0.50),
            quality=2, latency=1, supports_temperature=False,
        ),
        ProviderSpec(
            "claude-sonnet", "anthropic", os.getenv("CLAUDE_SONNET_MODEL", "claude-sonnet-5-5"),
            api_key_env="ANTHROPIC_API_KEY", context_window=_int("CLAUDE_CONTEXT", 1_000_000),
            price_in=_float("CLAUDE_SONNET_PRICE_IN", 2.00), price_out=_float("CLAUDE_SONNET_PRICE_OUT", 10.00),
            quality=3, latency=2, supports_temperature=False,
        ),
        ProviderSpec(
            "claude-opus", "anthropic", os.getenv("CLAUDE_OPUS_MODEL", "claude-opus-5-5"),
            api_key_env="ANTHROPIC_API_KEY", context_window=_int("CLAUDE_CONTEXT", 1_000_000),
            price_in=_float("CLAUDE_OPUS_PRICE_IN", 4.00), price_out=_float("CLAUDE_OPUS_PRICE_OUT", 20.00),
            quality=3, latency=3, supports_temperature=False,
        ),
    ]
    if _bool("OLLAMA_ENABLED", False):
        specs.append(ProviderSpec(
            "ollama", "openai", os.getenv("OLLAMA_MODEL", "qwen2.5:7b"),
            base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
            context_window=_int("OLLAMA_CONTEXT", 32_000),
            price_in=0.0, price_out=0.0, quality=1, latency=3, open_weight=True,
        ))
    return specs


@dataclass(frozen=True)
class Settings:
    database_path: str
    mock_llm: bool
    providers: list[ProviderSpec] = field(default_factory=list)
    allow_fault_injection: bool = True
    demo_password: str = "demo123"
    user_monthly_budget_usd: float = 1.00
    project_budget_usd: float = 20.00
    request_timeout_s: float = 20.0
    max_retries: int = 2
    max_repair_attempts: int = 2
    max_input_chars: int = 200_000
    chunk_tokens: int = 1500
    max_chunks: int = 40
    max_clarification_rounds: int = 3
    circuit_failures: int = 3
    circuit_cooldown_s: float = 60.0
    session_hours: int = 12


def _load_dotenv(path: str = ".env") -> None:
    """Read KEY=value lines from .env without overriding the real environment."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split(" #", 1)[0].strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_settings() -> Settings:
    _load_dotenv()
    mock = _bool("MOCK_LLM", False)
    providers = _providers(mock)
    if not mock and not any(p.available() for p in providers):
        # Not fatal: the app still starts, and every AI step fails with a
        # controlled "AI unavailable" status that the UI shows.
        print("config: WARNING no provider API key is set; set GROQ_API_KEY, "
              "GEMINI_API_KEY or ANTHROPIC_API_KEY, or MOCK_LLM=1 for offline mode")
    return Settings(
        database_path=os.getenv("DATABASE_PATH", "expense_auditor.db"),
        mock_llm=mock,
        providers=providers,
        allow_fault_injection=_bool("ALLOW_FAULT_INJECTION", True),
        demo_password=os.getenv("DEMO_PASSWORD") or "demo123",  # an empty value means the default
        user_monthly_budget_usd=_float("USER_MONTHLY_BUDGET_USD", 1.00),
        project_budget_usd=_float("PROJECT_BUDGET_USD", 20.00),
        request_timeout_s=_float("LLM_TIMEOUT_S", 20.0),
        max_retries=_int("LLM_MAX_RETRIES", 2),
        max_repair_attempts=_int("MAX_REPAIR_ATTEMPTS", 2),
        max_input_chars=_int("MAX_INPUT_CHARS", 200_000),
        chunk_tokens=_int("CHUNK_TOKENS", 1500),
    )
