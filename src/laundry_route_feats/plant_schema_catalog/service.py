"""Public service facade for wash-plant feature operator schema catalog."""

from __future__ import annotations

from typing import Any

from laundry_route_feats.core import DEFAULT_POLICY, LaundrySQLiteStore, stable_config_hash
from laundry_route_feats.plant_schema_catalog.catalog_wal import (
    CatalogWALRepository,
    half_open_windows_overlap,
)
from laundry_route_feats.plant_schema_catalog.contracts import (
    GenerationAdvanceResult,
    GenerationPublishRequest,
    OperatorGenerationSpec,
)


class PlantSchemaCatalogService:
    """Manages operator generation timelines, overlap guards, and optimistic commits."""

    def __init__(self, store: LaundrySQLiteStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy or DEFAULT_POLICY
        self.repo = CatalogWALRepository(store)

    def ensure_seeded(self, committed_at: int = 1733390000) -> OperatorGenerationSpec:
        """Initialize the default operator generation if the catalog is empty."""
        return self.repo.ensure_default_generation(self.policy["default_generation"], committed_at)

    def get_active_generation(self) -> OperatorGenerationSpec:
        """Return the currently active operator generation."""
        return self.repo.get_active()

    def resolve_at(self, obs_ts: int) -> OperatorGenerationSpec:
        """Resolve the unique active generation covering obs_ts under [effective_from, effective_to)."""
        return self.repo.resolve_at(obs_ts)

    def advance_generation(
        self,
        *,
        generation_id: str,
        expected_version: int,
        effective_from: int,
        effective_to: int,
        params: dict[str, Any],
        upstream_digest: str | None = None,
        committed_at: int = 1733400000,
        retire_previous: bool = True,
    ) -> GenerationAdvanceResult:
        """Commit a new operator generation with optimistic locking and window overlap checks."""
        digest = upstream_digest or stable_config_hash(
            {"generation_id": generation_id, "params": params, "committed_at": committed_at}
        )
        req = GenerationPublishRequest(
            generation_id=generation_id,
            expected_version=expected_version,
            effective_from=effective_from,
            effective_to=effective_to,
            params=params,
            upstream_digest=digest,
            committed_at=committed_at,
            allow_replace_same_window=retire_previous,
        )
        return self.repo.commit_generation(req, retire_previous=retire_previous)

    def register_adjacent_generation(
        self,
        *,
        generation_id: str,
        expected_version: int,
        effective_from: int,
        effective_to: int,
        params: dict[str, Any],
        upstream_digest: str | None = None,
        committed_at: int = 1733400000,
    ) -> GenerationAdvanceResult:
        """Add an adjacent non-overlapping active generation window without retiring prior windows."""
        return self.advance_generation(
            generation_id=generation_id,
            expected_version=expected_version,
            effective_from=effective_from,
            effective_to=effective_to,
            params=params,
            upstream_digest=upstream_digest,
            committed_at=committed_at,
            retire_previous=False,
        )

    def list_generations(self) -> list[OperatorGenerationSpec]:
        """List all registered operator generations in version order."""
        return self.repo.list_all()

    @staticmethod
    def windows_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
        """Expose half-open interval overlap check for callers."""
        return half_open_windows_overlap(a_start, a_end, b_start, b_end)
