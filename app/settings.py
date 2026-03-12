import re
from datetime import timedelta
from typing import Any, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Loads environment variables from the .env file."""
    LOG_LEVEL: Optional[str] = 'INFO'
    AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT: str
    AZURE_DOCUMENT_INTELLIGENCE_KEY: str
    # --- Authentication Settings ---
    # SAML Auth
    AUTH_API_URL: Optional[str]
    AUTH_RESOURCE_ID: Optional[str]
    AUTH_RESOURCE_SECRET: Optional[str]
    # Auth using API Key
    API_SECRET_KEY: Optional[str]
    OPENAI_API_KEY: str = None
    # Blob
    AZURE_STORAGE_ACCOUNT_URL: str
    # The name of the container holding your configuration file.
    AZURE_STORAGE_CONTAINER_NAME: str
    # Can be set in .env with values like "300s", "5m", "1h", or "1d".
    CONFIG_REFRESH_INTERVAL: timedelta = timedelta(minutes=5)
    @field_validator('CONFIG_REFRESH_INTERVAL', mode='before')
    @classmethod
    def parse_human_readable_duration(cls, value: str) -> timedelta:
        if isinstance(value, timedelta):
            return value
        if not isinstance(value, str):
            raise ValueError('Invalid timedelta format')
        value = value.lower().strip().strip("'\"")
        match = re.match(r'^(\d+)\s*(s|m|h|d)$', value)
        if not match:
            raise ValueError(f"Invalid duration format: '{value}'. Use 's', 'm', 'h', or 'd'.")

        num, unit = match.groups()
        num = int(num)

        if unit == 's':
            return timedelta(seconds=num)
        elif unit == 'm':
            return timedelta(minutes=num)
        elif unit == 'h':
            return timedelta(days=num)
        elif unit == 'd':
            return timedelta(days=num)
    # Testing Credentials
    AZURE_TENANT_ID: Optional[str] = None
    AZURE_CLIENT_ID: str
    AZURE_CLIENT_SECRET: Optional[str] = None
    @field_validator('AZURE_TENANT_ID', 'AZURE_CLIENT_ID', 'AZURE_CLIENT_SECRET', mode='before')
    @classmethod
    def strip_quotes_from_strings(cls, value: Any) -> Optional[str]:
        if isinstance(value, str):
            return value.strip().strip("'\"")
        return value
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()

