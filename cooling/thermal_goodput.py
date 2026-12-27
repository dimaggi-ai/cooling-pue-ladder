"""Simulated collective goodput and useful accelerator equivalents per facility MW.

Extends the cooling ladder from facility PUE alone to coherent-cluster thermal
envelope evaluation and useful capacity per total facility MW:
- Evaluates Air, Rear-Door Heat Exchanger (RDHx), Direct-to-Chip (DTC) Liquid, and Immersion
  across high-density AI racks.
- Uses ladder ceilings and PUE, with explicit heat and pump-failover penalties.
- Models throttling from rack loading relative to available cooling capacity.
- Captures the synchronous collective cascade: a single thermally throttled hot rack inside a
  coherent NVLink/InfiniBand/ICI training domain slows the entire gang to the slowest rank
  (`max(rack_it_kw, hottest_rack_it_kw)`), while total facility MW scales with average `rack_it_kw`.
- Enforces the lower of the ladder and stress cutoffs and keeps
  thermal fit (`thermal_admitted`) strictly separate from simulated coherent-cluster admission
  (`coherent_cluster_admitted`), which requires an explicit upstream coherent-fabric qualification.

All outputs are labelled `SIMULATED`; cooling tier ceilings carry dated `ASSUMPTION` provenance.
"""

from __future__ import annotations

import datetime
import json
import math
import re
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import ladder

_CANONICAL_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")

MIN_RACK_IT_KW = 0.1
MAX_RACK_IT_KW = 10_000.0
MIN_AMBIENT_EXCURSION_C = -40.0
MAX_AMBIENT_EXCURSION_C = 60.0
MAX_RACKS = 100_000
MAX_ACCELERATORS_PER_FABRIC = 100_000_000
MAX_SCALE_OUT_OVERSUBSCRIPTION = 1_000.0
MAX_BANDWIDTH_GBPS = 10_000_000.0
HARD_REFUSAL_MULTIPLIER = 1.35
CLIMATE = "temperate"
WATER_MODE = "evaporative"

FABRIC_STATUS_THERMAL_ONLY = "thermal_envelope_only_requires_upstream_fabric_v1"
FABRIC_STATUS_UPSTREAM_BOUND = "upstream_fabric_bound"


@dataclass(frozen=True)
class CoolingTierSpec:
    tier_id: str
    rung_name: str
    has_cdu_loop: bool
    n_plus_1_cdu_supported: bool
    evidence_class: str = "ASSUMPTION"
    as_of: str = "2026-06-01"
    source: str = "cooling.ladder.RUNGS and cooling.ladder.pue with simulated heat and pump penalties"

    @property
    def max_rack_kw_unthrottled(self) -> float:
        return ladder.rung(self.rung_name).max_kw_per_rack

    @property
    def base_pue(self) -> float:
        return ladder.pue(ladder.rung(self.rung_name), CLIMATE, WATER_MODE)


COOLING_TIERS: Mapping[str, CoolingTierSpec] = MappingProxyType({
    "air": CoolingTierSpec("air", "contained-air", has_cdu_loop=False, n_plus_1_cdu_supported=False),
    "rdhx": CoolingTierSpec("rdhx", "rear-door-hx", has_cdu_loop=True, n_plus_1_cdu_supported=True),
    "dtc_liquid": CoolingTierSpec("dtc_liquid", "direct-to-chip", has_cdu_loop=True, n_plus_1_cdu_supported=True),
    "immersion": CoolingTierSpec("immersion", "immersion", has_cdu_loop=True, n_plus_1_cdu_supported=True),
})


def _require_nonempty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"{name} must be a non-empty printable string, got {value!r}")
    return value


def _require_strict_bool(name: str, value: Any) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return value


def _require_positive_int(name: str, value: Any, *, maximum: Optional[int] = None) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value!r}")
    return value


def _bounded_float(
    name: str,
    value: Any,
    *,
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
    strict_min: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows float range: {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None:
        if strict_min:
            if fval <= minimum:
                raise ValueError(f"{name} must be > {minimum}, got {value!r}")
        else:
            if fval < minimum:
                raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    if maximum is not None and fval > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value!r}")
    return fval


def _parse_iso_date(value: Any, field: str) -> datetime.date:
    if not isinstance(value, str) or not _CANONICAL_ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"{field} must be canonical YYYY-MM-DD, got {value!r}")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid calendar date: {value!r}") from exc


