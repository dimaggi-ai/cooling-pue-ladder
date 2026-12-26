"""Thermal-Throttling Collective Cascade & Tokens-per-Facility-MW Engine (cooling-pue-ladder).

Extends the cooling ladder from facility PUE alone to coherent-cluster useful capacity:
- Evaluates Air, Rear-Door Heat Exchanger (RDHx), Direct-to-Chip (DTC) Liquid, and Immersion
  across high-density AI racks (40 to 150+ kW/rack).
- Models auxiliary CDU pump & chiller loads alongside silicon junction-temperature throttling.
- Captures the synchronous collective cascade: a single thermally throttled rack inside a
  coherent NVLink/InfiniBand/ICI training domain slows the entire gang to the slowest rank.
- Computes useful accelerator-hours per total facility MW and refuses unqualified or
  multi-site fabrics fail-closed.

All outputs are labelled `SIMULATED`; cooling tier ceilings carry dated `ASSUMPTION` provenance.
"""

from __future__ import annotations

import datetime
import json
import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class CoolingTierSpec:
    tier_id: str
    max_rack_kw_unthrottled: float
    base_pue: float
    cdu_aux_fraction_of_it: float
    n_plus_1_cdu_supported: bool
    evidence_class: str = "ASSUMPTION"
    as_of: str = "2026-06-01"
    source: str = "Public high-density AI liquid-cooling thermal envelope assumptions."


COOLING_TIERS: Dict[str, CoolingTierSpec] = {
    "air": CoolingTierSpec("air", max_rack_kw_unthrottled=35.0, base_pue=1.45, cdu_aux_fraction_of_it=0.0, n_plus_1_cdu_supported=False),
    "rdhx": CoolingTierSpec("rdhx", max_rack_kw_unthrottled=65.0, base_pue=1.28, cdu_aux_fraction_of_it=0.02, n_plus_1_cdu_supported=True),
    "dtc_liquid": CoolingTierSpec("dtc_liquid", max_rack_kw_unthrottled=132.0, base_pue=1.18, cdu_aux_fraction_of_it=0.045, n_plus_1_cdu_supported=True),
    "immersion": CoolingTierSpec("immersion", max_rack_kw_unthrottled=180.0, base_pue=1.10, cdu_aux_fraction_of_it=0.035, n_plus_1_cdu_supported=True),
}


def _finite_pos(name: str, value: Any, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    else:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class CoherentThermalCluster:
    """Single-site coherent fabric paired with rack power density."""

    fabric_id: str
    single_coherent_site: bool
    accelerators: int
    max_accelerators_per_fabric: int
    accelerators_per_rack: int
    rack_it_kw: float
    scale_out_oversubscription: float
    provenance_as_of: str
    failure_domains: Tuple[str, ...]


@dataclass(frozen=True)
class ThermalGoodputResult:
    fabric_id: str
    tier_id: str
    accelerators: int
    rack_count: int
    rack_it_kw: float
    effective_pue: float
    total_facility_mw: float
    thermal_throttle_ratio: float  # 1.0 = unthrottled, <1.0 = clock-throttled
    collective_goodput_ratio: float
    useful_accelerators: float
    useful_accelerators_per_facility_mw: float
    admitted: bool
    refusal_reason: Optional[str]
    evidence_class: str = "SIMULATED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "thermal-goodput/v1",
            "evidence_class": self.evidence_class,
            "fabric_id": self.fabric_id,
            "tier_id": self.tier_id,
            "accelerators": self.accelerators,
            "rack_count": self.rack_count,
            "rack_it_kw": round(self.rack_it_kw, 2),
            "effective_pue": round(self.effective_pue, 4),
            "total_facility_mw": round(self.total_facility_mw, 3),
            "thermal_throttle_ratio": round(self.thermal_throttle_ratio, 4),
            "collective_goodput_ratio": round(self.collective_goodput_ratio, 4),
            "useful_accelerators": round(self.useful_accelerators, 2),
            "useful_accelerators_per_facility_mw": round(self.useful_accelerators_per_facility_mw, 2),
            "admitted": self.admitted,
            "refusal_reason": self.refusal_reason,
        }


def validate_thermal_cluster(
    cluster: CoherentThermalCluster,
    reference_date: Optional[datetime.date] = None,
) -> None:
    if not cluster.fabric_id or not cluster.fabric_id.strip():
        raise ValueError("fabric_id must be non-empty")
    if cluster.single_coherent_site is not True:
        raise ValueError("Refused: multi-site inventory cannot be qualified as one coherent fabric")
    if not cluster.failure_domains:
        raise ValueError("Refused: failure_domains must be non-empty")
    if not isinstance(cluster.provenance_as_of, str) or len(cluster.provenance_as_of) != 10:
        raise ValueError("provenance_as_of must be YYYY-MM-DD")
    parsed = datetime.date.fromisoformat(cluster.provenance_as_of)
    today = reference_date or datetime.date.today()
    if parsed > today:
        raise ValueError(f"provenance_as_of ({cluster.provenance_as_of}) cannot be dated in the future")

    for name, val in (
        ("accelerators", cluster.accelerators),
        ("max_accelerators_per_fabric", cluster.max_accelerators_per_fabric),
        ("accelerators_per_rack", cluster.accelerators_per_rack),
    ):
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError(f"{name} must be a positive integer, got {val!r}")
    if cluster.accelerators > cluster.max_accelerators_per_fabric:
        raise ValueError("Refused: accelerators exceed single-fabric max_accelerators_per_fabric")
    _finite_pos("rack_it_kw", cluster.rack_it_kw)
    oversub = _finite_pos("scale_out_oversubscription", cluster.scale_out_oversubscription)
    if oversub < 1.0:
        raise ValueError("scale_out_oversubscription must be >= 1.0")


