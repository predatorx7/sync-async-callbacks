"""All settings, read from environment variables. This is the only place limits live."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # "dev" or "prod"
    database_url: str = "postgresql://callbacks:callbacks@localhost:5432/callbacks"
    redis_url: str = "redis://localhost:6379/0"
    db_pool_max: int = 20
    db_pool_wait_s: float = 0.5

    # Callers, seeded at API startup: "name:api_key:webhook_secret;name2:...".
    # Optional limits per caller: ":rate_per_sec:burst:max_outstanding".
    seed_api_keys: str = ""
    # Keys the input hash, so a leaked database can't be used to guess inputs.
    input_hmac_key: str = "dev-only-change-me"

    # The work
    max_iterations: int = 1_000_000
    work_threads: int = 0  # 0 means one per CPU core
    work_executor: str = "thread"  # "thread" or "process"

    # Input limits
    max_body_bytes: int = 64 * 1024
    max_text_chars: int = 4096
    max_url_chars: int = 2048

    # Admission
    sync_slot_wait_s: float = 0.2
    queue_delay_target_s: float = 30.0  # /async answers 429 past this
    gauge_interval_s: float = 1.0

    # Compute worker
    job_batch: int = 10
    job_lease_s: int = 60
    job_max_attempts: int = 5

    # Delivery worker
    delivery_concurrency: int = 100
    delivery_batch: int = 50
    delivery_host_cap: int = 20
    delivery_lease_s: int = 60
    callback_connect_timeout_s: float = 3.0
    callback_total_timeout_s: float = 10.0
    callback_max_response_bytes: int = 4096
    retry_base_s: float = 5.0
    retry_cap_s: float = 4 * 3600
    retry_deadline_s: float = 24 * 3600
    retry_max_attempts: int = 30
    # Dev only: private "host:port" targets that callbacks may reach,
    # comma-separated. Leave empty in production.
    callback_allow_private: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
