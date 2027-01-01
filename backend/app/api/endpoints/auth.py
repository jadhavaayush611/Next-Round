from fastapi import APIRouter, Depends, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.core.rate_limit import (
    enforce_login_rate_limit,
    enforce_refresh_rate_limit,
    enforce_register_rate_limit,
)
from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.token import LogoutRequest, RefreshTokenRequest, Token
from app.schemas.user import PasswordChangeRequest, UserCreate, UserResponse
from app.services.user import UserService

router = APIRouter()


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(enforce_register_rate_limit)],
)
def register(user_in: UserCreate, db: Session = Depends(get_db)) -> UserResponse:
    """
    Register a new student account.
    Validates input and issues a new user record.
    """
    user_service = UserService(db)
    user = user_service.register_user(user_in)
    return UserResponse.model_validate(user)


@router.post(
    "/login",
    response_model=Token,
    dependencies=[Depends(enforce_login_rate_limit)],
)
def login(
    form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)
) -> Token:
    """
    Standard OAuth2 password flow login.
    Validates credentials and returns Bearer access and refresh tokens.
    """
    user_service = UserService(db)
    return user_service.authenticate_user(form_data.username, form_data.password)


@router.post(
    "/refresh",
    response_model=Token,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(enforce_refresh_rate_limit)],
)
def refresh_token(payload: RefreshTokenRequest, db: Session = Depends(get_db)) -> Token:
    """Exchange a valid opaque refresh token for a rotated access/refresh token pair."""
    user_service = UserService(db)
    return user_service.refresh_access_token(payload.refresh_token)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    payload: LogoutRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Revoke a single refresh token or all active sessions for the authenticated user."""
    user_service = UserService(db)
    user_service.logout(current_user, payload)


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(
    payload: PasswordChangeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Change the authenticated user's password and invalidate all prior sessions."""
    user_service = UserService(db)
    user_service.change_password(current_user, payload)
