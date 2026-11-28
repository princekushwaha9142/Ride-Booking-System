from functools import lru_cache
from typing import Literal
from decimal import Decimal
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env also holds POSTGRES_* keys used only by Docker
    )

    project_name: str = "Ride Booking System"
    environment: Literal["local", "test", "production"] = "local"
    log_level: str = "INFO"

    database_url: str
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: int = 30

    redis_url: str = "redis://localhost:6379/0"

    secret_key: str = Field(min_length=32)  # signing key for JWTs
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7

    # ILLUSTRATIVE PLACEHOLDER values for a learning project. They are NOT real
    fare_currency: str = Field(default="INR", min_length=3, max_length=3)
    fare_base: Decimal = Field(default=Decimal("30.00"), ge=0)
    fare_per_km: Decimal = Field(default=Decimal("12.00"), ge=0)
    fare_per_minute: Decimal = Field(default=Decimal("1.50"), ge=0)
    fare_minimum: Decimal = Field(default=Decimal("50.00"), ge=0)
    fare_booking_fee: Decimal = Field(default=Decimal("5.00"), ge=0)
    fare_tax_rate: Decimal = Field(default=Decimal("0.05"), ge=0, le=1)
    fare_cancellation_fee: Decimal = Field(default=Decimal("30.00"), ge=0)

    # Assumption (not measured): average speed used to ESTIMATE trip duration
    # from straight-line distance. Replace with real routing data later.
    avg_speed_kmh: Decimal = Field(default=Decimal("30"), gt=0)
    ride_min_distance_km: Decimal = Field(default=Decimal("0.1"), ge=0)
    ride_max_distance_km: Decimal = Field(default=Decimal("100"), gt=0)


    @model_validator(mode="after")
    def _reject_placeholder_secret_in_production(self) -> "Settings":
        if self.environment == "production" and self.secret_key.startswith("replace_me"):
            raise ValueError("SECRET_KEY must be a real random value in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()