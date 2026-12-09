from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://eventhub:eventhub@localhost:5432/eventhub"
    redis_url: str = "redis://localhost:6379/0"

    jwt_secret: str = "dev-only-insecure-jwt-secret-set-JWT_SECRET-in-prod"
    jwt_expires_seconds: int = 3600

    # Used to build password reset links and poster URLs.
    public_base_url: str = "http://localhost:8000"
    upload_dir: str = "uploads"

    # Empty smtp_host: emails are logged instead of sent.
    smtp_host: str = ""
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = "EventHub <no-reply@eventhub.local>"


settings = Settings()
