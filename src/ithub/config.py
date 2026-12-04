"""Application settings, read from ``ITHUB_*`` environment variables."""

from pydantic import Field, SecretStr, model_validator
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

    # Intune connectivity (Microsoft Graph). The feature is off until the
    # tenant, client ID and client secret are set; each org lists its own
    # Intune groups in Admin → Orgs.
    graph_tenant_id: str = ""
    graph_client_id: str = ""
    graph_client_secret: SecretStr | None = None
    intune_device_id_field: str = ""
    intune_cache_seconds: int = Field(default=300, ge=0, le=86_400)
    intune_fresh_hours: int = Field(default=24, gt=0, le=24 * 30)
    intune_stale_days: int = Field(default=7, gt=0, le=365)

    @model_validator(mode="after")
    def _stale_after_fresh(self) -> "Settings":
        if self.intune_stale_days * 24 <= self.intune_fresh_hours:
            raise ValueError(
                "ITHUB_INTUNE_STALE_DAYS must be longer than ITHUB_INTUNE_FRESH_HOURS."
            )
        return self

    @property
    def graph_configured(self) -> bool:
        """Return True when every setting the Intune connection needs is present."""
        return bool(
            self.graph_tenant_id.strip()
            and self.graph_client_id.strip()
            and self.graph_client_secret
            and self.graph_client_secret.get_secret_value()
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
