from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    model_config = ConfigDict(env_file=".env", hide_input_in_errors=True)

    host: str = "0.0.0.0"
    port: int = 8000

    # LLM Settings
    llm_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: Optional[str] = None
    llm_temperature: float = 0.0
    llm_timeout: float = 60.0

    # Docker Sandbox Settings
    docker_sandbox_enabled: bool = False
    docker_image: str = "agentic-code-review-sandbox:latest"
    docker_cpu_limit: float = 1.0
    docker_memory_limit: str = "512m"
    docker_pids_limit: int = 128
    docker_timeout_seconds: int = 60
    docker_output_limit: int = 50000

    github_enabled: bool = False
    github_app_id: Optional[Annotated[int, Field(gt=0, le=2**63 - 1)]] = None
    github_app_private_key_file: Optional[Path] = None
    github_webhook_secret: Optional[SecretStr] = None
    github_api_version: str = Field(default="2026-03-10", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    github_allowed_repository_ids: frozenset[Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]] = frozenset()
    github_webhook_max_bytes: int = Field(default=1_048_576, ge=1, le=25 * 1024 * 1024)
    github_runtime_mode: Literal["disabled"] = "disabled"
    github_publish_mode: Literal["dry_run"] = "dry_run"
    database_url: Optional[SecretStr] = None
    github_review_policy_version: int = Field(default=1, ge=1, le=2**31 - 1)
    github_delivery_replay_days: int = Field(default=30, ge=1, le=365)
    github_job_max_attempts: int = Field(default=5, ge=1, le=20)

    @field_validator("github_app_id", mode="before")
    @classmethod
    def validate_github_app_id(cls, value):
        if value is not None and type(value) is not int and not (
            isinstance(value, str) and value.isascii() and value.isdecimal()
        ):
            raise ValueError("Expected a numeric GitHub App ID")
        return value

    def github_configured(self) -> bool:
        secret = self.github_webhook_secret
        return bool(
            self.github_app_id
            and self.github_app_private_key_file
            and self.github_allowed_repository_ids
            and secret
            and secret.get_secret_value().strip()
        )


settings = Settings()
