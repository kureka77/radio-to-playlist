"""Process-wide PostHog client setup for the FastAPI application."""

import atexit
import os
from functools import lru_cache

import config  # noqa: F401 — load .env before reading PostHog settings
from posthog import Posthog
from pydantic_settings import BaseSettings, SettingsConfigDict


class PostHogSettings(BaseSettings):
    """PostHog settings loaded from the environment."""

    model_config = SettingsConfigDict(env_prefix="POSTHOG_")

    project_token: str | None = None
    host: str | None = None


@lru_cache
def get_posthog_settings() -> PostHogSettings:
    """Return cached PostHog settings for this process."""
    return PostHogSettings()


def initialize_posthog() -> Posthog | None:
    """Create the PostHog client when its required settings are configured."""
    settings = get_posthog_settings()
    if not settings.project_token or not settings.host:
        if os.getenv("DEBUG", "").lower() in {"1", "true", "yes", "on"}:
            missing = "POSTHOG_PROJECT_TOKEN" if not settings.project_token else "POSTHOG_HOST"
            raise RuntimeError(
                f"{missing} variable required by PostHog is missing or un-configured, "
                f"this causes events to be silently missed. This error stops appearing "
                f"once {missing} is configured"
            )
        return None

    client = Posthog(
        settings.project_token,
        host=settings.host,
        enable_exception_autocapture=True,
    )
    atexit.register(client.shutdown)
    return client
