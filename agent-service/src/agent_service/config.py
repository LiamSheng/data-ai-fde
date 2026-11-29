"""Settings read once from the environment, failing at startup when one is missing.

A missing key is a deployment mistake, so the process refuses to start (M1)
instead of answering every request with an error, or with a guessed default.
"""

import os
from dataclasses import dataclass

EXPERIENTIAL_BASE_URL = "https://api.experientiallabs.ai/v1"
# [2026-11-29] clef:free was withdrawn from this key (403 model_not_granted; GET
# /v1/models lists only clef-flash). One definition, read by the service and by
# evals/run_scope_eval.py, so what is evaluated is what runs (M2). Changing it
# means re-running the scope eval (ADR 0001).
DEFAULT_ROUTER_MODEL = "clef-flash"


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
            # Configurable so a change at Experiential is a setting, not a code change.
            router_model=os.environ.get("ROUTER_MODEL", DEFAULT_ROUTER_MODEL),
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