def _resolve_reference_date(reference_date: Optional[datetime.date]) -> datetime.date:
    if reference_date is None:
        return datetime.date.today()
    if type(reference_date) is not datetime.date:
        raise ValueError(f"reference_date must be a datetime.date, got {reference_date!r}")
    return reference_date


@dataclass(frozen=True)
class UpstreamFabricQualification:
    """Explicit upstream coherent-fabric qualification bound to site, fabric, and workload."""

    qualification_id: str
    site_id: str
    fabric_id: str
    workload_id: str
    scale_up_domain_size: int
    scale_out_bw_gbps_per_accel: float
    storage_checkpoint_bw_gbps: float
    qualified_as_of: str
    evidence_class: str = "SIMULATED"


@dataclass(frozen=True)
class CoherentThermalCluster:
    """Single-site cluster paired with rack power density and optional upstream fabric binding."""

    fabric_id: str
    single_coherent_site: bool
    accelerators: int
    max_accelerators_per_fabric: int
    accelerators_per_rack: int
    rack_it_kw: float
    scale_out_oversubscription: float
    provenance_as_of: str
    failure_domains: Tuple[str, ...]
    scale_up_domain_size: Optional[int] = None
    hottest_rack_it_kw: Optional[float] = None
    upstream_fabric_qualification: Optional[UpstreamFabricQualification] = None
    site_id: Optional[str] = None
    workload_id: Optional[str] = None
    min_scale_out_bw_gbps_per_accel: Optional[float] = None
    min_storage_checkpoint_bw_gbps: Optional[float] = None
    max_proof_age_days: Optional[int] = None


@dataclass(frozen=True)
class ThermalGoodputResult:
    fabric_id: str
    tier_id: str
    rung_name: str
    climate: str
    water_mode: str
    base_pue: float
    single_coherent_site: bool
    accelerators: int
    accelerators_per_rack: int
    max_accelerators_per_fabric: int
    failure_domains: Tuple[str, ...]
    scale_out_oversubscription: float
    ambient_excursion_c: float
    min_goodput_floor: float
    cdu_pump_failover: bool
    allow_retrospective_assumptions: bool
    max_proof_age_days: Optional[int]
    proof_age_days: Optional[int]
    rack_count: int
    rack_it_kw: float
    cluster_hottest_rack_it_kw: Optional[float]
    scenario_hottest_rack_it_kw: Optional[float]
    hottest_rack_it_kw: float
    rack_load_profile: str
    nameplate_max_rack_kw: float
    effective_derated_max_rack_kw: float
    derated_cutoff_rack_kw: float
    hard_cutoff_rack_kw: float
    effective_pue: float
    total_facility_mw: float
    thermal_throttle_ratio: float  # 1.0 = unthrottled, <1.0 = clock-throttled
    collective_goodput_ratio: float
    useful_accelerators: float
    useful_accelerators_per_facility_mw: float
    cdu_failover_applied: bool
    cdu_failover_note: str
    thermal_admitted: bool
    coherent_cluster_admitted: bool
    fabric_qualification_status: str
    upstream_qualification_id: Optional[str]
    requested_site_id: Optional[str]
    requested_workload_id: Optional[str]
    requested_scale_up_domain_size: Optional[int]
    requested_min_scale_out_bw_gbps_per_accel: Optional[float]
    requested_min_storage_checkpoint_bw_gbps: Optional[float]
    qualified_site_id: Optional[str]
    qualified_fabric_id: Optional[str]
    qualified_workload_id: Optional[str]
    qualified_scale_up_domain_size: Optional[int]
    qualified_scale_out_bw_gbps_per_accel: Optional[float]
    qualified_storage_checkpoint_bw_gbps: Optional[float]
    upstream_qualified_as_of: Optional[str]
    upstream_qualification_evidence_class: Optional[str]
    refusal_reason: Optional[str]
    coherent_refusal_reason: Optional[str]
    tier_as_of: str
    cluster_as_of: str
    reference_date: str
    tier_source: str
    tier_evidence_class: str
    retrospective_assumptions_used: bool
    evidence_class: str = "SIMULATED"

    @property
    def capacity_basis(self) -> str:
        """A refused or unbound simulation can inform diagnostics only."""
        return "qualified_simulation" if self.coherent_cluster_admitted else "diagnostic_only"

    def to_dict(self) -> Dict[str, Any]:
        # Keep the exact floats used in the decision, including adjacent inputs
        # that would collapse to one value at presentation precision.
        row = asdict(self)
        row["schema_version"] = "thermal-goodput/v1"
        row["failure_domains"] = list(self.failure_domains)
        row["capacity_basis"] = self.capacity_basis
        return row


