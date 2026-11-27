"""Settings read once from the environment, failing at startup when one is missing.

A missing key is a deployment mistake, so the process refuses to start (M1)
instead of answering every request with an error, or with a guessed default.
"""

import os
from dataclasses import dataclass

EXPERIENTIAL_BASE_URL = "https://api.experientiallabs.ai/v1"


class ConfigError(RuntimeError):
    """A required setting is missing or malformed; the message names it."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


@dataclass(frozen=True)
class Settings:
    explabs_api_key: str
    router_model: str
    router_timeout_s: float
    scope_threshold: float
    siliconflow_api_key: str
    siliconflow_base_url: str
    llm_model: str
    # Experiential's free pool model id for the same LLM; empty disables that tier.
    llm_free_model: str
    llm_timeout_s: float

    @classmethod
    def from_env(cls) -> "Settings":
        threshold = float(os.environ.get("SCOPE_THRESHOLD", "0.5"))
        if not 0 < threshold < 1:
            raise ConfigError("SCOPE_THRESHOLD must be between 0 and 1")
        return cls(
            explabs_api_key=_required("EXPLABS_API_KEY"),
            # clef:free is undocumented (ADR 0001); the id is configurable so a
            # change at Experiential is a setting, not a code change.
            router_model=os.environ.get("ROUTER_MODEL", "clef:free"),
            router_timeout_s=float(os.environ.get("ROUTER_TIMEOUT_S", "5")),
            scope_threshold=threshold,
            # SiliconFlow is the tier that must always exist: required, so a missing
            # key stops startup instead of surfacing when the free pool runs out.
            siliconflow_api_key=_required("SILICONFLOW_API_KEY"),
            siliconflow_base_url=os.environ.get(
                "SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"
            ),
            llm_model=os.environ.get("LLM_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
            llm_free_model=os.environ.get("LLM_FREE_MODEL", "").strip(),
            llm_timeout_s=float(os.environ.get("LLM_TIMEOUT_S", "30")),
        )
