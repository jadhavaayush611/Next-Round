import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    refresh_token: str | None = None
    expires_in: int | None = None


class TokenPayload(BaseModel):
    sub: uuid.UUID | None = None
    typ: str | None = None
    tv: int | None = None

    @field_validator("sub", mode="before")
    @classmethod
    def parse_sub(cls, v: Any) -> uuid.UUID | None:
        if isinstance(v, str):
            try:
                return uuid.UUID(v)
            except ValueError:
                return None
        if isinstance(v, uuid.UUID):
            return v
        return None


class RefreshTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str

    @field_validator("refresh_token", mode="before")
    @classmethod
    def validate_refresh_token(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("refresh_token cannot be empty.")
        return v.strip()


class LogoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str | None = None
    all_sessions: bool = False

    @field_validator("refresh_token", mode="before")
    @classmethod
    def validate_refresh_token(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("refresh_token cannot be empty.")
        return v.strip()
