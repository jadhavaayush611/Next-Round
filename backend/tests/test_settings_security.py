import pytest
from pydantic import ValidationError

from app.config.settings import (
    _DEFAULT_DEV_JWT_SECRET,
    Settings,
)


def _isolated_settings(monkeypatch: pytest.MonkeyPatch, **kwargs: str) -> Settings:
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "env",
    ["development", "dev", "local", "test", "testing", " DEVELOPMENT ", "Testing"],
)
def test_jwt_security_allows_default_secret_in_dev_and_test_envs(
    monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    s = _isolated_settings(monkeypatch, ENVIRONMENT=env)
    assert s.JWT_SECRET == _DEFAULT_DEV_JWT_SECRET


@pytest.mark.parametrize("env", ["development", "production", "staging"])
@pytest.mark.parametrize("empty_secret", ["", "   ", "\t\n"])
def test_jwt_security_rejects_empty_secret_in_every_environment(
    monkeypatch: pytest.MonkeyPatch, env: str, empty_secret: str
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _isolated_settings(monkeypatch, ENVIRONMENT=env, JWT_SECRET=empty_secret)
    assert "must not be empty" in str(exc_info.value)


@pytest.mark.parametrize("env", ["production", "prod", "staging", "PRODUCTION", ""])
@pytest.mark.parametrize(
    "placeholder",
    [
        "dev_secret_key_change_in_production_123456789",
        "change_me_in_production_jwt_secret_key_123456789",
        "88af2db432a13b6329ad4f828a2a8909477b73cdb6c31bf094a4c519280d5d1c",
    ],
)
def test_jwt_security_rejects_known_placeholders_outside_dev_and_never_leaks_secret(
    monkeypatch: pytest.MonkeyPatch, env: str, placeholder: str
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        _isolated_settings(monkeypatch, ENVIRONMENT=env, JWT_SECRET=placeholder)
    err_text = str(exc_info.value)
    assert "placeholder" in err_text
    assert placeholder not in err_text


@pytest.mark.parametrize("env", ["production", "staging"])
def test_jwt_security_rejects_short_secret_outside_dev_and_never_leaks_secret(
    monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    short_secret = "too-short-secret-value-123"
    with pytest.raises(ValidationError) as exc_info:
        _isolated_settings(monkeypatch, ENVIRONMENT=env, JWT_SECRET=short_secret)
    err_text = str(exc_info.value)
    assert "at least 32 characters" in err_text
    assert short_secret not in err_text


@pytest.mark.parametrize("env", ["production", "staging"])
def test_jwt_security_accepts_strong_secret_in_production(
    monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    strong_secret = "a" * 32 + "-unique-prod-signing-key"
    s = _isolated_settings(monkeypatch, ENVIRONMENT=env, JWT_SECRET=strong_secret)
    assert s.JWT_SECRET == strong_secret
