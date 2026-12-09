from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

_ENV_LOADED = False


def load_env() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    root = Path(__file__).resolve().parents[3]
    env_name = ".env.docker" if Path("/.dockerenv").exists() else ".env.local"
    env_path = root / env_name
    if env_path.exists():
        load_dotenv(env_path, override=False)
    elif (root / ".env").exists():
        load_dotenv(root / ".env", override=False)
    else:
        load_dotenv(override=False)


def _get_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _normalize_embedding_model(model: str) -> str:
    return model.removeprefix("google/")


@dataclass(frozen=True)
class AppSettings:
    app_name: str
    environment: str
    client_dist_path: str


@dataclass(frozen=True)
class LogSettings:
    level: str


@dataclass(frozen=True)
class OtelSettings:
    enabled: bool
    service_name: str
    exporter_otlp_endpoint: str | None
    exporter_otlp_headers: str | None
    exporter_otlp_protocol: str
    excluded_urls: str


@dataclass(frozen=True)
class LLMSettings:
    api_base: str
    api_key: str | None
    generation_model: str
    utility_model: str


@dataclass(frozen=True)
class EmbeddingSettings:
    api_base: str
    api_key: str | None
    seed_demo_data: bool
    model: str
    dimensions: int
    batch_size: int = 64


@dataclass(frozen=True)
class RerankerSettings:
    api_base: str
    api_key: str | None
    model: str


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    user: str
    password: str | None
    db: str


@dataclass(frozen=True)
class QdrantSettings:
    url: str
    evidence_collection: str
    vector_dimensions: int = 768


@dataclass(frozen=True)
class RedisSettings:
    url: str


_DEVELOPMENT_AUTH_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:13000",
    "http://127.0.0.1:13000",
)


@dataclass(frozen=True)
class AuthSettings:
    session_secret: str
    cookie_secure: bool
    session_ttl_seconds: int = 60 * 60 * 24 * 7
    signup_enabled: bool = False
    allowed_origins: tuple[str, ...] = _DEVELOPMENT_AUTH_ORIGINS
    login_attempt_limit: int = 8
    login_window_seconds: int = 900


@dataclass(frozen=True)
class MessagingSettings:
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"
    exchange: str = "jobs"
    dead_letter_exchange: str = "jobs.dead"
    query_admission_enabled: bool = False
    query_global_limit: int | None = None
    query_per_owner_limit: int | None = None
    ingestion_admission_enabled: bool = False
    ingestion_global_limit: int | None = None
    ingestion_per_owner_limit: int | None = None

    def __post_init__(self) -> None:
        if self.query_admission_enabled and (
            self.query_global_limit is None
            or self.query_global_limit <= 0
            or self.query_per_owner_limit is None
            or self.query_per_owner_limit <= 0
        ):
            raise ValueError(
                "enabled Query admission requires positive global and per-owner limits"
            )
        if self.ingestion_admission_enabled and (
            self.ingestion_global_limit is None
            or self.ingestion_global_limit <= 0
            or self.ingestion_per_owner_limit is None
            or self.ingestion_per_owner_limit <= 0
        ):
            raise ValueError(
                "enabled ingestion admission requires positive global and per-owner limits"
            )


_MESSAGING_DEFAULTS = MessagingSettings()


@dataclass(frozen=True)
class IngestionSettings:
    storage_path: str
    max_upload_bytes: int
    retry_attempts: int
    audit_retention_days: int
    job_timeout_seconds: int = 900


