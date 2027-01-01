import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.security import (
    create_access_token,
    generate_refresh_token,
    get_password_hash,
    hash_refresh_token,
    verify_password,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.schemas.token import LogoutRequest, Token
from app.schemas.user import (
    PasswordChangeRequest,
    UserCreate,
    UserRoleUpdate,
    UserStatusUpdate,
    UserUpdate,
)

ALLOWED_USER_ROLES: frozenset[str] = frozenset({"user", "reviewer", "admin"})


class UserService:
    def __init__(self, db: Session):
        self.db = db
        self.user_repo = UserRepository(db)
        self.refresh_token_repo = RefreshTokenRepository(db)

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    @staticmethod
    def _classify_uniqueness_conflict(
        exc: IntegrityError,
    ) -> Literal["email", "username"] | None:
        """
        Classify an IntegrityError as a genuine email or username uniqueness conflict
        across SQLite and PostgreSQL error representations.
        """
        orig = getattr(exc, "orig", None)
        diag = getattr(orig, "diag", None)
        constraint_name = (getattr(diag, "constraint_name", None) or "").lower()
        err_msg = f"{orig or ''} {exc}".lower()

        if (
            constraint_name in {"ix_users_email", "users_email_key", "uq_users_email"}
            or "ix_users_email" in err_msg
            or "users_email_key" in err_msg
            or "users.email" in err_msg
            or "key (email)=" in err_msg
        ):
            return "email"

        if (
            constraint_name
            in {"ix_users_username", "users_username_key", "uq_users_username"}
            or "ix_users_username" in err_msg
            or "users_username_key" in err_msg
            or "users.username" in err_msg
            or "key (username)=" in err_msg
        ):
            return "username"

        return None

    def get_user_by_id(self, user_id: uuid.UUID) -> User:
        """Fetch user by ID or raise 404 Not Found."""
        user = self.user_repo.get(user_id)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User not found.",
            )
        return user

    def get_current_user_profile(self, user: User) -> User:
        """Retrieve current user profile from database."""
        return self.get_user_by_id(user.id)

    def validate_username_uniqueness(
        self, username: str, current_user_id: uuid.UUID
    ) -> None:
        """Validate that username is unique across all users."""
        existing_user = self.user_repo.get_by_username(username)
        if existing_user and existing_user.id != current_user_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Username already exists.",
            )

    def register_user(self, user_in: UserCreate) -> User:
        """Register a new user, verifying email/username uniqueness and hashing the password."""
        existing_user = self.user_repo.get_by_email(user_in.email)
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email is already registered.",
            )

        if user_in.username:
            existing_username = self.user_repo.get_by_username(user_in.username)
            if existing_username:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already exists.",
                )

        hashed_password = get_password_hash(user_in.password)
        db_user = User(
            email=user_in.email,
            hashed_password=hashed_password,
            name=user_in.name,
            username=user_in.username,
        )
        try:
            return self.user_repo.create(db_user)
        except IntegrityError as exc:
            self.db.rollback()
            conflict = self._classify_uniqueness_conflict(exc)
            if conflict == "email":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Email is already registered.",
                ) from exc
            if conflict == "username":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already exists.",
                ) from exc
            raise

    def _issue_token_pair(self, user: User) -> Token:
        access_token = create_access_token(
            subject=user.id,
            token_version=user.token_version,
        )
        raw_refresh, token_hash = generate_refresh_token()
        now = datetime.now(UTC)
        refresh_row = RefreshToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        self.db.add(refresh_row)
        try:
            self.db.commit()
        except SQLAlchemyError:
            self.db.rollback()
            raise
        return Token(
            access_token=access_token,
            token_type="bearer",
            refresh_token=raw_refresh,
            expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        )

    def authenticate_user(self, email: str, plain_password: str) -> Token:
        """Authenticate user using email and password, returning access and refresh tokens."""
        user = self.user_repo.get_by_email(email)
        if not user or not verify_password(plain_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect email or password.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Inactive user account.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        return self._issue_token_pair(user)

    def refresh_access_token(self, raw_refresh_token: str) -> Token:
        """
        Rotate an opaque refresh token and issue a new access/refresh pair.
        Detects replay of revoked tokens and revokes all remaining active tokens
        for that user.
        """
        token_hash = hash_refresh_token(raw_refresh_token)
        rt = self.refresh_token_repo.get_by_hash(token_hash, for_update=True)
        if rt is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid refresh token.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        now = datetime.now(UTC)
        if rt.revoked_at is not None:
            self.refresh_token_repo.revoke_all_for_user(rt.user_id, revoked_at=now)
            self.db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token has been revoked.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if self._ensure_utc(rt.expires_at) <= now:
            rt.revoked_at = now
            self.db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token has expired.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        user = self.user_repo.get(rt.user_id)
        if user is None or not user.is_active:
            rt.revoked_at = now
            self.db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Inactive user account.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        new_raw, new_hash = generate_refresh_token()
        new_rt = RefreshToken(
            user_id=user.id,
            token_hash=new_hash,
            expires_at=now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
        self.db.add(new_rt)
        try:
            self.db.flush()
            rt.revoked_at = now
            rt.replaced_by_id = new_rt.id
            self.db.commit()
        except SQLAlchemyError:
            self.db.rollback()
            raise

        access_token = create_access_token(
            subject=user.id,
            token_version=user.token_version,
        )
        return Token(
            access_token=access_token,
            token_type="bearer",
            refresh_token=new_raw,
            expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        )

    def change_password(self, user: User, payload: PasswordChangeRequest) -> None:
        """
        Verify current password, prevent reuse, update hashed_password,
        increment token_version, and revoke all active refresh tokens atomically.
        """
        if not verify_password(payload.current_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Current password is incorrect.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if verify_password(payload.new_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="New password must be different from your current password.",
            )

        now = datetime.now(UTC)
        try:
            user.hashed_password = get_password_hash(payload.new_password)
            user.token_version = user.token_version + 1
            user.updated_at = now
            self.refresh_token_repo.revoke_all_for_user(user.id, revoked_at=now)
            self.db.commit()
        except SQLAlchemyError:
            self.db.rollback()
            raise

    def logout(self, user: User, payload: LogoutRequest) -> None:
        """Revoke a single refresh token (owned by user) or all active sessions."""
        now = datetime.now(UTC)
        if payload.all_sessions:
            try:
                user.token_version = user.token_version + 1
                user.updated_at = now
                self.refresh_token_repo.revoke_all_for_user(user.id, revoked_at=now)
                self.db.commit()
            except SQLAlchemyError:
                self.db.rollback()
                raise
            return

        if payload.refresh_token:
            token_hash = hash_refresh_token(payload.refresh_token)
            rt = self.refresh_token_repo.get_by_hash(token_hash, for_update=True)
            if rt is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid refresh token.",
                )
            if rt.user_id != user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cannot revoke a refresh token belonging to another user.",
                )
            if rt.revoked_at is None:
                try:
                    rt.revoked_at = now
                    self.db.commit()
                except SQLAlchemyError:
                    self.db.rollback()
                    raise
            return

        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provide refresh_token or set all_sessions=true.",
        )

    def update_user_profile(self, user: User, user_in: UserUpdate) -> User:
        """Update editable profile fields of the authenticated user."""
        update_data = user_in.model_dump(exclude_unset=True)

        if "full_name" in update_data and update_data["full_name"] is not None:
            update_data["name"] = update_data.pop("full_name")
        elif "full_name" in update_data:
            update_data.pop("full_name")

        if "username" in update_data and update_data["username"] is not None:
            self.validate_username_uniqueness(update_data["username"], user.id)

        update_data["updated_at"] = datetime.now(UTC)
        try:
            return self.user_repo.update(user, update_data)
        except IntegrityError as exc:
            self.db.rollback()
            conflict = self._classify_uniqueness_conflict(exc)
            if conflict == "username":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already exists.",
                ) from exc
            if conflict == "email":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Email is already registered.",
                ) from exc
            raise

    def list_users_paginated(
        self,
        *,
        role: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[User], int]:
        """Admin-only paginated user listing with role, active status, and search filters."""
        if role is not None and role.strip().lower() not in ALLOWED_USER_ROLES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid role filter '{role}'. Allowed roles: {', '.join(sorted(ALLOWED_USER_ROLES))}.",
            )
        return self.user_repo.list_paginated(
            role=role,
            is_active=is_active,
            search=search,
            limit=limit,
            offset=offset,
        )

    def _acquire_admin_mutation_lock(self) -> None:
        """
        Serialize administrator role and status mutations on PostgreSQL using a
        transaction-scoped advisory lock so last-active-admin checks are race-safe.
        """
        bind = self.db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('users_admin_governance'))")
            )

    def _ensure_admin_governance_safe(
        self,
        *,
        actor_admin: User,
        target_user: User,
        new_role: str,
        new_is_active: bool,
    ) -> None:
        if target_user.id == actor_admin.id and new_role != "admin":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Administrators cannot demote their own role.",
            )
        if target_user.id == actor_admin.id and not new_is_active:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Administrators cannot deactivate their own account.",
            )
        if (
            target_user.role == "admin"
            and target_user.is_active
            and (new_role != "admin" or not new_is_active)
        ):
            active_admin_count = self.user_repo.count_active_by_role("admin")
            if active_admin_count <= 1:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Cannot demote or deactivate the last active administrator.",
                )

    def update_user_role(
        self,
        user_id: uuid.UUID,
        role_in: UserRoleUpdate,
        *,
        actor_admin: User,
    ) -> User:
        """Admin-only role update with self-demotion and last-active-admin protection."""
        if role_in.role not in ALLOWED_USER_ROLES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid role '{role_in.role}'.",
            )
        self._acquire_admin_mutation_lock()
        target_user = self.get_user_by_id(user_id)
        self._ensure_admin_governance_safe(
            actor_admin=actor_admin,
            target_user=target_user,
            new_role=role_in.role,
            new_is_active=target_user.is_active,
        )
        if target_user.role == role_in.role:
            return target_user
        try:
            return self.user_repo.update(
                target_user,
                {"role": role_in.role, "updated_at": datetime.now(UTC)},
            )
        except SQLAlchemyError:
            self.db.rollback()
            raise

    def update_user_status(
        self,
        user_id: uuid.UUID,
        status_in: UserStatusUpdate,
        *,
        actor_admin: User,
    ) -> User:
        """Admin-only account activation/deactivation with self and last-admin protection."""
        self._acquire_admin_mutation_lock()
        target_user = self.get_user_by_id(user_id)
        self._ensure_admin_governance_safe(
            actor_admin=actor_admin,
            target_user=target_user,
            new_role=target_user.role,
            new_is_active=status_in.is_active,
        )
        if target_user.is_active == status_in.is_active:
            return target_user
        try:
            return self.user_repo.update(
                target_user,
                {"is_active": status_in.is_active, "updated_at": datetime.now(UTC)},
            )
        except SQLAlchemyError:
            self.db.rollback()
            raise
