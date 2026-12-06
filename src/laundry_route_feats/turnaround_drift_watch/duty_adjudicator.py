"""Pure duty-alert adjudication for load drift batches.

The adjudicator never touches SQLite. It normalizes a batch payload into roster /
evidence, applies the evidence-scoped ruling, and returns the current alert set plus
diagnostics and guardrail rejections. All PSI math for a run uses one pinned
:class:`BaselineSnapshot` (edges + reference ratios).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Sequence

from laundry_route_feats.core import stable_config_hash
from laundry_route_feats.plant_schema_catalog.contracts import OperatorGenerationSpec
from laundry_route_feats.turnaround_drift_watch.duty_contracts import (
    ALERT_ACTIVE,
    ALERT_PENDING,
    CODE_BATCH_LOAD_DRIFT,
    CODE_COLLECTIVE_MISSING,
    CODE_OVERFLOW_RISK,
    CODE_ZONE_LOAD_DRIFT,
    CODE_ZONE_PENDING,
    REJECT_INSUFFICIENT_SAMPLES,
    REJECT_RESIDUAL_VS_NETWORK,
    VERDICT_ALL_CLEAR,
    VERDICT_HAS_ACTIVE,
    VERDICT_PENDING,
    BaselineSnapshot,
    DutyAlertItem,
    PlantEvidence,
    RosterUnit,
)
from laundry_route_feats.turnaround_drift_watch.alert_registry import alert_logical_id
from laundry_route_feats.turnaround_drift_watch.drift_monitor import compute_bucket_psi

MISSING_STATE_TOKENS = {
    "missing",
    "not_reported",
    "no_report",
    "noreport",
    "report_gap",
    "telemetry_missing",
    "uplink_failure",
    "offline",
    "absent",
    "delayed",
    "缺报",
    "未上报",
}

DEFAULT_DUTY_POLICY: dict[str, Any] = {
    "duty_overflow_load_threshold": 1.0,
    "duty_critical_load_threshold": 1.25,
    "duty_collective_missing_ratio": 0.34,
    "duty_collective_missing_min_plants": 2,
    "duty_psi_min_sample_count": 12,
    "duty_zone_psi_min_sample_count": 3,
    "telemetry_timeout_sec": 300,
    "psi_warn_threshold": 0.15,
    "psi_alert_threshold": 0.25,
    "psi_floor_eps": 1e-6,
    "dry_clean_weight": 0.58,
    "pressing_weight": 0.42,
}


@dataclass
class AdjudicationResult:
    batch_id: str
    revision: int
    obs_ts: int
    verdict: str
    items: list[DutyAlertItem]
    coverage: dict[str, Any]
    psi_diagnostic: dict[str, Any] | None
    zone_psi: list[dict[str, Any]]
    guardrail_rejections: list[dict[str, Any]]
    is_correction: bool
    correction_digest: str | None
    input_digest: str
    policy: dict[str, Any] = field(default_factory=dict)

    def active_items(self) -> list[DutyAlertItem]:
        return [item for item in self.items if item.status == ALERT_ACTIVE]

    def pending_items(self) -> list[DutyAlertItem]:
        return [item for item in self.items if item.status == ALERT_PENDING]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "revision": self.revision,
            "obs_ts": self.obs_ts,
            "verdict": self.verdict,
            "is_correction": self.is_correction,
            "correction_digest": self.correction_digest,
            "input_digest": self.input_digest,
            "coverage": self.coverage,
            "psi_diagnostic": self.psi_diagnostic,
            "zone_psi": self.zone_psi,
            "guardrail_rejections": self.guardrail_rejections,
            "alerts": [item.to_dict() for item in self.items],
            "active_alert_ids": [item.alert_id for item in self.active_items() if item.alert_id],
            "pending_confirmation": [
                {"alert_id": item.alert_id, "scope_type": item.scope_type, "scope_id": item.scope_id,
                 "zone_id": item.zone_id, "message": item.message}
                for item in self.pending_items()
            ],
        }


def _pick(raw: dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return default


def _finite_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def compute_weighted_load(
    raw: dict[str, Any],
    *,
    dry_w: float,
    press_w: float,
) -> tuple[float | None, float | None, float | None]:
    """Return (weighted_load, dry_ratio, pressing_ratio) from tolerant payload fields."""
    direct = _finite_float(
        _pick(raw, ("weighted_plant_load", "weighted_load", "load_ratio", "weighted_load_rate", "plant_load_ratio", "weighted_load_value"))
    )
    dry_ratio = _finite_float(_pick(raw, ("dry_clean_ratio", "dry_ratio", "dry_load_ratio")))
    press_ratio = _finite_float(_pick(raw, ("pressing_ratio", "press_ratio", "press_load_ratio")))

    dry_load = _finite_float(raw.get("dry_clean_load"))
    dry_cap = _finite_float(raw.get("dry_clean_capacity"))
    press_load = _finite_float(raw.get("pressing_load"))
    press_cap = _finite_float(raw.get("pressing_capacity"))
    if dry_ratio is None and dry_load is not None and dry_cap is not None and dry_cap > 0:
        dry_ratio = dry_load / max(dry_cap, 1e-6)
    if press_ratio is None and press_load is not None and press_cap is not None and press_cap > 0:
        press_ratio = press_load / max(press_cap, 1e-6)

    if direct is not None:
        return direct, dry_ratio, press_ratio
    if dry_ratio is not None and press_ratio is not None:
        norm = max(dry_w + press_w, 1e-6)
        return (dry_w * dry_ratio + press_w * press_ratio) / norm, dry_ratio, press_ratio
    if dry_ratio is not None:
        return dry_ratio, dry_ratio, press_ratio
    if press_ratio is not None:
        return press_ratio, dry_ratio, press_ratio
    return None, dry_ratio, press_ratio


def compute_slot_free_ratio(raw: dict[str, Any]) -> float | None:
    direct = _finite_float(raw.get("slot_capacity_ratio"))
    if direct is not None:
        return max(0.0, min(1.0, direct))
    slots = raw.get("courier_slots")
    if isinstance(slots, list) and slots:
        total_rem = 0.0
        total_cap = 0.0
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            rem = _finite_float(slot.get("remaining"))
            cap = _finite_float(slot.get("capacity"))
            if rem is None or cap is None:
                continue
            total_rem += max(0.0, rem)
            total_cap += max(1e-6, cap)
        if total_cap > 0:
            return max(0.0, min(1.0, total_rem / total_cap))
    return None


def normalize_roster(payload: dict[str, Any]) -> list[RosterUnit]:
    """Build the expected plant roster from explicit roster or the plant entries."""
    roster: list[RosterUnit] = []
    seen: set[str] = set()

    def _add(pid: Any, zid: Any) -> None:
        plant_id = str(pid).strip()
        if not plant_id or plant_id in seen:
            return
        seen.add(plant_id)
        roster.append(RosterUnit(plant_id=plant_id, zone_id=str(zid or "UNKNOWN_ZONE")))

    explicit = payload.get("roster")
    if isinstance(explicit, list):
        for item in explicit:
            if isinstance(item, dict):
                _add(
                    item.get("plant_id") or item.get("id") or item.get("plant"),
                    item.get("zone_id") or item.get("zone") or item.get("district_id"),
                )
            else:
                _add(item, payload.get("zone_id"))

    plants = payload.get("plants")
    if isinstance(plants, list):
        for item in plants:
            if isinstance(item, dict):
                _add(
                    item.get("plant_id") or item.get("id") or item.get("plant"),
                    item.get("zone_id") or item.get("zone") or item.get("district_id") or item.get("business_zone"),
                )

    expected_ids = payload.get("expected_plant_ids")
    if isinstance(expected_ids, list):
        zones_map = payload.get("plant_zones") if isinstance(payload.get("plant_zones"), dict) else {}
        for pid in expected_ids:
            _add(pid, zones_map.get(str(pid), payload.get("zone_id")))

    return roster


def normalize_plant_evidence(
    raw: dict[str, Any],
    *,
    obs_ts: int,
    timeout_sec: int,
    dry_w: float,
    press_w: float,
) -> PlantEvidence:
    plant_id = str(
        _pick(raw, ("plant_id", "id", "plant", "plant_code"), "UNKNOWN_PLANT")
    )
    zone_id = str(
        _pick(raw, ("zone_id", "zone", "district_id", "business_zone", "cbd_id"), "UNKNOWN_ZONE")
    )

    state_token = str(_pick(raw, ("report_state", "state", "report_status"), "") or "").strip().lower()
    status_token = str(raw.get("status") or "").strip().lower()
    reported_flag = raw.get("reported", raw.get("is_reported"))
    missing_flag = bool(raw.get("missing", False))

    is_missing = (
        reported_flag is False
        or missing_flag
        or state_token in MISSING_STATE_TOKENS
        or status_token in MISSING_STATE_TOKENS
    )
    reason = str(raw.get("missing_reason") or raw.get("reason") or "") or None

    weighted_load, dry_ratio, press_ratio = compute_weighted_load(raw, dry_w=dry_w, press_w=press_w)
    slot_ratio = compute_slot_free_ratio(raw)
    telemetry_ts = _finite_float(raw.get("telemetry_ts"))
    telemetry_ts_int = int(telemetry_ts) if telemetry_ts is not None else None
    fresh = True
    if telemetry_ts_int is not None and obs_ts is not None:
        fresh = (obs_ts - telemetry_ts_int) <= timeout_sec

    if not is_missing and weighted_load is None:
        # An entry with no usable load evidence is an effective report gap.
        is_missing = True
        reason = reason or "NO_LOAD_EVIDENCE"

    correction = raw.get("correction") if isinstance(raw.get("correction"), dict) else None

    return PlantEvidence(
        plant_id=plant_id,
        zone_id=zone_id,
        is_missing=is_missing,
        weighted_load=weighted_load if not is_missing else weighted_load,
        dry_clean_ratio=dry_ratio,
        pressing_ratio=press_ratio,
        slot_capacity_ratio=slot_ratio,
        telemetry_ts=telemetry_ts_int,
        fresh=fresh,
        raw_status=status_token or state_token or ("missing" if is_missing else "reported"),
        missing_reason=reason,
        correction=correction,
    )


def _merge_policy(policy: dict[str, Any] | None, overrides: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_DUTY_POLICY)
    if policy:
        for key, value in policy.items():
            if key in DEFAULT_DUTY_POLICY or key.startswith("duty_") or key.startswith("psi_"):
                merged[key] = value
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value
    return merged


def _synthetic_generation(baseline: BaselineSnapshot) -> OperatorGenerationSpec:
    return OperatorGenerationSpec(
        generation_id=f"baseline::{baseline.baseline_id}@v{baseline.version}",
        version=baseline.version,
        effective_from=0,
        effective_to=10**12,
        config_hash=baseline.config_hash,
        upstream_digest=baseline.config_hash,
        params={"baseline_source": baseline.source},
    )


def adjudicate_batch(
    *,
    payload: dict[str, Any],
    baseline: BaselineSnapshot,
    generation: OperatorGenerationSpec | None,
    policy: dict[str, Any] | None = None,
    is_correction: bool = False,
    correction_digest: str | None = None,
    input_digest: str | None = None,
) -> AdjudicationResult:
    """Run the evidence-scoped ruling for one batch snapshot."""
    batch_id = str(payload.get("batch_id") or payload.get("batch") or "UNNAMED_BATCH")
    revision = int(payload.get("revision", payload.get("snapshot_revision", 1)) or 1)
    obs_ts = int(payload.get("obs_ts") or payload.get("observed_at") or 0)
    merged_policy = _merge_policy(policy, payload.get("policy_overrides") if isinstance(payload.get("policy_overrides"), dict) else None)

    dry_w = float(generation.params.get("dry_clean_weight", merged_policy["dry_clean_weight"]) if generation else merged_policy["dry_clean_weight"])
    press_w = float(generation.params.get("pressing_weight", merged_policy["pressing_weight"]) if generation else merged_policy["pressing_weight"])

    roster = normalize_roster(payload)
    plant_raws = payload.get("plants") if isinstance(payload.get("plants"), list) else []
    evidence_by_id: dict[str, PlantEvidence] = {}
    for raw in plant_raws:
        if not isinstance(raw, dict):
            continue
        ev = normalize_plant_evidence(
            raw,
            obs_ts=obs_ts,
            timeout_sec=int(merged_policy["telemetry_timeout_sec"]),
            dry_w=dry_w,
            press_w=press_w,
        )
        evidence_by_id[ev.plant_id] = ev

    # Roster units without any plant entry are implicit missing reports.
    evidences: list[PlantEvidence] = []
    for unit in roster:
        ev = evidence_by_id.get(unit.plant_id)
        if ev is None:
            ev = PlantEvidence(
                plant_id=unit.plant_id,
                zone_id=unit.zone_id,
                is_missing=True,
                raw_status="missing",
                missing_reason="NO_TELEMETRY_ENTRY",
            )
        else:
            # Zone from the roster is authoritative for grouping.
            if ev.zone_id == "UNKNOWN_ZONE":
                ev = PlantEvidence(
                    plant_id=ev.plant_id,
                    zone_id=unit.zone_id,
                    is_missing=ev.is_missing,
                    weighted_load=ev.weighted_load,
                    dry_clean_ratio=ev.dry_clean_ratio,
                    pressing_ratio=ev.pressing_ratio,
                    slot_capacity_ratio=ev.slot_capacity_ratio,
                    telemetry_ts=ev.telemetry_ts,
                    fresh=ev.fresh,
                    raw_status=ev.raw_status,
                    missing_reason=ev.missing_reason,
                    correction=ev.correction,
                )
        evidences.append(ev)

    reported = [ev for ev in evidences if not ev.is_missing]
    missing = [ev for ev in evidences if ev.is_missing]
    missing_count = len(missing)
    total = len(roster)
    coverage_ratio = (len(reported) / total) if total else 0.0

    zones: dict[str, dict[str, list[PlantEvidence]]] = {}
    for ev in evidences:
        bucket = zones.setdefault(ev.zone_id, {"reported": [], "missing": []})
        bucket["reported" if not ev.is_missing else "missing"].append(ev)

    full_missing_zones = sorted(zid for zid, bucket in zones.items() if not bucket["reported"])
    partial_zones = sorted(zid for zid, bucket in zones.items() if bucket["reported"] and bucket["missing"])

    baseline_ref = baseline.ref_dict()
    items: list[DutyAlertItem] = []

    def _item(
        *,
        code: str,
        scope_type: str,
        scope_id: str,
        severity: str,
        status: str,
        message: str,
        evidence: dict[str, Any],
        zone_id: str | None = None,
        plant_id: str | None = None,
    ) -> DutyAlertItem:
        alert_id = alert_logical_id(batch_id, code, scope_type, scope_id)
        return DutyAlertItem(
            alert_id=alert_id,
            alert_code=code,
            scope_type=scope_type,
            scope_id=scope_id,
            severity=severity,
            status=status,
            message=message,
            evidence=evidence,
            zone_id=zone_id,
            plant_id=plant_id,
            baseline_ref=baseline_ref,
        )

    overflow_threshold = float(merged_policy["duty_overflow_load_threshold"])
    critical_threshold = float(merged_policy["duty_critical_load_threshold"])

    # 1) Evidence-scoped overflow alerts from already-reported plants (never wait).
    for ev in sorted(reported, key=lambda e: e.plant_id):
        if ev.weighted_load is None or not math.isfinite(ev.weighted_load):
            continue
        load = float(ev.weighted_load)
        if load < overflow_threshold:
            continue
        severity = "critical" if load >= critical_threshold else "alert"
        items.append(
            _item(
                code=CODE_OVERFLOW_RISK,
                scope_type="plant",
                scope_id=ev.plant_id,
                severity=severity,
                status=ALERT_ACTIVE,
                zone_id=ev.zone_id,
                plant_id=ev.plant_id,
                message=(
                    f"工厂 {ev.plant_id}（商圈 {ev.zone_id}）已上报综合负荷 {load:.3f}，"
                    f"达到爆仓阈值 {overflow_threshold:.2f}"
                    + (f"（≥ 严重阈值 {critical_threshold:.2f}）" if severity == "critical" else "")
                    + "；依据在取证据立即告警，不等齐缺报工厂。"
                ),
                evidence={
                    "weighted_plant_load": load,
                    "dry_clean_ratio": ev.dry_clean_ratio,
                    "pressing_ratio": ev.pressing_ratio,
                    "overflow_threshold": overflow_threshold,
                    "critical_threshold": critical_threshold,
                    "slot_free_ratio": ev.slot_capacity_ratio,
                    "telemetry_ts": ev.telemetry_ts,
                    "fresh": ev.fresh,
                    "raw_status": ev.raw_status,
                    "correction": ev.correction,
                },
            )
        )

    # 2) Whole-district missing -> explicit PENDING_CONFIRMATION marks.
    for zid in full_missing_zones:
        bucket = zones[zid]
        missing_plants = [ev.plant_id for ev in bucket["missing"]]
        items.append(
            _item(
                code=CODE_ZONE_PENDING,
                scope_type="zone",
                scope_id=zid,
                severity="warn",
                status=ALERT_PENDING,
                zone_id=zid,
                message=(
                    f"整片商圈 {zid} 的 {len(missing_plants)} 家工厂全部缺报，"
                    "负荷漂移评估标记为待确认（PENDING_CONFIRMATION），不据空样本生成全网告警。"
                ),
                evidence={
                    "zone_id": zid,
                    "roster_count": len(missing_plants),
                    "missing_plant_ids": missing_plants,
                    "missing_reasons": {ev.plant_id: ev.missing_reason for ev in bucket["missing"]},
                    "coverage_ratio": 0.0,
                },
            )
        )

    # 3) Concentrated factory missing -> batch-scoped coverage alert listing scope.
    missing_ratio = (len(missing) / total) if total else 0.0
    collective = (
        len(missing) >= int(merged_policy["duty_collective_missing_min_plants"])
        and missing_ratio >= float(merged_policy["duty_collective_missing_ratio"])
    )
    if collective:
        items.append(
            _item(
                code=CODE_COLLECTIVE_MISSING,
                scope_type="batch",
                scope_id=batch_id,
                severity="alert" if missing_ratio >= 0.5 else "warn",
                status=ALERT_ACTIVE,
                message=(
                    f"批次 {batch_id} 出现工厂集中缺报：{len(missing)}/{total} 家未上报"
                    f"（覆盖率 {coverage_ratio:.1%}），涉及商圈 {sorted({ev.zone_id for ev in missing})}；"
                    "告警范围裁定为缺报工厂清单与受影响商圈，剩余样本不与全网基线直接比较定罚。"
                ),
                evidence={
                    "missing_count": len(missing),
                    "total_count": total,
                    "reported_count": len(reported),
                    "coverage_ratio": round(coverage_ratio, 6),
                    "missing_ratio": round(missing_ratio, 6),
                    "threshold_ratio": float(merged_policy["duty_collective_missing_ratio"]),
                    "missing_plants": [
                        {"plant_id": ev.plant_id, "zone_id": ev.zone_id, "reason": ev.missing_reason}
                        for ev in sorted(missing, key=lambda e: (e.zone_id, e.plant_id))
                    ],
                    "affected_zones": sorted({ev.zone_id for ev in missing}),
                    "full_missing_zones": full_missing_zones,
                    "partial_zones": partial_zones,
                },
            )
        )

    # 4) PSI against the pinned baseline for the reported residual (diagnostic only
    #    unless coverage is complete and sample evidence is sufficient).
    psi_diagnostic: dict[str, Any] | None = None
    guardrails: list[dict[str, Any]] = []
    observed_loads = [ev.weighted_load for ev in reported if ev.weighted_load is not None]
    if observed_loads:
        synth_gen = _synthetic_generation(baseline)
        psi_report = compute_bucket_psi(
            list(baseline.expected_probs),
            observed_loads,
            list(baseline.bin_edges),
            synth_gen,
            floor_eps=float(merged_policy["psi_floor_eps"]),
            warn_thresh=float(merged_policy["psi_warn_threshold"]),
            alert_thresh=float(merged_policy["psi_alert_threshold"]),
        )
        psi_diagnostic = {"psi_report": psi_report.to_dict(), "baseline_ref": baseline_ref, "scope": "reported_residual"}

        if missing_count > 0:
            guardrails.append(
                {
                    "code": REJECT_RESIDUAL_VS_NETWORK,
                    "decision": "NOT_ALERTED",
                    "reason": (
                        "Coverage is incomplete; the remaining reported plants are a biased subset "
                        "of the network roster. PSI against the full-network reference would be a "
                        "composition artifact and cause false drift alerts."
                    ),
                    "psi_value": psi_report.psi_value,
                    "severity": psi_report.severity,
                    "sample_count": psi_report.sample_count,
                    "missing_count": missing_count,
                    "coverage_ratio": round(coverage_ratio, 6),
                    "baseline_ref": baseline_ref,
                }
            )
        elif len(observed_loads) < int(merged_policy["duty_psi_min_sample_count"]):
            guardrails.append(
                {
                    "code": REJECT_INSUFFICIENT_SAMPLES,
                    "decision": "DIAGNOSTIC_ONLY",
                    "reason": (
                        f"Complete coverage but only {len(observed_loads)} samples; duty PSI alerts "
                        f"require at least {int(merged_policy['duty_psi_min_sample_count'])} plants."
                    ),
                    "psi_value": psi_report.psi_value,
                    "severity": psi_report.severity,
                    "sample_count": len(observed_loads),
                    "min_sample_count": int(merged_policy["duty_psi_min_sample_count"]),
                    "baseline_ref": baseline_ref,
                }
            )
        elif psi_report.severity in ("warn", "alert"):
            items.append(
                _item(
                    code=CODE_BATCH_LOAD_DRIFT,
                    scope_type="batch",
                    scope_id=batch_id,
                    severity=psi_report.severity,
                    status=ALERT_ACTIVE,
                    message=(
                        f"批次 {batch_id} 全量覆盖下负荷分布 PSI={psi_report.psi_value:.4f} "
                        f"（{psi_report.severity}，基线 {baseline.baseline_id} v{baseline.version}）。"
                    ),
                    evidence={
                        "psi_value": psi_report.psi_value,
                        "status_code": psi_report.status_code,
                        "empty_bin_count": psi_report.empty_bin_count,
                        "sample_count": psi_report.sample_count,
                        "bin_count": psi_report.bin_count,
                        "observed_distribution": list(psi_report.observed_distribution),
                        "warn_threshold": float(merged_policy["psi_warn_threshold"]),
                        "alert_threshold": float(merged_policy["psi_alert_threshold"]),
                        "baseline_ref": baseline_ref,
                    },
                )
            )

    # 5) Zone-scoped PSI only for zones with complete roster coverage and enough samples.
    zone_psi: list[dict[str, Any]] = []
    zone_min_samples = int(merged_policy["duty_zone_psi_min_sample_count"])
    for zid in sorted(zones):
        bucket = zones[zid]
        zone_loads = [ev.weighted_load for ev in bucket["reported"] if ev.weighted_load is not None]
        roster_count = len(bucket["reported"]) + len(bucket["missing"])
        complete = not bucket["missing"] and roster_count > 0
        entry: dict[str, Any] = {
            "zone_id": zid,
            "roster_count": roster_count,
            "reported_count": len(bucket["reported"]),
            "complete_coverage": complete,
            "evaluated": False,
        }
        if complete and len(zone_loads) >= zone_min_samples and zone_loads:
            synth_gen = _synthetic_generation(baseline)
            zpsi = compute_bucket_psi(
                list(baseline.expected_probs),
                zone_loads,
                list(baseline.bin_edges),
                synth_gen,
                floor_eps=float(merged_policy["psi_floor_eps"]),
                warn_thresh=float(merged_policy["psi_warn_threshold"]),
                alert_thresh=float(merged_policy["psi_alert_threshold"]),
            )
            entry["evaluated"] = True
            entry["psi_value"] = zpsi.psi_value
            entry["severity"] = zpsi.severity
            entry["status_code"] = zpsi.status_code
            entry["baseline_version"] = baseline.version
            if zpsi.severity in ("warn", "alert"):
                items.append(
                    _item(
                        code=CODE_ZONE_LOAD_DRIFT,
                        scope_type="zone",
                        scope_id=zid,
                        severity=zpsi.severity,
                        status=ALERT_ACTIVE,
                        zone_id=zid,
                        message=(
                            f"商圈 {zid} 全量覆盖切片 PSI={zpsi.psi_value:.4f}（{zpsi.severity}），"
                            f"分桶与参考比例均来自基线 {baseline.baseline_id} v{baseline.version}。"
                        ),
                        evidence={
                            "psi_value": zpsi.psi_value,
                            "status_code": zpsi.status_code,
                            "sample_count": zpsi.sample_count,
                            "observed_distribution": list(zpsi.observed_distribution),
                            "baseline_ref": baseline_ref,
                        },
                    )
                )
        zone_psi.append(entry)

    has_active = any(item.status == ALERT_ACTIVE for item in items)
    has_pending = any(item.status == ALERT_PENDING for item in items)
    verdict = VERDICT_HAS_ACTIVE if has_active else (VERDICT_PENDING if has_pending else VERDICT_ALL_CLEAR)

    if input_digest is None:
        input_digest = stable_config_hash(
            {
                "batch_id": batch_id,
                "revision": revision,
                "plants": payload.get("plants"),
                "roster": payload.get("roster"),
                "corrections": payload.get("corrections"),
                "baseline_id": baseline.baseline_id,
                "baseline_version": baseline.version,
                "baseline_hash": baseline.config_hash,
            }
        )

    coverage = {
        "total_plants": total,
        "reported_count": len(reported),
        "missing_count": len(missing),
        "coverage_ratio": round(coverage_ratio, 6),
        "collective_missing": collective,
        "full_missing_zones": full_missing_zones,
        "partial_zones": partial_zones,
        "zones": {
            zid: {
                "roster_count": len(b["reported"]) + len(b["missing"]),
                "reported_count": len(b["reported"]),
                "missing_plant_ids": [ev.plant_id for ev in b["missing"]],
            }
            for zid, b in sorted(zones.items())
        },
    }

    if correction_digest is None and isinstance(payload.get("corrections"), list) and payload["corrections"]:
        correction_digest = stable_config_hash(payload["corrections"])

    return AdjudicationResult(
        batch_id=batch_id,
        revision=revision,
        obs_ts=obs_ts,
        verdict=verdict,
        items=items,
        coverage=coverage,
        psi_diagnostic=psi_diagnostic,
        zone_psi=zone_psi,
        guardrail_rejections=guardrails,
        is_correction=is_correction,
        correction_digest=correction_digest,
        input_digest=input_digest,
        policy=merged_policy,
    )