@dataclass(frozen=True)
class RateLimitSettings:
    retry_window_seconds: float
    generation_requests_per_minute: int
    utility_requests_per_minute: int
    embedding_requests_per_minute: int
    rerank_requests_per_minute: int
    generation_concurrency: int
    utility_concurrency: int
    embedding_concurrency: int
    rerank_concurrency: int
    generation_reservation_limit: int = 0
    utility_reservation_limit: int = 0
    embedding_reservation_limit: int = 0
    rerank_reservation_limit: int = 0
    generation_query_reserved_limit: int = 0
    utility_query_reserved_limit: int = 0
    embedding_query_reserved_limit: int = 0
    rerank_query_reserved_limit: int = 0
    reservation_ttl_seconds: float = 30.0

    def __post_init__(self) -> None:
        limits = (
            self.generation_reservation_limit,
            self.utility_reservation_limit,
            self.embedding_reservation_limit,
            self.rerank_reservation_limit,
        )
        query_reserves = (
            (self.generation_query_reserved_limit, self.generation_reservation_limit),
            (self.utility_query_reserved_limit, self.utility_reservation_limit),
            (self.embedding_query_reserved_limit, self.embedding_reservation_limit),
            (self.rerank_query_reserved_limit, self.rerank_reservation_limit),
        )
        if any(limit < 0 for limit in limits):
            raise ValueError("AI reservation limits must be zero or positive")
        if any(reserved < 0 or reserved > total for reserved, total in query_reserves):
            raise ValueError(
                "Query-reserved provider slots must be zero or no greater than "
                "the corresponding total reservation limit"
            )
        if self.reservation_ttl_seconds <= 0:
            raise ValueError("AI reservation TTL must be positive")


@dataclass(frozen=True)
class Settings:
    app: AppSettings
    log: LogSettings
    otel: OtelSettings
    llm: LLMSettings
    embeddings: EmbeddingSettings
    reranker: RerankerSettings
    db: DatabaseSettings
    qdrant: QdrantSettings
    redis: RedisSettings
    auth: AuthSettings = field(
        default_factory=lambda: AuthSettings(
            session_secret=secrets.token_urlsafe(32),
            cookie_secure=False,
        )
    )
    messaging: MessagingSettings = field(default_factory=MessagingSettings)
    ingestion: IngestionSettings = field(
        default_factory=lambda: IngestionSettings(
            storage_path="./data/documents",
            max_upload_bytes=25 * 1024 * 1024,
            retry_attempts=3,
            audit_retention_days=7,
        )
    )
    rate_limits: RateLimitSettings = field(
        default_factory=lambda: RateLimitSettings(
            retry_window_seconds=60.0,
            generation_requests_per_minute=20,
            utility_requests_per_minute=60,
            embedding_requests_per_minute=60,
            rerank_requests_per_minute=10,
            generation_concurrency=2,
            utility_concurrency=4,
            embedding_concurrency=4,
            rerank_concurrency=2,
        )
    )


