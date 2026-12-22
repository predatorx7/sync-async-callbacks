"""All settings, read from environment variables. This is the only place limits live."""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_INPUT_HMAC_KEY = "dev-only-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # "dev" or "prod". The default is "dev" so that a local run needs no setup.
    # Production must set ENV=prod: "dev" allows the private callback targets
    # in callback_allow_private, callback ports other than 443, and the
    # default input_hmac_key.
    env: str = "dev"
    database_url: str = "postgresql://callbacks:callbacks@localhost:5432/callbacks"
    redis_url: str = "redis://localhost:6379/0"
    # A Redis command waits up to redis_timeout_s for one of redis_pool_max
    # connections, and as long again for the connect and for the reply.
    redis_pool_max: int = 64
    redis_timeout_s: float = 0.25
    db_pool_max: int = 20
    db_pool_wait_s: float = 0.5

    # Callers, seeded at API startup: "name:api_key:webhook_secret;name2:...".
    # Optional limits per caller: ":rate_per_sec:burst:max_outstanding".
    seed_api_keys: str = ""
    # Keys the input hash, so a leaked database can't be used to guess inputs.
    input_hmac_key: str = DEFAULT_INPUT_HMAC_KEY

    # The work
    max_iterations: int = 1_000_000
    # A job costs one rate-limit token per this many iterations, rounded up.
    rate_cost_iterations: int = 100_000
    work_threads: int = 0  # 0 means one per CPU core
    work_executor: str = "thread"  # "thread" or "process"

    # Input limits
    max_body_bytes: int = 64 * 1024
    max_text_chars: int = 4096
    max_url_chars: int = 2048

    # Signup. POST /signup needs no API key, so it's off unless a deployment
    # turns it on. One client address gets signup_burst signups at once, and
    # one more every signup_refill_s seconds. The address is the peer of the
    # connection. Behind a load balancer, start uvicorn with
    # FORWARDED_ALLOW_IPS set to the balancer's addresses, so that the peer
    # is the client from X-Forwarded-For and not the balancer.
    signup_enabled: bool = False
    signup_burst: int = 5
    signup_refill_s: float = 60.0
    # The longest time a rotated key or secret can stay valid.
    max_rotation_overlap_s: int = 7 * 24 * 3600

    # Admission
    sync_slot_wait_s: float = 0.2
    queue_delay_target_s: float = 30.0  # /async answers 429 past this
    gauge_interval_s: float = 1.0

    # Compute worker
    job_batch: int = 10
    job_lease_s: int = 60
    job_max_attempts: int = 5
    # How a queued job reaches the compute worker. "pg": the worker polls the
    # requests table. "cdc": the API also writes an outbox row, Debezium
    # publishes it to Kafka, and the worker consumes the topic.
    job_transport: Literal["pg", "cdc"] = "pg"
    kafka_bootstrap_servers: str = "localhost:9092"
    # "cdc" only: a job that is still queued after this long is claimed from
    # Postgres directly, so a stalled Debezium or Kafka delays jobs but never
    # strands them.
    cdc_fallback_after_s: float = 30.0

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


def check_startup_settings(settings: Settings) -> None:
    """Refuses to start outside dev with a secret that's still the public default.

    Every process calls this once, before it does any work.

    Raises:
        RuntimeError: ``env`` isn't ``dev`` and ``input_hmac_key`` has its default value.
    """
    if settings.env != "dev" and settings.input_hmac_key == DEFAULT_INPUT_HMAC_KEY:
        raise RuntimeError(
            "INPUT_HMAC_KEY still has its default value. Set it to a secret value "
            "of your own, or set ENV=dev for a local run."
        )
