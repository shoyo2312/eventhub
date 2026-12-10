from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://eventhub:eventhub@localhost:5432/eventhub"
    redis_url: str = "redis://localhost:6379/0"

    app_env: Literal["development", "production"] = "development"

    # No default: a secret published in the repo would let anyone sign admin tokens.
    jwt_secret: str = Field(min_length=32)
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

    # Waiting room (US-31): customers let in per second, per show. Tune to what holds can absorb.
    queue_admit_per_second: int = Field(default=20, gt=0)
    # How long public pages (show list, event page, seat map) are served from Redis. 0 disables.
    cache_ttl_seconds: int = 2

    # SePay (docs.sepay.vn). An empty webhook secret rejects every webhook.
    sepay_webhook_secret: str = ""
    # Empty: reconciliation cannot ask SePay, so overdue payments are only extended, then expired.
    sepay_api_token: str = ""
    sepay_api_url: str = "https://my.sepay.vn/userapi"
    # The bank account customers transfer to. bank_code is a vietqr.app bank code or short name.
    bank_code: str = "MBBank"
    bank_account_number: str = ""
    bank_account_name: str = "EVENTHUB"

    @model_validator(mode="after")
    def _production_needs_payment_settings(self):
        # Without these, webhooks are rejected and reconciliation expires paid orders unchecked.
        required = ("sepay_webhook_secret", "sepay_api_token", "bank_account_number")
        missing = [name.upper() for name in required if not getattr(self, name)]
        if self.app_env == "production" and missing:
            raise ValueError(f"APP_ENV=production requires {', '.join(missing)}")
        return self


settings = Settings()
