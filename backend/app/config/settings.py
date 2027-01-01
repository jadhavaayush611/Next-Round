import json
from typing import Any

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_DEV_JWT_SECRET = "dev_secret_key_change_in_production_123456789"
_KNOWN_PLACEHOLDER_JWT_SECRETS = frozenset(
    {
        _DEFAULT_DEV_JWT_SECRET,
        "change_me_in_production_jwt_secret_key_123456789",
        "88af2db432a13b6329ad4f828a2a8909477b73cdb6c31bf094a4c519280d5d1c",
    }
)
_DEV_TEST_ENVIRONMENTS = frozenset({"development", "dev", "local", "test", "testing"})
_MIN_PROD_JWT_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    PROJECT_NAME: str = "NextRound API"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # CORS
    BACKEND_CORS_ORIGINS: list[str] | str = []

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            if not v.strip():
                return []
            if v.startswith("[") and v.endswith("]"):
                try:
                    res = json.loads(v)
                    if isinstance(res, list):
                        return [str(item) for item in res]
                except Exception:
                    pass
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, list):
            return [str(item) for item in v]
        return []

    # Database
    POSTGRES_SERVER: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "nextround_user"
    POSTGRES_PASSWORD: str = "nextround_password"
    POSTGRES_DB: str = "nextround_db"
    DATABASE_URL: str | None = None

    @property
    def sqlalchemy_database_url(self) -> str:
        if self.DATABASE_URL:
            url = self.DATABASE_URL
            if url.startswith("postgresql://"):
                url = url.replace("postgresql://", "postgresql+psycopg://", 1)
            return url
        return f"postgresql+psycopg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    # Security
    JWT_SECRET: str = "dev_secret_key_change_in_production_123456789"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # Auth Rate Limiting (Phase 7.3B)
    AUTH_RATE_LIMIT_ENABLED: bool = True
    AUTH_RATE_LIMIT_WINDOW_SECONDS: int = 60
    AUTH_LOGIN_IP_MAX_ATTEMPTS: int = 20
    AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS: int = 10
    AUTH_REGISTER_IP_MAX_ATTEMPTS: int = 10
    AUTH_REFRESH_IP_MAX_ATTEMPTS: int = 30
    AUTH_REFRESH_TOKEN_MAX_ATTEMPTS: int = 15
    TRUST_PROXY_HEADERS: bool = False
    TRUSTED_PROXY_COUNT: int = 1

    # Storage & Uploads
    STORAGE_LOCAL_ROOT: str = "uploads"
    MAX_UPLOAD_SIZE_BYTES: int = 5 * 1024 * 1024  # 5 MB
    ALLOWED_RESUME_EXTENSIONS: list[str] = [".pdf", ".docx"]
    ALLOWED_RESUME_MIME_TYPES: list[str] = [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ]

    # GitHub Evidence Collection
    GITHUB_API_BASE_URL: str = "https://api.github.com"
    GITHUB_API_TOKEN: str | None = None
    GITHUB_REQUEST_TIMEOUT_SECONDS: float = 10.0
    GITHUB_MAX_README_BYTES: int = 32768  # 32 KB bounded README text extraction
    GITHUB_MAX_RESPONSE_BYTES: int = 512 * 1024  # 512 KB bounded raw response body

    # Evaluation Worker (Milestone 4.3b.2)
    EVALUATION_WORKER_ENABLED: bool = False
    EVALUATION_WORKER_POLL_INTERVAL_SECONDS: float = 2.0
    EVALUATION_WORKER_LEASE_DURATION_SECONDS: int = 300
    EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS: float = 60.0
    EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS: float = 10.0
    EVALUATION_WORKER_BACKOFF_BASE_SECONDS: int = 5
    EVALUATION_WORKER_REAP_INTERVAL_SECONDS: float = 60.0

    @model_validator(mode="after")
    def validate_jwt_security(self) -> "Settings":
        secret = self.JWT_SECRET.strip()
        if not secret:
            raise ValueError("JWT_SECRET must not be empty.")
        env = self.ENVIRONMENT.strip().lower()
        if env not in _DEV_TEST_ENVIRONMENTS:
            if secret in _KNOWN_PLACEHOLDER_JWT_SECRETS:
                raise ValueError(
                    "JWT_SECRET must not use a default or example placeholder outside "
                    "development/test environments."
                )
            if len(secret) < _MIN_PROD_JWT_SECRET_LENGTH:
                raise ValueError(
                    f"JWT_SECRET must be at least {_MIN_PROD_JWT_SECRET_LENGTH} characters "
                    "outside development/test environments."
                )
        return self

    @model_validator(mode="after")
    def validate_evaluation_worker_settings(self) -> "Settings":
        if self.EVALUATION_WORKER_POLL_INTERVAL_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_POLL_INTERVAL_SECONDS must be strictly positive."
            )
        if self.EVALUATION_WORKER_LEASE_DURATION_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_LEASE_DURATION_SECONDS must be strictly positive."
            )
        if self.EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS must be strictly positive."
            )
        if (
            self.EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS
            >= self.EVALUATION_WORKER_LEASE_DURATION_SECONDS
        ):
            raise ValueError(
                "EVALUATION_WORKER_HEARTBEAT_INTERVAL_SECONDS must be strictly less than "
                "EVALUATION_WORKER_LEASE_DURATION_SECONDS."
            )
        if self.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS must be strictly positive."
            )
        if self.EVALUATION_WORKER_BACKOFF_BASE_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_BACKOFF_BASE_SECONDS must be strictly positive."
            )
        if self.EVALUATION_WORKER_REAP_INTERVAL_SECONDS <= 0:
            raise ValueError(
                "EVALUATION_WORKER_REAP_INTERVAL_SECONDS must be strictly positive."
            )
        return self

    @model_validator(mode="after")
    def validate_rate_limit_settings(self) -> "Settings":
        if self.AUTH_RATE_LIMIT_WINDOW_SECONDS <= 0:
            raise ValueError("AUTH_RATE_LIMIT_WINDOW_SECONDS must be positive.")
        for field_name in (
            "AUTH_LOGIN_IP_MAX_ATTEMPTS",
            "AUTH_LOGIN_ACCOUNT_MAX_ATTEMPTS",
            "AUTH_REGISTER_IP_MAX_ATTEMPTS",
            "AUTH_REFRESH_IP_MAX_ATTEMPTS",
            "AUTH_REFRESH_TOKEN_MAX_ATTEMPTS",
            "TRUSTED_PROXY_COUNT",
        ):
            if getattr(self, field_name) <= 0:
                raise ValueError(f"{field_name} must be positive.")
        return self

    @model_validator(mode="after")
    def validate_production_jwt_secret(self) -> "Settings":
        if self.ENVIRONMENT == "production":
            if (
                not self.JWT_SECRET
                or self.JWT_SECRET == "dev_secret_key_change_in_production_123456789"
                or self.JWT_SECRET == "change_me_in_production_jwt_secret_key_12345"
            ):
                raise ValueError(
                    "JWT_SECRET must be configured with a secure custom secret in production mode."
                )
        return self


settings = Settings()