def get_settings() -> Settings:
    load_env()
    environment = os.getenv("APP_ENV", "development")
    session_secret = os.getenv("AUTH_SESSION_SECRET")
    if environment.lower() in {"production", "prod"} and (
        session_secret is None or len(session_secret) < 32
    ):
        raise ValueError(
            "AUTH_SESSION_SECRET must be set to at least 32 characters in production"
        )
    cookie_secure = _get_bool(
        "AUTH_COOKIE_SECURE", environment.lower() in {"production", "prod"}
    )
    if environment.lower() in {"production", "prod"} and not cookie_secure:
        raise ValueError("AUTH_COOKIE_SECURE must be true in production")
    allowed_origins = tuple(
        origin.strip().rstrip("/")
        for origin in os.getenv("AUTH_ALLOWED_ORIGINS", "").split(",")
        if origin.strip()
    )
    if not allowed_origins and environment.lower() not in {"production", "prod"}:
        allowed_origins = _DEVELOPMENT_AUTH_ORIGINS
    if not allowed_origins:
        raise ValueError("AUTH_ALLOWED_ORIGINS must be configured in production")
    if any("*" in origin for origin in allowed_origins):
        raise ValueError(
            "AUTH_ALLOWED_ORIGINS must contain exact origins, not wildcards"
        )
    for origin in allowed_origins:
        parsed_origin = urlsplit(origin)
        if (
            parsed_origin.scheme not in {"http", "https"}
            or not parsed_origin.netloc
            or parsed_origin.path
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            raise ValueError(
                "AUTH_ALLOWED_ORIGINS entries must be exact HTTP(S) origins"
            )
    login_attempt_limit = int(os.getenv("AUTH_LOGIN_ATTEMPT_LIMIT", "8"))
    login_window_seconds = int(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", "900"))
    if login_attempt_limit <= 0 or login_window_seconds <= 0:
        raise ValueError("Authentication rate-limit settings must be positive")
    session_ttl_seconds = int(os.getenv("AUTH_SESSION_TTL_SECONDS", "604800"))
    if session_ttl_seconds <= 0:
        raise ValueError("AUTH_SESSION_TTL_SECONDS must be positive")
    return Settings(
        app=AppSettings(
            app_name=os.getenv("APP_NAME", "Server Scaffold"),
            environment=environment,
            client_dist_path=os.getenv("CLIENT_DIST_PATH", "../client/dist"),
        ),
        log=LogSettings(
            level=os.getenv("LOG_LEVEL", "INFO").upper(),
        ),
        otel=OtelSettings(
            enabled=_get_bool("OTEL_ENABLED", False),
            service_name=os.getenv("OTEL_SERVICE_NAME", "server-scaffold"),
            exporter_otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"),
            exporter_otlp_headers=os.getenv("OTEL_EXPORTER_OTLP_HEADERS"),
            exporter_otlp_protocol=os.getenv(
                "OTEL_EXPORTER_OTLP_PROTOCOL", "grpc"
            ).lower(),
            excluded_urls=os.getenv("OTEL_EXCLUDED_URLS", "/health"),
        ),
        llm=LLMSettings(
            api_base=os.getenv("LLM_API_BASE", "http://optiplex-3020:8081/v1"),
            api_key=os.getenv("LLM_API_KEY"),
            generation_model=os.getenv("GENERATION_MODEL", "gemini-2.5-pro"),
            utility_model=os.getenv("UTILITY_MODEL", "gemini-2.5-flash"),
        ),
        embeddings=EmbeddingSettings(
            api_base=os.getenv(
                "GEMINI_API_BASE", "https://generativelanguage.googleapis.com"
            ),
            api_key=os.getenv("GEMINI_API_KEY"),
            seed_demo_data=_get_bool("SEED_DEMO_DATA", False),
            model=_normalize_embedding_model(
                os.getenv("GEMINI_EMBEDDING_MODEL", "google/gemini-embedding-2")
            ),
            dimensions=int(os.getenv("GEMINI_EMBEDDING_DIMENSIONS", "768")),
            batch_size=int(os.getenv("EMBEDDING_BATCH_SIZE", "64")),
        ),
        reranker=RerankerSettings(
            api_base=os.getenv("RERANKER_API_BASE", "https://api.cohere.com/v2"),
            api_key=os.getenv("RERANKER_API_KEY"),
            model=os.getenv("RERANKER_MODEL", "rerank-english-v3.0"),
        ),
        db=DatabaseSettings(
            host=os.getenv("POSTGRES_HOST", "localhost"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            user=os.getenv("POSTGRES_USER", "evidentrag"),
            password=os.getenv("POSTGRES_PASSWORD", "evidentrag"),
            db=os.getenv("POSTGRES_DB", "evidentrag"),
        ),
        qdrant=QdrantSettings(
            url=os.getenv("QDRANT_URL", "http://localhost:6333"),
            evidence_collection=os.getenv(
                "EVIDENCE_COLLECTION_NAME", "evidentrag_evidence"
            ),
            vector_dimensions=int(os.getenv("GEMINI_EMBEDDING_DIMENSIONS", "768")),
        ),
        redis=RedisSettings(
            url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        ),
        auth=AuthSettings(
            session_secret=session_secret or secrets.token_urlsafe(32),
            cookie_secure=cookie_secure,
            session_ttl_seconds=session_ttl_seconds,
            signup_enabled=_get_bool("AUTH_SIGNUP_ENABLED", False),
            allowed_origins=allowed_origins,
            login_attempt_limit=login_attempt_limit,
            login_window_seconds=login_window_seconds,
        ),
        messaging=MessagingSettings(
            rabbitmq_url=os.getenv("RABBITMQ_URL", _MESSAGING_DEFAULTS.rabbitmq_url),
            exchange=os.getenv("RABBITMQ_JOB_EXCHANGE", _MESSAGING_DEFAULTS.exchange),
            dead_letter_exchange=os.getenv(
                "RABBITMQ_DEAD_LETTER_EXCHANGE",
                _MESSAGING_DEFAULTS.dead_letter_exchange,
            ),
            query_admission_enabled=_get_bool("QUERY_ADMISSION_ENABLED", False),
            query_global_limit=(
                int(os.environ["QUERY_GLOBAL_LIMIT"])
                if os.getenv("QUERY_GLOBAL_LIMIT") is not None
                else None
            ),
            query_per_owner_limit=(
                int(os.environ["QUERY_PER_OWNER_LIMIT"])
                if os.getenv("QUERY_PER_OWNER_LIMIT") is not None
                else None
            ),
            ingestion_admission_enabled=_get_bool("INGESTION_ADMISSION_ENABLED", False),
            ingestion_global_limit=(
                int(os.environ["INGESTION_GLOBAL_LIMIT"])
                if os.getenv("INGESTION_GLOBAL_LIMIT") is not None
                else None
            ),
            ingestion_per_owner_limit=(
                int(os.environ["INGESTION_PER_OWNER_LIMIT"])
                if os.getenv("INGESTION_PER_OWNER_LIMIT") is not None
                else None
            ),
        ),
        ingestion=IngestionSettings(
            storage_path=os.getenv("DOCUMENT_STORAGE_PATH", "./data/documents"),
            max_upload_bytes=int(
                os.getenv("MAX_DOCUMENT_UPLOAD_BYTES", str(25 * 1024 * 1024))
            ),
            retry_attempts=int(os.getenv("DOCUMENT_INGESTION_RETRY_ATTEMPTS", "3")),
            audit_retention_days=int(os.getenv("DOCUMENT_AUDIT_RETENTION_DAYS", "7")),
            job_timeout_seconds=int(
                os.getenv("DOCUMENT_INGESTION_TIMEOUT_SECONDS", "900")
            ),
        ),
        rate_limits=RateLimitSettings(
            retry_window_seconds=float(os.getenv("AI_RETRY_WINDOW_SECONDS", "60")),
            generation_requests_per_minute=int(
                os.getenv("LLM_GENERATION_REQUESTS_PER_MINUTE", "20")
            ),
            utility_requests_per_minute=int(
                os.getenv("LLM_UTILITY_REQUESTS_PER_MINUTE", "60")
            ),
            embedding_requests_per_minute=int(
                os.getenv("EMBEDDING_REQUESTS_PER_MINUTE", "60")
            ),
            rerank_requests_per_minute=int(
                os.getenv("RERANK_REQUESTS_PER_MINUTE", "10")
            ),
            generation_concurrency=int(os.getenv("LLM_GENERATION_CONCURRENCY", "2")),
            utility_concurrency=int(os.getenv("LLM_UTILITY_CONCURRENCY", "4")),
            embedding_concurrency=int(os.getenv("EMBEDDING_CONCURRENCY", "4")),
            rerank_concurrency=int(os.getenv("RERANK_CONCURRENCY", "2")),
            generation_reservation_limit=int(
                os.getenv("LLM_GENERATION_RESERVATION_LIMIT", "0")
            ),
            utility_reservation_limit=int(
                os.getenv("LLM_UTILITY_RESERVATION_LIMIT", "0")
            ),
            embedding_reservation_limit=int(
                os.getenv("EMBEDDING_RESERVATION_LIMIT", "0")
            ),
            rerank_reservation_limit=int(os.getenv("RERANK_RESERVATION_LIMIT", "0")),
            generation_query_reserved_limit=int(
                os.getenv("LLM_GENERATION_QUERY_RESERVED_LIMIT", "0")
            ),
            utility_query_reserved_limit=int(
                os.getenv("LLM_UTILITY_QUERY_RESERVED_LIMIT", "0")
            ),
            embedding_query_reserved_limit=int(
                os.getenv("EMBEDDING_QUERY_RESERVED_LIMIT", "0")
            ),
            rerank_query_reserved_limit=int(
                os.getenv("RERANK_QUERY_RESERVED_LIMIT", "0")
            ),
            reservation_ttl_seconds=float(
                os.getenv("AI_RESERVATION_TTL_SECONDS", "30")
            ),
        ),
    )