def _validate_upstream_qualification(
    qual: UpstreamFabricQualification,
    *,
    cluster_site_id: Optional[str],
    cluster_fabric_id: str,
    cluster_workload_id: Optional[str],
    cluster_scale_up_domain_size: Optional[int],
    cluster_min_scale_out_bw_gbps_per_accel: Optional[float],
    cluster_min_storage_checkpoint_bw_gbps: Optional[float],
    max_proof_age_days: Optional[int],
    cluster_date: datetime.date,
    ref_date: datetime.date,
) -> None:
    if not isinstance(qual, UpstreamFabricQualification):
        raise ValueError(
            f"upstream_fabric_qualification must be UpstreamFabricQualification or None, got {qual!r}"
        )
    _require_nonempty_str("upstream_fabric_qualification.qualification_id", qual.qualification_id)
    _require_nonempty_str("upstream_fabric_qualification.site_id", qual.site_id)
    _require_nonempty_str("upstream_fabric_qualification.fabric_id", qual.fabric_id)
    _require_nonempty_str("upstream_fabric_qualification.workload_id", qual.workload_id)
    if cluster_site_id is None:
        raise ValueError(
            "Refused: upstream fabric binding requires explicit cluster site_id"
        )
    if cluster_workload_id is None:
        raise ValueError(
            "Refused: upstream fabric binding requires explicit cluster workload_id"
        )
    if cluster_scale_up_domain_size is None:
        raise ValueError(
            "Refused: upstream fabric binding requires explicit cluster scale_up_domain_size"
        )
    if cluster_min_scale_out_bw_gbps_per_accel is None:
        raise ValueError(
            "Refused: upstream fabric binding requires explicit cluster min_scale_out_bw_gbps_per_accel"
        )
    if cluster_min_storage_checkpoint_bw_gbps is None:
        raise ValueError(
            "Refused: upstream fabric binding requires explicit cluster min_storage_checkpoint_bw_gbps"
        )
    if qual.site_id != cluster_site_id:
        raise ValueError(
            f"Refused: upstream qualification site_id ({qual.site_id!r}) "
            f"does not match cluster site_id ({cluster_site_id!r})"
        )
    if qual.fabric_id != cluster_fabric_id:
        raise ValueError(
            f"Refused: upstream qualification fabric_id ({qual.fabric_id!r}) "
            f"does not match cluster fabric_id ({cluster_fabric_id!r})"
        )
    if qual.workload_id != cluster_workload_id:
        raise ValueError(
            f"Refused: upstream qualification workload_id ({qual.workload_id!r}) "
            f"does not match cluster workload_id ({cluster_workload_id!r})"
        )
    q_scale_up = _require_positive_int(
        "upstream_fabric_qualification.scale_up_domain_size",
        qual.scale_up_domain_size,
        maximum=MAX_ACCELERATORS_PER_FABRIC,
    )
    if q_scale_up != cluster_scale_up_domain_size:
        raise ValueError(
            f"Refused: upstream qualification scale_up_domain_size ({q_scale_up}) "
            f"does not match cluster scale_up_domain_size ({cluster_scale_up_domain_size})"
        )
    q_scale_out_bw = _bounded_float(
        "upstream_fabric_qualification.scale_out_bw_gbps_per_accel",
        qual.scale_out_bw_gbps_per_accel,
        minimum=0.0,
        maximum=MAX_BANDWIDTH_GBPS,
        strict_min=True,
    )
    if q_scale_out_bw < cluster_min_scale_out_bw_gbps_per_accel:
        raise ValueError(
            f"Refused: upstream qualification scale_out_bw_gbps_per_accel ({q_scale_out_bw}) "
            f"is below cluster min_scale_out_bw_gbps_per_accel ({cluster_min_scale_out_bw_gbps_per_accel})"
        )
    q_storage_bw = _bounded_float(
        "upstream_fabric_qualification.storage_checkpoint_bw_gbps",
        qual.storage_checkpoint_bw_gbps,
        minimum=0.0,
        maximum=MAX_BANDWIDTH_GBPS,
        strict_min=True,
    )
    if q_storage_bw < cluster_min_storage_checkpoint_bw_gbps:
        raise ValueError(
            f"Refused: upstream qualification storage_checkpoint_bw_gbps ({q_storage_bw}) "
            f"is below cluster min_storage_checkpoint_bw_gbps ({cluster_min_storage_checkpoint_bw_gbps})"
        )
    qual_date = _parse_iso_date(qual.qualified_as_of, "upstream_fabric_qualification.qualified_as_of")
    cutoff_date = min(cluster_date, ref_date)
    if qual_date > cutoff_date:
        raise ValueError(
            f"Refused: upstream_fabric_qualification.qualified_as_of ({qual.qualified_as_of}) "
            f"cannot be newer than evaluation cutoff ({cutoff_date.isoformat()}; "
            f"cluster_as_of={cluster_date.isoformat()}, reference_date={ref_date.isoformat()})"
        )
    if max_proof_age_days is not None and (cutoff_date - qual_date).days > max_proof_age_days:
        raise ValueError("Refused: upstream qualification exceeds max_proof_age_days at the cluster snapshot")
    if not isinstance(qual.evidence_class, str) or qual.evidence_class not in {"SIMULATED", "MEASURED"}:
        raise ValueError(
            f"upstream_fabric_qualification.evidence_class must be 'SIMULATED' or 'MEASURED', got {qual.evidence_class!r}"
        )


