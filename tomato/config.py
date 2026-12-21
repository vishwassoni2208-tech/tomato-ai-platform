import os


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DB_PATH = os.getenv("TOMATO_DB_PATH", "/data/tomato.db")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "dev-admin-change-me")
EVAL_HOOKS_ENABLED = env_bool("EVAL_HOOKS_ENABLED", True)
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "900"))
CACHE_SIMILARITY_THRESHOLD = float(os.getenv("CACHE_SIMILARITY_THRESHOLD", "0.94"))
MAX_RETRIES = int(os.getenv("PROVIDER_RETRIES", "2"))
PROVIDER_TIMEOUT_SECONDS = float(os.getenv("PROVIDER_TIMEOUT_SECONDS", "25"))

OPENAI_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_URL = os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-3-5-haiku-latest")

REAL_PROVIDERS = [p for p, key in (("openai", OPENAI_KEY), ("anthropic", ANTHROPIC_KEY)) if key]
PROVIDERS = REAL_PROVIDERS + ["mock", "mock-fallback"]

MODEL_INFO = {
    "openai": {"model": OPENAI_MODEL, "input_per_million_inr": 12.0, "output_per_million_inr": 48.0, "speed": 2, "quality": 3},
    "anthropic": {"model": ANTHROPIC_MODEL, "input_per_million_inr": 10.0, "output_per_million_inr": 50.0, "speed": 3, "quality": 3},
    "mock": {"model": "tomato-mock-v1", "input_per_million_inr": 0.0, "output_per_million_inr": 0.0, "speed": 4, "quality": 1},
    "mock-fallback": {"model": "tomato-mock-v1", "input_per_million_inr": 0.0, "output_per_million_inr": 0.0, "speed": 3, "quality": 1},
}
