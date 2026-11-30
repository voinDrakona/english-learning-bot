from hashlib import sha256
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)
    bot_token: SecretStr = SecretStr("")
    database_url: SecretStr = SecretStr("")
    llm_base_url: str = "https://foundation-models.api.cloud.ru/v1"
    llm_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("API_KEY", "LLM_API_KEY")
    )
    llm_model: str = "ai-sage/GigaChat3-10B-A1.8B"
    llm_max_tokens: int = Field(2500, ge=256, le=8192)
    llm_temperature: float = Field(0.5, ge=0, le=2)
    llm_top_p: float = Field(0.95, gt=0, le=1)
    # The supplied Cloud.ru sample does not require optional structured-output
    # parameters. Prompt mode keeps that wire contract; JSON is still validated.
    llm_response_format: Literal["prompt", "json_object"] = "prompt"
    app_secret: SecretStr = SecretStr("")
    data_dir: Path = Path("data")
    piper_model: Path = Path("data/voices/en_US-lessac-medium.onnx")
    llm_timeout: float = Field(14, gt=0, le=20)
    tts_timeout: float = Field(14, gt=0, le=15)
    media_timeout: float = Field(20, gt=0, le=23)
    default_timezone: str = "Europe/Samara"

    @field_validator("default_timezone")
    @classmethod
    def valid_timezone(cls, value):
        ZoneInfo(value)
        return value

    @property
    def signing_key(self) -> bytes:
        value = self.app_secret.get_secret_value() or self.bot_token.get_secret_value()
        if not value:
            raise ValueError("BOT_TOKEN or APP_SECRET is required for signing")
        return sha256(value.encode()).digest()

    def require_database(self):
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("Set DATABASE_URL to a postgresql+asyncpg URL")

    def require_bot(self):
        self.require_database()
        if not self.bot_token.get_secret_value():
            raise ValueError("Set BOT_TOKEN in .env")
