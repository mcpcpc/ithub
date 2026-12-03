"""Application settings, read from ``ITHUB_*`` environment variables."""

from pydantic import Field, SecretStr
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