def validate_thermal_cluster(
    cluster: CoherentThermalCluster,
    reference_date: Optional[datetime.date] = None,
) -> Tuple[int, datetime.date, datetime.date]:
    """Validate cluster invariants fail-closed. Returns (rack_count, cluster_as_of, ref_date)."""
    if not isinstance(cluster, CoherentThermalCluster):
        raise ValueError(f"cluster must be a CoherentThermalCluster, got {cluster!r}")

    _require_nonempty_str("fabric_id", cluster.fabric_id)
    single_site = _require_strict_bool("single_coherent_site", cluster.single_coherent_site)
    if single_site is not True:
        raise ValueError("Refused: multi-site inventory cannot be qualified as one coherent fabric")

    if not isinstance(cluster.failure_domains, tuple) or len(cluster.failure_domains) == 0:
        raise ValueError("Refused: failure_domains must be a non-empty tuple of non-empty strings")
    for idx, domain in enumerate(cluster.failure_domains):
        _require_nonempty_str(f"failure_domains[{idx}]", domain)

    ref_date = _resolve_reference_date(reference_date)
    cluster_date = _parse_iso_date(cluster.provenance_as_of, "provenance_as_of")
    if cluster_date > ref_date:
        raise ValueError(
            f"provenance_as_of ({cluster.provenance_as_of}) cannot be dated after reference_date ({ref_date.isoformat()})"
        )

    accelerators = _require_positive_int(
        "accelerators", cluster.accelerators, maximum=MAX_ACCELERATORS_PER_FABRIC
    )
    max_per_fabric = _require_positive_int(
        "max_accelerators_per_fabric",
        cluster.max_accelerators_per_fabric,
        maximum=MAX_ACCELERATORS_PER_FABRIC,
    )
    acc_per_rack = _require_positive_int(
        "accelerators_per_rack", cluster.accelerators_per_rack, maximum=MAX_ACCELERATORS_PER_FABRIC
    )

    explicit_scale_up_domain: Optional[int] = None
    if cluster.scale_up_domain_size is None:
        scale_up_domain = acc_per_rack
    else:
        explicit_scale_up_domain = _require_positive_int(
            "scale_up_domain_size",
            cluster.scale_up_domain_size,
            maximum=MAX_ACCELERATORS_PER_FABRIC,
        )
        scale_up_domain = explicit_scale_up_domain

    if scale_up_domain > max_per_fabric:
        raise ValueError(
            f"Refused: scale_up_domain_size ({scale_up_domain}) exceeds "
            f"max_accelerators_per_fabric ({max_per_fabric})"
        )
    if accelerators > max_per_fabric:
        raise ValueError("Refused: accelerators exceed single-fabric max_accelerators_per_fabric")
    if explicit_scale_up_domain is not None and accelerators < explicit_scale_up_domain:
        raise ValueError("Refused: accelerators cannot fill one requested scale_up_domain_size")
    if cluster.max_proof_age_days is not None and (
        type(cluster.max_proof_age_days) is not int or cluster.max_proof_age_days < 0
    ):
        raise ValueError("max_proof_age_days must be a nonnegative integer or None")

    racks = (accelerators + acc_per_rack - 1) // acc_per_rack
    _require_positive_int("racks", racks, maximum=MAX_RACKS)

    _bounded_float(
        "rack_it_kw", cluster.rack_it_kw, minimum=MIN_RACK_IT_KW, maximum=MAX_RACK_IT_KW
    )
    if cluster.hottest_rack_it_kw is not None:
        _bounded_float(
            "hottest_rack_it_kw",
            cluster.hottest_rack_it_kw,
            minimum=MIN_RACK_IT_KW,
            maximum=MAX_RACK_IT_KW,
        )
    _bounded_float(
        "scale_out_oversubscription",
        cluster.scale_out_oversubscription,
        minimum=1.0,
        maximum=MAX_SCALE_OUT_OVERSUBSCRIPTION,
    )

    cluster_site_id: Optional[str] = None
    if cluster.site_id is not None:
        cluster_site_id = _require_nonempty_str("site_id", cluster.site_id)
    cluster_workload_id: Optional[str] = None
    if cluster.workload_id is not None:
        cluster_workload_id = _require_nonempty_str("workload_id", cluster.workload_id)
    cluster_min_scale_out_bw: Optional[float] = None
    if cluster.min_scale_out_bw_gbps_per_accel is not None:
        cluster_min_scale_out_bw = _bounded_float(
            "min_scale_out_bw_gbps_per_accel",
            cluster.min_scale_out_bw_gbps_per_accel,
            minimum=0.0,
            maximum=MAX_BANDWIDTH_GBPS,
            strict_min=True,
        )
    cluster_min_storage_bw: Optional[float] = None
    if cluster.min_storage_checkpoint_bw_gbps is not None:
        cluster_min_storage_bw = _bounded_float(
            "min_storage_checkpoint_bw_gbps",
            cluster.min_storage_checkpoint_bw_gbps,
            minimum=0.0,
            maximum=MAX_BANDWIDTH_GBPS,
            strict_min=True,
        )

    if cluster.upstream_fabric_qualification is not None:
        _validate_upstream_qualification(
            cluster.upstream_fabric_qualification,
            cluster_site_id=cluster_site_id,
            cluster_fabric_id=cluster.fabric_id,
            cluster_workload_id=cluster_workload_id,
            cluster_scale_up_domain_size=explicit_scale_up_domain,
            cluster_min_scale_out_bw_gbps_per_accel=cluster_min_scale_out_bw,
            cluster_min_storage_checkpoint_bw_gbps=cluster_min_storage_bw,
            max_proof_age_days=cluster.max_proof_age_days,
            cluster_date=cluster_date,
            ref_date=ref_date,
        )

    return racks, cluster_date, ref_date


