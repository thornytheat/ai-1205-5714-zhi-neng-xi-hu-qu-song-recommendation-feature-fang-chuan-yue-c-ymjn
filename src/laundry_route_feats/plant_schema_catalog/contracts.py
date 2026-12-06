"""Contracts for central wash-plant feature operator generations."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class OperatorGenerationSpec:
    """Versioned operator generation with half-open [effective_from, effective_to) validity."""

    generation_id: str
    version: int
    effective_from: int
    effective_to: int
    config_hash: str
    upstream_digest: str
    params: dict[str, Any] = field(default_factory=dict)
    status: str = "active"
    updated_at: int = 0

    def contains_ts(self, obs_ts: int) -> bool:
        """Return True iff obs_ts falls inside the half-open [effective_from, effective_to) window."""
        return self.effective_from <= obs_ts < self.effective_to

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "OperatorGenerationSpec":
        return cls(
            generation_id=str(raw["generation_id"]),
            version=int(raw["version"]),
            effective_from=int(raw["effective_from"]),
            effective_to=int(raw["effective_to"]),
            config_hash=str(raw["config_hash"]),
            upstream_digest=str(raw["upstream_digest"]),
            params=dict(raw.get("params") or {}),
            status=str(raw.get("status", "active")),
            updated_at=int(raw.get("updated_at", 0)),
        )


@dataclass(frozen=True)
class GenerationPublishRequest:
    """Optimistic publish request for advancing or registering an operator generation."""

    generation_id: str
    expected_version: int
    effective_from: int
    effective_to: int
    params: dict[str, Any]
    upstream_digest: str
    committed_at: int
    allow_replace_same_window: bool = False


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Details about an overlapping half-open operator validity interval."""

    conflicting_generation_id: str
    conflicting_from: int
    conflicting_to: int
    requested_from: int
    requested_to: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GenerationAdvanceResult:
    """Result returned after committing a new operator generation."""

    previous_generation_id: str
    previous_version: int
    active_generation: OperatorGenerationSpec
    cache_invalidation_required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "previous_generation_id": self.previous_generation_id,
            "previous_version": self.previous_version,
            "active_generation": self.active_generation.to_dict(),
            "cache_invalidation_required": self.cache_invalidation_required,
        }
