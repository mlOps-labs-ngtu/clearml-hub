import json
import os
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


class JsonConfigSource(PydanticBaseSettingsSource):
    """Reads settings from a JSON file; nested keys are flattened with '_'

    ({"s3": {"bucket": ...}} -> s3_bucket). File path comes from the
    S3GW_CONFIG_FILE environment variable (default: config.json in cwd).
    A missing file yields an empty dict.
    """

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        path = Path(os.environ.get("S3GW_CONFIG_FILE", "config.json"))
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8") as f:
            raw = json.load(f)
        return self._flatten(raw)

    @staticmethod
    def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
        flat: dict[str, Any] = {}
        for key, value in data.items():
            name = f"{prefix}{key}"
            if isinstance(value, dict):
                flat.update(JsonConfigSource._flatten(value, prefix=f"{name}_"))
            else:
                flat[name] = value
        return flat


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="S3GW_", extra="ignore")

    # S3 / RustFS
    s3_endpoint_url: str = ""
    s3_bucket: str = "clearml"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"
    s3_path_style: bool = True
    s3_ensure_bucket: bool = True

    # Server
    host: str = "0.0.0.0"
    port: int = 8081

    # Upload / caching
    max_upload_size_mb: int = 0  # 0 = без лимита
    cache_timeout_sec: int = 300
    disable_browser_caching: bool = False

    # Auth (ClearML token)
    auth_enabled: bool = True
    auth_cookie_names: list[str] = Field(default_factory=lambda: ["clearml_token_basic"])
    auth_tokens_cache_threshold_sec: int = 43200
    api_server_host: str = "http://apiserver:8008"
    service_user_key: str = ""
    service_secret_key: str = ""

    # Redis
    redis_host: str = "redis"
    redis_port: int = 6379
    redis_password: str | None = None

    # CORS
    cors_origins: str = "*"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            JsonConfigSource(settings_cls),
        )