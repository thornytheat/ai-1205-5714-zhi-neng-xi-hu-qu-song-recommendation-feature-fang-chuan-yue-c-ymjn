"""SQLite WAL persistence, optimistic versioning, atomic JSON snapshots, and ro-safe temp dirs."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_POLICY: dict[str, Any] = {
    "service": "laundry_route_feats",
    "seed": 5714,
    "lookback_sec": 86400,
    "oof_folds": 5,
    "oof_smoothing_prior": 12.0,
    "welford_eps": 1e-8,
    "telemetry_timeout_sec": 300,
    "ood_mahalanobis_threshold": 3.25,
    "ece_temperature": 1.38,
    "psi_warn_threshold": 0.15,
    "psi_alert_threshold": 0.25,
    "psi_floor_eps": 1e-6,
    "max_sequence_slots": 8,
    "batch_parity_atol": 1e-6,
    "default_generation": {
        "generation_id": "gen_202612_v1",
        "version": 1,
        "effective_from": 1700000000,
        "effective_to": 1800000000,
        "feature_bins": 10,
        "dry_clean_weight": 0.58,
        "pressing_weight": 0.42,
    },
}


class LaundryFeatureError(Exception):
    """Domain error carrying a structured status code and optional diagnostics."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "message": self.message,
            "details": self.details,
        }


def stable_config_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 digest prefix for config and schema payloads."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def resolve_writable_state_dir(preferred_dir: str | Path | None = None) -> Path:
    """Return a writable directory, falling back to tempfile.gettempdir() under /work:ro."""
    candidates: list[Path] = []
    if preferred_dir is not None:
        candidates.append(Path(preferred_dir))
    env_dir = os.environ.get("LAUNDRY_STATE_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path(tempfile.gettempdir()) / "laundry_route_feats_state")

    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / f".write_probe_{os.getpid()}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except OSError:
            continue
    fallback = Path(tempfile.mkdtemp(prefix="laundry_route_feats_"))
    return fallback


def resolve_writable_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve a writable SQLite DB file path with read-only workspace fallback."""
    if db_path is None:
        env_path = os.environ.get("LAUNDRY_DB_PATH")
        if env_path:
            db_path = Path(env_path)
        else:
            return resolve_writable_state_dir() / "state.sqlite3"
    target = Path(db_path)
    if str(target) == ":memory:":
        return target
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        probe = target.parent / f".db_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return target
    except OSError:
        return resolve_writable_state_dir() / target.name


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via same-directory temp file and os.replace."""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))
    except OSError:
        fallback_dir = resolve_writable_state_dir()
        target = fallback_dir / target.name
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))

    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def load_policy_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load policy.json merged over DEFAULT_POLICY."""
    merged = json.loads(json.dumps(DEFAULT_POLICY))
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    env_policy = os.environ.get("LAUNDRY_POLICY_PATH")
    if env_policy:
        candidates.append(Path(env_policy))
    repo_policy = Path(__file__).resolve().parents[3] / "configs" / "policy.json"
    candidates.append(repo_policy)

    for candidate in candidates:
        if candidate.is_file():
            loaded = json.loads(candidate.read_text(encoding="utf-8"))
            for key, value in loaded.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key].update(value)
                else:
                    merged[key] = value
            break
    return merged


class LaundrySQLiteStore:
    """Thread-safe SQLite WAL connection manager with schema setup and optimistic commit."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        resolved = resolve_writable_db_path(db_path)
        self.db_path = str(resolved)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection inside a BEGIN IMMEDIATE transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        """Yield a read connection closed on exit."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS operator_generations (
                    generation_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    effective_from INTEGER NOT NULL,
                    effective_to INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    upstream_digest TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS generation_cursor (
                    cursor_name TEXT PRIMARY KEY,
                    active_generation_id TEXT NOT NULL,
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS module_feature_cache (
                    module_name TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    generation_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    upstream_digest TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    valid INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (module_name, cache_key)
                );

                CREATE TABLE IF NOT EXISTS laundry_feat_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    generation_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    obs_ts INTEGER NOT NULL,
                    batch_size INTEGER NOT NULL,
                    invalidated_modules_json TEXT NOT NULL,
                    leak_rejected_count INTEGER NOT NULL,
                    fallback_count INTEGER NOT NULL,
                    batch_parity_max_diff REAL NOT NULL,
                    manifest_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def invalidate_module_cache(
        self,
        module_name: str,
        *,
        keep_generation_id: str | None = None,
        keep_config_hash: str | None = None,
    ) -> int:
        """Mark stale cache entries invalid for a given module when generation or hash changes."""
        with self.transaction() as conn:
            if keep_generation_id is None:
                cur = conn.execute(
                    "UPDATE module_feature_cache SET valid = 0 WHERE module_name = ? AND valid = 1",
                    (module_name,),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE module_feature_cache
                    SET valid = 0
                    WHERE module_name = ?
                      AND valid = 1
                      AND (generation_id != ? OR config_hash != ?)
                    """,
                    (module_name, keep_generation_id, keep_config_hash or ""),
                )
            return int(cur.rowcount)

    def count_valid_cache_entries(self, module_name: str) -> int:
        with self.readonly() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM module_feature_cache WHERE module_name = ? AND valid = 1",
                (module_name,),
            ).fetchone()
            return int(row["cnt"]) if row else 0
