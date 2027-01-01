from collections.abc import Sequence

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    def __init__(self, db: Session):
        super().__init__(User, db)

    def get_by_email(self, email: str) -> User | None:
        """Fetch a single user from the database matching the provided email."""
        query = select(self.model).where(self.model.email == email)
        return self.db.execute(query).scalar_one_or_none()

    def get_by_username(self, username: str) -> User | None:
        """Fetch a single user from the database matching the provided username."""
        query = select(self.model).where(self.model.username == username)
        return self.db.execute(query).scalar_one_or_none()

    def list_paginated(
        self,
        *,
        role: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[User], int]:
        """List users with optional role, active status, search, and pagination."""
        clauses: list[ColumnElement[bool]] = []
        if role is not None:
            stripped_role = role.strip().lower()
            if stripped_role:
                clauses.append(User.role == stripped_role)
        if is_active is not None:
            clauses.append(User.is_active == is_active)
        if search:
            stripped_search = search.strip()
            if stripped_search:
                pattern = f"%{stripped_search}%"
                clauses.append(
                    or_(
                        User.email.ilike(pattern),
                        User.name.ilike(pattern),
                        User.username.ilike(pattern),
                    )
                )

        base_stmt = select(User).where(*clauses)
        count_stmt = select(func.count()).select_from(base_stmt.subquery())
        total = int(self.db.execute(count_stmt).scalar() or 0)

        stmt = (
            base_stmt.order_by(User.created_at.desc(), User.id.asc())
            .offset(offset)
            .limit(limit)
        )
        items = self.db.execute(stmt).scalars().all()
        return items, total

    def count_active_by_role(self, role: str) -> int:
        """Count active users holding the specified role."""
        stmt = select(func.count(User.id)).where(
            User.role == role,
            User.is_active.is_(True),
        )
        return int(self.db.execute(stmt).scalar() or 0)
