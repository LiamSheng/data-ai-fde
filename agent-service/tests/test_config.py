"""Settings refuse to start without the keys every request depends on."""

import pytest

from agent_service.config import DEFAULT_ROUTER_MODEL, ConfigError, Settings

REQUIRED = {"GEMINI_API_KEY": "x", "SILICONFLOW_API_KEY": "y", "GOOGLE_MAPS_API_KEY": "z"}


@pytest.fixture
def env(monkeypatch):
    for name in (*REQUIRED, "EXPLABS_API_KEY", "SCOPE_THRESHOLD", "LLM_FREE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def test_defaults_when_only_the_keys_are_set(env):
    settings = Settings.from_env()
    assert settings.router_model == DEFAULT_ROUTER_MODEL == "gemini-decision-1"
    assert settings.scope_threshold == 0.5
    assert settings.llm_free_model == ""  # free LLM tier off unless configured
    assert settings.explabs_api_key == ""  # and then Experiential is not needed


def test_the_free_llm_tier_needs_the_experiential_key(env):
    env.setenv("LLM_FREE_MODEL", "some-free-model")
    with pytest.raises(ConfigError, match="EXPLABS_API_KEY"):
        Settings.from_env()


@pytest.mark.parametrize("missing", list(REQUIRED))
def test_a_missing_key_stops_startup_and_names_it(env, missing):
    env.delenv(missing)
    with pytest.raises(ConfigError, match=missing):
        Settings.from_env()


@pytest.mark.parametrize("value", ["0", "1", "1.5"])
def test_a_threshold_outside_zero_and_one_is_refused(env, value):
    env.setenv("SCOPE_THRESHOLD", value)
    with pytest.raises(ConfigError, match="SCOPE_THRESHOLD"):
        Settings.from_env()