def evaluate_thermal_goodput(
    cluster: CoherentThermalCluster,
    tier_id: str,
    ambient_excursion_c: float = 0.0,
    cdu_pump_failover: bool = False,
    min_goodput_floor: float = 0.65,
    reference_date: Optional[datetime.date] = None,
    *,
    allow_retrospective_assumptions: bool = False,
    hottest_rack_it_kw: Optional[float] = None,
) -> ThermalGoodputResult:
    """Evaluate facility MW, thermal-throttling collective cascade, and useful accelerators/MW."""
    racks, cluster_date, ref_date = validate_thermal_cluster(cluster, reference_date=reference_date)

    if not isinstance(tier_id, str) or tier_id not in COOLING_TIERS:
        raise ValueError(f"Unknown cooling tier: {tier_id!r}")
    amb_exc = _bounded_float(
        "ambient_excursion_c",
        ambient_excursion_c,
        minimum=MIN_AMBIENT_EXCURSION_C,
        maximum=MAX_AMBIENT_EXCURSION_C,
    )
    _require_strict_bool("cdu_pump_failover", cdu_pump_failover)
    _require_strict_bool("allow_retrospective_assumptions", allow_retrospective_assumptions)
    floor = _bounded_float(
        "min_goodput_floor", min_goodput_floor, minimum=0.0, maximum=1.0, strict_min=True
    )

    tier = COOLING_TIERS[tier_id]
    tier_date = _parse_iso_date(tier.as_of, "tier.as_of")
    tier_is_newer_than_cutoff = (tier_date > ref_date) or (tier_date > cluster_date)
    if tier_is_newer_than_cutoff and not allow_retrospective_assumptions:
        raise ValueError(
            f"Refused: cooling tier {tier_id!r} assumptions dated {tier.as_of} are newer than "
            f"evaluation cutoff (reference_date={ref_date.isoformat()}, cluster_as_of={cluster.provenance_as_of}); "
            f"pass allow_retrospective_assumptions=True to flag a retrospective scenario"
        )
    retrospective_used = bool(tier_is_newer_than_cutoff and allow_retrospective_assumptions)

    mean_rack_kw = float(cluster.rack_it_kw)
    hot_candidates = [mean_rack_kw]
    if cluster.hottest_rack_it_kw is not None:
        hot_candidates.append(float(cluster.hottest_rack_it_kw))
    if hottest_rack_it_kw is not None:
        hot_candidates.append(
            _bounded_float(
                "hottest_rack_it_kw",
                hottest_rack_it_kw,
                minimum=MIN_RACK_IT_KW,
                maximum=MAX_RACK_IT_KW,
            )
        )
    effective_hot_rack_kw = max(hot_candidates)
    if effective_hot_rack_kw > racks * mean_rack_kw:
        raise ValueError(
            f"Refused: hottest_rack_it_kw ({effective_hot_rack_kw}) cannot exceed "
            f"total cluster IT load ({racks} * {mean_rack_kw} = {racks * mean_rack_kw} kW)"
        )
    rack_load_profile = (
        "homogeneous"
        if effective_hot_rack_kw == mean_rack_kw
        else "heterogeneous_hot_rack_subset"
    )

    # Total facility IT power scales with average rack power across all racks.
    total_it_mw = (racks * mean_rack_kw) / 1000.0

    # CDU pump failover only applies to tiers that physically have a CDU liquid loop.
    if cdu_pump_failover:
        if not tier.has_cdu_loop:
            cdu_failover_applied = False
            cdu_failover_note = "not_applicable_no_cdu_loop"
            cdu_pue_penalty = 0.0
            cdu_thermal_derate = 0.0
        elif tier.n_plus_1_cdu_supported:
            cdu_failover_applied = True
            cdu_failover_note = "n_plus_1_redundant_failover"
            cdu_pue_penalty = 0.015
            cdu_thermal_derate = 0.03
        else:
            cdu_failover_applied = True
            cdu_failover_note = "non_redundant_cdu_failover"
            cdu_pue_penalty = 0.08
            cdu_thermal_derate = 0.18
    else:
        cdu_failover_applied = False
        cdu_failover_note = "none"
        cdu_pue_penalty = 0.0
        cdu_thermal_derate = 0.0

    # Positive ambient excursions penalize PUE and derate cooling capacity; colder ambient
    # does not reduce PUE below tier baseline or raise nameplate silicon/rack limits.
    heat_excursion_c = max(0.0, amb_exc)

    # The ladder already includes normal mechanical loads. Only the incremental
    # failover load and ambient stress are added.
    base_pue = tier.base_pue
    eff_pue = base_pue + 0.008 * heat_excursion_c + cdu_pue_penalty
    facility_mw = total_it_mw * eff_pue

    nameplate_ceiling_kw = float(tier.max_rack_kw_unthrottled)
    thermal_derate = 1.0 - 0.012 * heat_excursion_c - cdu_thermal_derate
    if thermal_derate <= 0:
        raise ValueError("No positive cooling capacity remains")
    eff_ceiling_kw = nameplate_ceiling_kw * thermal_derate
    derated_cutoff_kw = eff_ceiling_kw * HARD_REFUSAL_MULTIPLIER
    hard_cutoff_kw = min(nameplate_ceiling_kw, derated_cutoff_kw)

    # In a synchronous collective training job, thermal throttling on the hottest rack
    # caps the entire gang to the slowest rank.
    if effective_hot_rack_kw <= eff_ceiling_kw:
        throttle_ratio = 1.0
    else:
        overload = (effective_hot_rack_kw - eff_ceiling_kw) / eff_ceiling_kw
        throttle_ratio = max(0.20, 1.0 / (1.0 + 1.15 * overload))

    fabric_eff = 0.90 / (1.0 + 0.12 * (float(cluster.scale_out_oversubscription) - 1.0))
    collective_goodput = throttle_ratio * fabric_eff
    useful_acc = cluster.accelerators * collective_goodput

    # Validate denominators and derived metrics are strictly finite and positive before admission.
    if not math.isfinite(facility_mw) or facility_mw <= 0.0:
        raise ValueError(f"Derived total_facility_mw must be finite and > 0, got {facility_mw!r}")
    useful_per_mw = useful_acc / facility_mw

    for metric_name, metric_val in (
        ("total_it_mw", total_it_mw),
        ("effective_pue", eff_pue),
        ("total_facility_mw", facility_mw),
        ("nameplate_max_rack_kw", nameplate_ceiling_kw),
        ("effective_derated_max_rack_kw", eff_ceiling_kw),
        ("derated_cutoff_rack_kw", derated_cutoff_kw),
        ("hard_cutoff_rack_kw", hard_cutoff_kw),
        ("thermal_throttle_ratio", throttle_ratio),
        ("collective_goodput_ratio", collective_goodput),
        ("useful_accelerators", useful_acc),
        ("useful_accelerators_per_facility_mw", useful_per_mw),
    ):
        if not math.isfinite(metric_val):
            raise ValueError(f"Derived metric {metric_name} must be finite, got {metric_val!r}")

    refusal: Optional[str] = None
    thermal_admitted = True
    if effective_hot_rack_kw > hard_cutoff_kw:
        thermal_admitted = False
        binding = "ladder" if nameplate_ceiling_kw <= derated_cutoff_kw else "derated"
        refusal = (
            f"thermal_envelope_exceeded:hot_rack_kw={effective_hot_rack_kw}"
            f">hard_cutoff_rack_kw({hard_cutoff_kw}),binding={binding}"
        )
    elif collective_goodput < floor:
        thermal_admitted = False
        refusal = f"goodput_below_floor:{collective_goodput}<{floor}"

    qual = cluster.upstream_fabric_qualification
    req_min_scale_out_bw = (
        float(cluster.min_scale_out_bw_gbps_per_accel)
        if cluster.min_scale_out_bw_gbps_per_accel is not None
        else None
    )
    req_min_storage_bw = (
        float(cluster.min_storage_checkpoint_bw_gbps)
        if cluster.min_storage_checkpoint_bw_gbps is not None
        else None
    )
    if qual is not None:
        fabric_status = FABRIC_STATUS_UPSTREAM_BOUND
        upstream_qual_id: Optional[str] = qual.qualification_id
        qualified_site_id: Optional[str] = qual.site_id
        qualified_fabric_id: Optional[str] = qual.fabric_id
        qualified_workload_id: Optional[str] = qual.workload_id
        qualified_scale_up_domain_size: Optional[int] = qual.scale_up_domain_size
        qualified_scale_out_bw: Optional[float] = float(qual.scale_out_bw_gbps_per_accel)
        qualified_storage_bw: Optional[float] = float(qual.storage_checkpoint_bw_gbps)
        upstream_qualified_as_of: Optional[str] = qual.qualified_as_of
        upstream_qual_evidence_class: Optional[str] = qual.evidence_class
        coherent_admitted = thermal_admitted
        coherent_refusal = refusal
    else:
        fabric_status = FABRIC_STATUS_THERMAL_ONLY
        upstream_qual_id = None
        qualified_site_id = None
        qualified_fabric_id = None
        qualified_workload_id = None
        qualified_scale_up_domain_size = None
        qualified_scale_out_bw = None
        qualified_storage_bw = None
        upstream_qualified_as_of = None
        upstream_qual_evidence_class = None
        coherent_admitted = False
        coherent_refusal = (
            refusal
            if not thermal_admitted
            else f"upstream_fabric_qualification_required:{FABRIC_STATUS_THERMAL_ONLY}"
        )

    result = ThermalGoodputResult(
        fabric_id=cluster.fabric_id,
        tier_id=tier_id,
        rung_name=tier.rung_name,
        climate=CLIMATE,
        water_mode=WATER_MODE,
        base_pue=base_pue,
        single_coherent_site=cluster.single_coherent_site,
        accelerators=cluster.accelerators,
        accelerators_per_rack=cluster.accelerators_per_rack,
        max_accelerators_per_fabric=cluster.max_accelerators_per_fabric,
        failure_domains=cluster.failure_domains,
        scale_out_oversubscription=cluster.scale_out_oversubscription,
        ambient_excursion_c=amb_exc,
        min_goodput_floor=floor,
        cdu_pump_failover=cdu_pump_failover,
        allow_retrospective_assumptions=allow_retrospective_assumptions,
        max_proof_age_days=cluster.max_proof_age_days,
        proof_age_days=(
            (cluster_date - datetime.date.fromisoformat(qual.qualified_as_of)).days if qual is not None else None
        ),
        rack_count=racks,
        rack_it_kw=mean_rack_kw,
        cluster_hottest_rack_it_kw=cluster.hottest_rack_it_kw,
        scenario_hottest_rack_it_kw=hottest_rack_it_kw,
        hottest_rack_it_kw=effective_hot_rack_kw,
        rack_load_profile=rack_load_profile,
        nameplate_max_rack_kw=nameplate_ceiling_kw,
        effective_derated_max_rack_kw=eff_ceiling_kw,
        derated_cutoff_rack_kw=derated_cutoff_kw,
        hard_cutoff_rack_kw=hard_cutoff_kw,
        effective_pue=eff_pue,
        total_facility_mw=facility_mw,
        thermal_throttle_ratio=throttle_ratio,
        collective_goodput_ratio=collective_goodput,
        useful_accelerators=useful_acc,
        useful_accelerators_per_facility_mw=useful_per_mw,
        cdu_failover_applied=cdu_failover_applied,
        cdu_failover_note=cdu_failover_note,
        thermal_admitted=thermal_admitted,
        coherent_cluster_admitted=coherent_admitted,
        fabric_qualification_status=fabric_status,
        upstream_qualification_id=upstream_qual_id,
        requested_site_id=cluster.site_id,
        requested_workload_id=cluster.workload_id,
        requested_scale_up_domain_size=cluster.scale_up_domain_size,
        requested_min_scale_out_bw_gbps_per_accel=req_min_scale_out_bw,
        requested_min_storage_checkpoint_bw_gbps=req_min_storage_bw,
        qualified_site_id=qualified_site_id,
        qualified_fabric_id=qualified_fabric_id,
        qualified_workload_id=qualified_workload_id,
        qualified_scale_up_domain_size=qualified_scale_up_domain_size,
        qualified_scale_out_bw_gbps_per_accel=qualified_scale_out_bw,
        qualified_storage_checkpoint_bw_gbps=qualified_storage_bw,
        upstream_qualified_as_of=upstream_qualified_as_of,
        upstream_qualification_evidence_class=upstream_qual_evidence_class,
        refusal_reason=refusal,
        coherent_refusal_reason=coherent_refusal,
        tier_as_of=tier.as_of,
        cluster_as_of=cluster.provenance_as_of,
        reference_date=ref_date.isoformat(),
        tier_source=tier.source,
        tier_evidence_class=tier.evidence_class,
        retrospective_assumptions_used=retrospective_used,
    )

    # Enforce strict finite JSON serializability before returning any result.
    payload = result.to_dict()
    if payload["total_facility_mw"] <= 0.0:
        raise ValueError(
            f"Serialized total_facility_mw must be > 0, got {payload['total_facility_mw']!r}"
        )
    json.dumps(payload, allow_nan=False)
    return result