def evaluate_thermal_goodput(
    cluster: CoherentThermalCluster,
    tier_id: str,
    ambient_excursion_c: float = 0.0,
    cdu_pump_failover: bool = False,
    min_goodput_floor: float = 0.65,
    reference_date: Optional[datetime.date] = None,
) -> ThermalGoodputResult:
    """Evaluate facility MW, thermal-throttling collective cascade, and useful accelerators/MW."""
    validate_thermal_cluster(cluster, reference_date=reference_date)
    if tier_id not in COOLING_TIERS:
        raise ValueError(f"Unknown cooling tier: {tier_id!r}")
    amb_exc = _finite_pos("ambient_excursion_c", ambient_excursion_c, allow_zero=True)
    floor = _finite_pos("min_goodput_floor", min_goodput_floor)

    tier = COOLING_TIERS[tier_id]
    racks = math.ceil(cluster.accelerators / cluster.accelerators_per_rack)
    total_it_mw = (racks * cluster.rack_it_kw) / 1000.0

    # Effective PUE includes base chiller/plant + CDU auxiliary pumping + ambient excursion tax
    cdu_penalty = 0.015 if (cdu_pump_failover and tier.n_plus_1_cdu_supported) else (0.08 if cdu_pump_failover else 0.0)
    eff_pue = tier.base_pue + tier.cdu_aux_fraction_of_it + 0.008 * amb_exc + cdu_penalty
    facility_mw = total_it_mw * eff_pue

    # Effective thermal ceiling drops under ambient excursion or non-redundant CDU failover
    thermal_derate = max(0.50, 1.0 - 0.012 * amb_exc - (0.18 if (cdu_pump_failover and not tier.n_plus_1_cdu_supported) else 0.03 if cdu_pump_failover else 0.0))
    eff_ceiling_kw = tier.max_rack_kw_unthrottled * thermal_derate

    # In a synchronous collective training job, thermal throttling on hot racks caps the entire gang
    if cluster.rack_it_kw <= eff_ceiling_kw:
        throttle_ratio = 1.0
    else:
        overload = (cluster.rack_it_kw - eff_ceiling_kw) / eff_ceiling_kw
        # Clock-frequency derating under power/thermal cap (non-linear above 1.3x overload)
        throttle_ratio = max(0.20, 1.0 / (1.0 + 1.15 * overload))

    fabric_eff = 0.90 / (1.0 + 0.12 * (cluster.scale_out_oversubscription - 1.0))
    collective_goodput = throttle_ratio * fabric_eff
    useful_acc = cluster.accelerators * collective_goodput
    useful_per_mw = useful_acc / facility_mw

    refusal: Optional[str] = None
    admitted = True
    if cluster.rack_it_kw > tier.max_rack_kw_unthrottled * 1.35:
        admitted = False
        refusal = f"thermal_envelope_exceeded:rack_kw={cluster.rack_it_kw}>1.35x_ceiling({tier.max_rack_kw_unthrottled})"
    elif collective_goodput < floor:
        admitted = False
        refusal = f"goodput_below_floor:{collective_goodput:.3f}<{floor:.3f}"

    return ThermalGoodputResult(
        fabric_id=cluster.fabric_id,
        tier_id=tier_id,
        accelerators=cluster.accelerators,
        rack_count=racks,
        rack_it_kw=cluster.rack_it_kw,
        effective_pue=eff_pue,
        total_facility_mw=facility_mw,
        thermal_throttle_ratio=throttle_ratio,
        collective_goodput_ratio=collective_goodput,
        useful_accelerators=useful_acc,
        useful_accelerators_per_facility_mw=useful_per_mw,
        admitted=admitted,
        refusal_reason=refusal,
    )


def rank_cooling_tiers(
    cluster: CoherentThermalCluster,
    ambient_excursion_c: float = 0.0,
    cdu_pump_failover: bool = False,
    reference_date: Optional[datetime.date] = None,
) -> List[Dict[str, Any]]:
    """Rank all cooling tiers by useful accelerators per total facility MW (admitted tiers first)."""
    results = [
        evaluate_thermal_goodput(
            cluster,
            tid,
            ambient_excursion_c=ambient_excursion_c,
            cdu_pump_failover=cdu_pump_failover,
            reference_date=reference_date,
        )
        for tid in COOLING_TIERS
    ]
    results.sort(key=lambda r: (0 if r.admitted else 1, -r.useful_accelerators_per_facility_mw))
    return [r.to_dict() for r in results]
