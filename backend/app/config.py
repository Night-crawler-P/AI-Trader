from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = Field(default="local")
    api_prefix: str = Field(default="/api/v1")

    database_url: str = Field(..., alias="DATABASE_URL")

    ai_provider: str = Field(default="ollama", alias="AI_PROVIDER")
    ollama_url: str = Field(default="http://localhost:11434", alias="OLLAMA_URL")
    ollama_model: str = Field(default="qwen2.5:7b", alias="OLLAMA_MODEL")
    ai_temperature: float = Field(default=0.2, alias="AI_TEMPERATURE")

    scheduler_enabled: bool = Field(default=False, alias="SCHEDULER_ENABLED")

