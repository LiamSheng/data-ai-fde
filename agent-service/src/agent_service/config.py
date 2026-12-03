"""Settings read once from the environment, failing at startup when one is missing.

A missing key is a deployment mistake, so the process refuses to start (M1)
instead of answering every request with an error, or with a guessed default.
"""

import os
from dataclasses import dataclass

from agent_service.telemetry import LANGFUSE_US

EXPERIENTIAL_BASE_URL = "https://api.experientiallabs.ai/v1"
# [2026-11-29] The scope router calls Google's Decisions API directly, after
# Experiential withdrew clef:free and then charged for clef-flash (ADR 0001).
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
# One definition, read by the service and by evals/run_scope_eval.py, so what is
# evaluated is what runs (M2). Changing it means re-running the scope eval.
DEFAULT_ROUTER_MODEL = "gemini-decision-1"


class ConfigError(RuntimeError):
    """A required setting is missing or malformed; the message names it."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _tracing() -> dict:
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if bool(public) != bool(secret):
        raise ConfigError("set both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY, or neither")
    return {
        "langfuse_public_key": public,
        "langfuse_secret_key": secret,
        "langfuse_base_url": os.environ.get("LANGFUSE_BASE_URL", LANGFUSE_US),
        "trace_environment": os.environ.get("TRACE_ENVIRONMENT", "local"),
    }


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    router_model: str
    router_timeout_s: float
    scope_threshold: float
    siliconflow_api_key: str
    siliconflow_base_url: str
    llm_model: str
    # Experiential's free pool model id for the same LLM; empty disables that tier,
    # and only then is EXPLABS_API_KEY optional.
    llm_free_model: str
    llm_timeout_s: float
    # plan_trip [2026-11-30]: both required, like the router's key. Without them the
    # assistant cannot do its main job, and a startup error says so at once (M1).
    google_maps_api_key: str = ""
    delay_snapshot_path: str = ""
    explabs_api_key: str = ""
    # Tracing [2026-12-03]: optional as a pair. Both keys set -> spans go to Langfuse;
    # neither -> no tracing, said in the startup log and /healthz; one alone is a
    # mistake and stops startup (M1).
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_base_url: str = LANGFUSE_US
    trace_environment: str = "local"

    @property
    def tracing(self) -> bool:
        return bool(self.langfuse_public_key)

    @classmethod
    def from_env(cls) -> "Settings":
        threshold = float(os.environ.get("SCOPE_THRESHOLD", "0.5"))
        if not 0 < threshold < 1:
            raise ConfigError("SCOPE_THRESHOLD must be between 0 and 1")
        llm_free_model = os.environ.get("LLM_FREE_MODEL", "").strip()
        return cls(
            # The router is the gate every message passes (fail-closed), so its key
            # is required like the LLM's.
            gemini_api_key=_required("GEMINI_API_KEY"),
            router_model=os.environ.get("ROUTER_MODEL", DEFAULT_ROUTER_MODEL),
            router_timeout_s=float(os.environ.get("ROUTER_TIMEOUT_S", "5")),
            scope_threshold=threshold,
            # SiliconFlow is the tier that must always exist: required, so a missing
            # key stops startup instead of surfacing when another tier fails.
            siliconflow_api_key=_required("SILICONFLOW_API_KEY"),
            siliconflow_base_url=os.environ.get(
                "SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"
            ),
            llm_model=os.environ.get("LLM_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
            llm_free_model=llm_free_model,
            llm_timeout_s=float(os.environ.get("LLM_TIMEOUT_S", "30")),
            google_maps_api_key=_required("GOOGLE_MAPS_API_KEY"),
            delay_snapshot_path=os.environ.get("DELAY_SNAPSHOT_PATH", "data/delay_snapshot.json"),
            explabs_api_key=_required("EXPLABS_API_KEY") if llm_free_model else "",
            **_tracing(),
        )