def rank_cooling_tiers(
    cluster: CoherentThermalCluster,
    ambient_excursion_c: float = 0.0,
    cdu_pump_failover: bool = False,
    reference_date: Optional[datetime.date] = None,
    *,
    min_goodput_floor: float = 0.65,
    allow_retrospective_assumptions: bool = False,
    hottest_rack_it_kw: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Rank admitted tiers by useful accelerators per facility MW, then append refusals.

    Select thermal_rank == 1 or coherent_rank == 1 for the corresponding winner.
    An empty eligible set gives only unranked rows.

    Inapplicable CDU failover faults are automatically skipped on tiers with `has_cdu_loop=False`
    (e.g., air cooling) and explicitly annotated in each ranked record.
    """
    _require_strict_bool("cdu_pump_failover", cdu_pump_failover)
    results = [
        evaluate_thermal_goodput(
            cluster,
            tid,
            ambient_excursion_c=ambient_excursion_c,
            cdu_pump_failover=cdu_pump_failover,
            min_goodput_floor=min_goodput_floor,
            reference_date=reference_date,
            allow_retrospective_assumptions=allow_retrospective_assumptions,
            hottest_rack_it_kw=hottest_rack_it_kw,
        )
        for tid in COOLING_TIERS
    ]
    results.sort(
        key=lambda r: (
            0 if r.coherent_cluster_admitted else 1,
            0 if r.thermal_admitted else 1,
            -r.useful_accelerators_per_facility_mw,
            r.tier_id,
        )
    )
    # Keep refusal diagnostics available even when no tier is eligible.
    return [
        dict(
            r.to_dict(),
            thermal_rank=i if r.thermal_admitted else None,
            coherent_rank=i if r.coherent_cluster_admitted else None,
        )
        for i, r in enumerate(results, start=1)
    ]
