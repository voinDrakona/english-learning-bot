import pytest

from english_bot.config import Settings


@pytest.fixture(autouse=True)
def clear_keys(monkeypatch):
    for name in ("API_KEY", "LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_cloudru_defaults():
    config = Settings(_env_file=None)
    assert config.llm_base_url == "https://foundation-models.api.cloud.ru/v1"
    assert config.llm_model == "ai-sage/GigaChat3-10B-A1.8B"


@pytest.mark.parametrize("name", ["API_KEY", "LLM_API_KEY"])
def test_key_from_environment(name, monkeypatch):
    monkeypatch.setenv(name, "sample-only-not-a-key")
    config = Settings(_env_file=None)
    assert config.llm_api_key.get_secret_value() == "sample-only-not-a-key"
    assert "sample-only-not-a-key" not in repr(config)


def test_key_from_dotenv(tmp_path):
    path = tmp_path / ".env"
    path.write_text("API_KEY=sample-file-key\n")
    config = Settings(_env_file=path)
    assert config.llm_api_key.get_secret_value() == "sample-file-key"


def test_explicit_legacy_field_still_accepted():
    config = Settings(_env_file=None, llm_api_key="test-explicit")
    assert config.llm_api_key.get_secret_value() == "test-explicit"
