"""Environment settings: credentials and deployment wiring. Behaviour lives in config/*.yaml."""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Where the monitoring config and the event database live.
    ainews_config: Path = Path("config/monitoring.yaml")
    ainews_db_path: Path = Path("data/ainews.db")
    ainews_log_level: str = "INFO"
    # The code revision this build runs (a commit SHA), shown on /healthz; set by the image build.
    ainews_revision: str = "unknown"

    # changedetection.io. The API key is in its UI under Settings -> API, or run
    # scripts/bootstrap-changedetection-key.sh under docker compose.
    changedetection_url: str = "http://localhost:5000"
    changedetection_api_key: SecretStr | None = None

    # X API v2, app-only auth. From the X Developer Console -> your app -> Keys and tokens.
    x_bearer_token: SecretStr | None = None
    x_api_base_url: str = "https://api.x.com"

    # ntfy, for the morning push. The token is only for a server that requires one.
    ntfy_url: str | None = None
    ntfy_topic: str | None = None
    ntfy_token: SecretStr | None = None
    # The reader's public address; the push links to {this}/digest/<date>.
    ainews_public_url: str | None = None
    # A username and password for every page of the reader (HTTP Basic), needed once it is served
    # beyond a private network; with either unset the reader asks for none.
    ainews_reader_user: str | None = None
    ainews_reader_password: SecretStr | None = None

    # Analytics for the reader, off unless set: a folder holding `kit.js` (and any `config.json`
    # it reads). Every page then loads /<folder name>/kit.js; a `privacy.html` there is /privacy,
    # linked from the footer. Nothing is sent anywhere by ainews itself.
    ainews_analytics_dir: Path | None = None

    # DeepSeek, for the morning brief and the papers' plain-English explanations. Never logged.
    deepseek_api_key: SecretStr | None = None

    @property
    def changedetection_enabled(self) -> bool:
        key = self.changedetection_api_key
        return bool(key and key.get_secret_value())

    @property
    def x_enabled(self) -> bool:
        return bool(self.x_bearer_token and self.x_bearer_token.get_secret_value())

    @property
    def ntfy_enabled(self) -> bool:
        return bool(self.ntfy_url and self.ntfy_topic)

    @property
    def deepseek_enabled(self) -> bool:
        return bool(self.deepseek_api_key and self.deepseek_api_key.get_secret_value())
