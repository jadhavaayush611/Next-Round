import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.seed_skills import SEED_SKILLS
from app.models.skill import Skill
from app.repositories.skill import SkillRepository
from app.schemas.skill import SkillCreate, SkillResponse, SkillUpdate
from app.utils.skill_normalization import clean_aliases, normalize_skill_name


class SkillError(Exception):
    """Base exception for skill catalog domain operations."""


class SkillNotFoundError(SkillError):
    """Raised when a requested skill does not exist in the catalog."""


class SkillAlreadyExistsError(SkillError):
    """Raised when attempting to create a skill with an existing canonical name."""


class AliasCollisionError(SkillError):
    """Raised when an alias collides with an existing canonical name or another skill's alias."""


class AmbiguousSkillError(SkillError):
    """Raised when resolving a skill query that matches multiple conflicting skills."""


@dataclass(frozen=True)
class SkillBatchResolution:
    """Result of non-throwing batch skill resolution."""

    status: Literal["MATCHED", "UNMAPPED", "AMBIGUOUS"]
    skill: SkillResponse | None = None


class SkillService:
    """
    Internal domain service for managing the shared Skill catalog.
    Provides deterministic name and alias normalization, collision prevention,
    and repeatable, non-destructive catalog seeding.
    """

    def __init__(self, db: Session):
        self.db = db
        self.skill_repo = SkillRepository(db)

    def create_skill(self, skill_in: SkillCreate) -> SkillResponse:
        """
        Create and persist a new canonical skill in the catalog.

        Validations:
        - Canonical name must not exist case-insensitively.
        - Canonical name must not collide with an existing skill's alias.
        - Proposed aliases must not collide with any existing canonical name or alias.
        """
        # 1. Check canonical name existence
        existing = self.skill_repo.get_by_canonical_name(skill_in.canonical_name)
        if existing:
            raise SkillAlreadyExistsError(
                f"Skill with canonical name '{skill_in.canonical_name}' already exists."
            )

        # 2. Check canonical name vs existing aliases
        alias_holder = self.skill_repo.find_by_alias(skill_in.canonical_name)
        if alias_holder:
            raise AliasCollisionError(
                f"Canonical name '{skill_in.canonical_name}' collides with alias "
                f"of existing skill '{alias_holder[0].canonical_name}'."
            )

        # 3. Check proposed aliases for collisions
        cleaned = clean_aliases(skill_in.aliases, skill_in.canonical_name)
        for alias in cleaned:
            # Check collision with existing canonical names
            canonical_holder = self.skill_repo.get_by_canonical_name(alias)
            if canonical_holder:
                raise AliasCollisionError(
                    f"Alias '{alias}' collides with canonical name of "
                    f"existing skill '{canonical_holder.canonical_name}'."
                )
            # Check collision with existing aliases
            existing_with_alias = self.skill_repo.find_by_alias(alias)
            if existing_with_alias:
                raise AliasCollisionError(
                    f"Alias '{alias}' collides with alias of "
                    f"existing skill '{existing_with_alias[0].canonical_name}'."
                )

        db_skill = Skill(
            canonical_name=skill_in.canonical_name,
            category=skill_in.category,
            aliases=cleaned,
        )
        try:
            created = self.skill_repo.create(db_skill)
        except IntegrityError as exc:
            self.db.rollback()
            raise SkillAlreadyExistsError(
                f"Skill with canonical name '{skill_in.canonical_name}' already exists."
            ) from exc
        return SkillResponse.model_validate(created)

    def get_skill(self, skill_id: uuid.UUID) -> SkillResponse:
        """Retrieve a skill by its UUID primary key."""
        skill = self.skill_repo.get_by_id(skill_id)
        if not skill:
            raise SkillNotFoundError("Skill not found in catalog.")
        return SkillResponse.model_validate(skill)

    def get_by_canonical_name(self, name: str) -> SkillResponse | None:
        """Fetch a skill by its exact canonical name case-insensitively."""
        skill = self.skill_repo.get_by_canonical_name(name)
        if not skill:
            return None
        return SkillResponse.model_validate(skill)

    @staticmethod
    def _resolve_from_matches(
        query: str,
        canonical_match: SkillResponse | None,
        alias_matches: Sequence[SkillResponse],
        *,
        raise_on_ambiguous: bool,
    ) -> SkillBatchResolution:
        """Shared deterministic skill resolution and ambiguity detection."""
        # Collision detection: canonical vs alias
        if canonical_match and alias_matches:
            for a_match in alias_matches:
                if a_match.id != canonical_match.id:
                    if raise_on_ambiguous:
                        raise AmbiguousSkillError(
                            f"Ambiguous skill identifier '{query}': matches canonical skill "
                            f"'{canonical_match.canonical_name}' and alias of '{a_match.canonical_name}'."
                        )
                    return SkillBatchResolution(status="AMBIGUOUS", skill=None)

        # Ambiguity detection: multiple alias matches for distinct skills
        if not canonical_match and len(alias_matches) > 1:
            distinct_ids = {s.id for s in alias_matches}
            if len(distinct_ids) > 1:
                if raise_on_ambiguous:
                    names = sorted([s.canonical_name for s in alias_matches])
                    raise AmbiguousSkillError(
                        f"Ambiguous skill query '{query}': matches multiple skills: {', '.join(names)}."
                    )
                return SkillBatchResolution(status="AMBIGUOUS", skill=None)

        if canonical_match:
            return SkillBatchResolution(status="MATCHED", skill=canonical_match)

        if alias_matches:
            return SkillBatchResolution(status="MATCHED", skill=alias_matches[0])

        return SkillBatchResolution(status="UNMAPPED", skill=None)

    def resolve_skill(self, query: str) -> SkillResponse | None:
        """
        Deterministically resolve a raw user, resume, or requirement skill mention
        to its canonical Skill entity.

        Resolution order & ambiguity invariants:
        1. Query is normalized (whitespace collapsed, case-folded).
        2. If query matches both a canonical skill and an alias of another skill -> raise AmbiguousSkillError.
        3. If query matches aliases of multiple distinct skills -> raise AmbiguousSkillError.
        4. If query matches a canonical skill -> return it.
        5. If query matches exactly one skill via alias -> return it.
        6. Otherwise -> return None.
        """
        norm = normalize_skill_name(query)
        if not norm:
            return None

        canonical_row = self.skill_repo.get_by_canonical_name(query)
        alias_rows = self.skill_repo.find_by_alias(query)

        canonical_match = (
            SkillResponse.model_validate(canonical_row) if canonical_row else None
        )
        alias_matches = [SkillResponse.model_validate(row) for row in alias_rows]

        return self._resolve_from_matches(
            query,
            canonical_match,
            alias_matches,
            raise_on_ambiguous=True,
        ).skill

    def resolve_skills_batch(
        self, queries: Iterable[str]
    ) -> dict[str, SkillBatchResolution]:
        """
        Batch-resolve skill queries in a single catalog query using the same
        deterministic matching and ambiguity invariants as `resolve_skill()`.

        Returns a dict keyed by `normalize_skill_name(query)`.
        """
        normalized_queries: dict[str, str] = {}
        for query in queries:
            norm = normalize_skill_name(query)
            if norm and norm not in normalized_queries:
                normalized_queries[norm] = query

        if not normalized_queries:
            return {}

        canonical_index: dict[str, SkillResponse] = {}
        alias_index: dict[str, list[SkillResponse]] = {}
        for skill in self.list_skills():
            norm_name = normalize_skill_name(skill.canonical_name)
            if norm_name:
                canonical_index[norm_name] = skill
            for alias in skill.aliases or []:
                norm_alias = normalize_skill_name(alias)
                if norm_alias:
                    alias_index.setdefault(norm_alias, []).append(skill)

        results: dict[str, SkillBatchResolution] = {}
        for norm, original_query in normalized_queries.items():
            results[norm] = self._resolve_from_matches(
                original_query,
                canonical_index.get(norm),
                alias_index.get(norm, []),
                raise_on_ambiguous=False,
            )
        return results

    def list_skills(self, category: str | None = None) -> list[SkillResponse]:
        """List all canonical skills, optionally filtered by category."""
        skills = self.skill_repo.list_all(category=category)
        return [SkillResponse.model_validate(s) for s in skills]

    def list_skills_paginated(
        self,
        *,
        category: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[SkillResponse], int]:
        """List canonical skills with filtering, search, pagination, and total count."""
        skills, total = self.skill_repo.list_paginated(
            category=category,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [SkillResponse.model_validate(s) for s in skills], total

    def list_categories(self) -> list[str]:
        """List all unique skill categories in the catalog."""
        return list(self.skill_repo.list_categories())

    def update_skill(
        self, skill_id: uuid.UUID, skill_update: SkillUpdate
    ) -> SkillResponse:
        """Update an existing skill's attributes while preserving uniqueness and collision safety."""
        skill = self.skill_repo.get_by_id(skill_id)
        if not skill:
            raise SkillNotFoundError("Skill not found in catalog.")

        update_dict: dict[str, Any] = {}
        if skill_update.canonical_name is not None:
            existing = self.skill_repo.get_by_canonical_name(
                skill_update.canonical_name
            )
            if existing and existing.id != skill.id:
                raise SkillAlreadyExistsError(
                    f"Skill with canonical name '{skill_update.canonical_name}' already exists."
                )
            alias_holders = self.skill_repo.find_by_alias(skill_update.canonical_name)
            for holder in alias_holders:
                if holder.id != skill.id:
                    raise AliasCollisionError(
                        f"Canonical name '{skill_update.canonical_name}' collides with alias "
                        f"of existing skill '{holder.canonical_name}'."
                    )
            update_dict["canonical_name"] = skill_update.canonical_name

        if skill_update.category is not None:
            update_dict["category"] = skill_update.category

        if skill_update.aliases is not None:
            eff_canonical = skill_update.canonical_name or skill.canonical_name
            cleaned = clean_aliases(skill_update.aliases, eff_canonical)
            for a in cleaned:
                # Check collision with other skills' canonical names
                c = self.skill_repo.get_by_canonical_name(a)
                if c and c.id != skill.id:
                    raise AliasCollisionError(
                        f"Alias '{a}' collides with canonical name of '{c.canonical_name}'."
                    )
                # Check collision with other skills' aliases
                others = self.skill_repo.find_by_alias(a)
                for other in others:
                    if other.id != skill.id:
                        raise AliasCollisionError(
                            f"Alias '{a}' collides with alias of '{other.canonical_name}'."
                        )
            update_dict["aliases"] = cleaned

        try:
            updated = self.skill_repo.update(skill, update_dict)
        except IntegrityError as exc:
            self.db.rollback()
            raise SkillAlreadyExistsError(
                f"Skill with canonical name '{skill_update.canonical_name}' already exists."
            ) from exc
        return SkillResponse.model_validate(updated)

    def seed_catalog(self) -> list[SkillResponse]:
        """
        Populate the catalog with curated backend / software engineering skills.

        Invariants:
        - Repeatable and idempotent.
        - Never duplicates or overwrites existing entries.
        - If a skill already exists with that canonical name, it is preserved intact.
        """
        for entry in SEED_SKILLS:
            existing = self.skill_repo.get_by_canonical_name(entry["canonical_name"])
            if existing is None:
                db_skill = Skill(
                    canonical_name=entry["canonical_name"],
                    category=entry["category"],
                    aliases=clean_aliases(entry["aliases"], entry["canonical_name"]),
                )
                self.db.add(db_skill)

        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
        return self.list_skills()
