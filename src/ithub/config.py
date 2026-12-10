"""Application settings, read from ``ITHUB_*`` environment variables."""

from datetime import date
from typing import Any

from pydantic import Field, FilePath, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_KEY_LENGTH = 16


class Settings(BaseSettings):
    """Runtime configuration. ``secret_key`` is only required to serve the web app."""

    model_config = SettingsConfigDict(
        env_prefix="ITHUB_", env_file=None, extra="ignore"
    )

    database_url: str = "sqlite:///./ithub.db"
    secret_key: SecretStr | None = None
    session_max_age: int = Field(default=8 * 60 * 60, gt=0)
    cookie_secure: bool = False
    dispatcher_enabled: bool = True
    dispatch_interval: float = Field(default=1.0, gt=0)
    page_size: int = Field(default=50, gt=0, le=500)

    # Microsoft Graph (Intune / Entra ID). The integration is off until all
    # three credentials are set.
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    graph_client_secret: SecretStr | None = None
    graph_secret_expires: date | None = None
    intune_sync_enabled: bool = True
    intune_sync_interval_hours: float = Field(default=6.0, ge=0.25, le=168)
    intune_refresh_cooldown_minutes: int = Field(default=15, ge=1, le=1440)
    intune_daily_request_budget: int = Field(default=500, ge=10)
    intune_stale_days: int = Field(default=30, ge=1, le=365)
    # Extra CA certificates (PEM) to trust for outgoing HTTPS, on top of the
    # system's: the root CA of a proxy that inspects HTTPS, if there is one.
    ca_file: FilePath | None = None

    @field_validator("graph_secret_expires", "ca_file", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        """docker-compose passes unset optional variables as empty strings."""
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def graph_configured(self) -> bool:
        """Return True when the Graph app credentials are all present."""
        secret = self.graph_client_secret
        return bool(
            self.graph_tenant_id.strip()
            and self.graph_client_id.strip()
            and secret is not None
            and secret.get_secret_value().strip()
        )

    def require_secret_key(self) -> str:
        """Return the secret key; raise RuntimeError if it is missing or too short."""
        if self.secret_key is None:
            raise RuntimeError(
                "ITHUB_SECRET_KEY must be set to run the web application."
            )
        value = self.secret_key.get_secret_value()
        if len(value) < MIN_SECRET_KEY_LENGTH:
            raise RuntimeError(
                f"ITHUB_SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters."
            )
        return value
