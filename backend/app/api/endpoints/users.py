import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user, require_admin
from app.models.user import User
from app.schemas.user import UserResponse, UserRoleUpdate, UserStatusUpdate, UserUpdate
from app.services.user import UserService

router = APIRouter()


@router.get("/me", response_model=UserResponse)
def get_current_user_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Retrieve profile details of the currently authenticated user."""
    user_service = UserService(db)
    user = user_service.get_current_user_profile(current_user)
    return UserResponse.model_validate(user)


@router.patch("/me", response_model=UserResponse)
def update_user_profile(
    user_in: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserResponse:
    """
    Update editable profile details of the authenticated user.
    Immutable fields (email, password_hash, role, is_active, created_at) are rejected with 422.
    """
    user_service = UserService(db)
    updated_user = user_service.update_user_profile(current_user, user_in)
    return UserResponse.model_validate(updated_user)


@router.get("", response_model=list[UserResponse], status_code=status.HTTP_200_OK)
def list_users(
    response: Response,
    role: str | None = Query(default=None, description="Filter by user role"),
    is_active: bool | None = Query(default=None, description="Filter by active status"),
    search: str | None = Query(
        default=None,
        description="Case-insensitive search across email, name, and username",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[UserResponse]:
    """Admin-only paginated user listing."""
    user_service = UserService(db)
    items, total = user_service.list_users_paginated(
        role=role,
        is_active=is_active,
        search=search,
        limit=limit,
        offset=offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return [UserResponse.model_validate(u) for u in items]


@router.get("/{user_id}", response_model=UserResponse, status_code=status.HTTP_200_OK)
def get_user_by_id(
    user_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Admin-only user detail retrieval."""
    user_service = UserService(db)
    user = user_service.get_user_by_id(user_id)
    return UserResponse.model_validate(user)


@router.patch(
    "/{user_id}/role", response_model=UserResponse, status_code=status.HTTP_200_OK
)
def update_user_role(
    user_id: uuid.UUID,
    role_in: UserRoleUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Admin-only role assignment with self-demotion and last-admin protection."""
    user_service = UserService(db)
    updated_user = user_service.update_user_role(
        user_id, role_in, actor_admin=current_admin
    )
    return UserResponse.model_validate(updated_user)


@router.patch(
    "/{user_id}/status", response_model=UserResponse, status_code=status.HTTP_200_OK
)
def update_user_status(
    user_id: uuid.UUID,
    status_in: UserStatusUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> UserResponse:
    """Admin-only account activation/deactivation with self and last-admin protection."""
    user_service = UserService(db)
    updated_user = user_service.update_user_status(
        user_id, status_in, actor_admin=current_admin
    )
    return UserResponse.model_validate(updated_user)
