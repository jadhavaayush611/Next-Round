from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.db.session import get_db
from app.models.user import User
from app.repositories.user import UserRepository
from app.schemas.token import TokenPayload

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login")

REVIEWER_ROLES: frozenset[str] = frozenset({"reviewer", "admin"})


def get_current_user(
    token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)
) -> User:
    """
    Dependency to validate JWT tokens and fetch the corresponding User model.
    Raises 401 Unauthorized for invalid/expired tokens.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM]
        )
        user_id = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        token_payload = TokenPayload(
            sub=user_id,
            typ=payload.get("typ"),
            tv=payload.get("tv"),
        )
        if token_payload.sub is None or token_payload.typ != "access":
            raise credentials_exception
        if token_payload.tv is None:
            raise credentials_exception
    except (JWTError, ValueError):
        raise credentials_exception from None

    user_repo = UserRepository(db)
    user = user_repo.get(token_payload.sub)
    if user is None or not user.is_active or token_payload.tv != user.token_version:
        raise credentials_exception
    return user


def require_reviewer(current_user: User = Depends(get_current_user)) -> User:
    """
    Dependency enforcing that the authenticated, active user holds a reviewer or admin role.
    Raises 403 Forbidden for all other roles while preserving 401 checks from get_current_user.
    """
    if current_user.role not in REVIEWER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Reviewer or admin role is required to access this resource",
        )
    return current_user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """
    Dependency enforcing that the authenticated, active user holds the admin role.
    Reviewers and standard candidate users receive 403 Forbidden.
    """
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role is required to access this resource",
        )
    return current_user
