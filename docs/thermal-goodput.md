# Thermal fit and simulated useful capacity per facility MW

[The thermal model](../cooling/thermal_goodput.py) estimates how a hot rack
can slow a synchronous collective. A **ladder veto is final**. A throttled
estimate can still help explain a refusal, but it cannot qualify a rack
above the ladder limit. Only `coherent_cluster_admitted=True` yields
`capacity_basis="qualified_simulation"`. All other estimates are
`diagnostic_only`.

## Baseline

The model reads the density ceiling from [the ladder's RUNGS](../cooling/ladder.py)
and uses `ladder.pue(rung, "temperate", "evaporative")`. Normal auxiliary
power is included in this baseline. Adding a separate pump share would
double count it. These values reproduce that configuration, rounded for display.

| Tier | Ladder rung | Maximum kW per rack | Baseline PUE |
|---|---|---:|---:|
| `air` | `contained-air` | 20 | 1.0775 |
| `rdhx` | `rear-door-hx` | 50 | 1.1010 |
| `dtc_liquid` | `direct-to-chip` | 132 | 1.0375 |
| `immersion` | `immersion` | 200 | 1.0250 |

`legacy-air` is a separate ladder rung outside these four scenarios.
See [the ladder references](../REFERENCES.md) for baseline context.
Each tier carries the `ASSUMPTION` date 2026-06-01. All thermal results
are `SIMULATED`, even when an input qualification is labelled `MEASURED`.
The stress coefficients below are planning assumptions. The model has no
chip temperature sensor, token throughput measurement or site safety certification.

## Calculation and decision

Use the mean rack load for power. Use the largest of the mean, the cluster
hot rack and the scenario hot rack for throttling and both cutoffs. Either
hot-rack input can be omitted. A hot rack above total IT power is invalid.

Let `H` be the positive part of the ambient excursion in °C and `F` be 1
when a liquid tier experiences a simulated N+1 pump failover, otherwise 0.
All three liquid tiers assume N+1. Air has no coolant distribution unit
(CDU), so a requested pump fault on air has no effect and is flagged.
The separate nonredundant branch (+0.08 PUE, −0.18 capacity fraction) is
unused by these tiers.

```text
rack_count      = ceil(accelerators / accelerators_per_rack)
effective_pue   = baseline_pue + 0.008 × H + 0.015 × F
facility_MW     = rack_count × mean_rack_kW × effective_pue / 1000
soft_limit_kW   = ladder_max_kW × (1 − 0.012 × H − 0.03 × F)
hard_cutoff_kW  = min(ladder_max_kW, 1.35 × soft_limit_kW)
overload        = max(0, (hot_rack_kW − soft_limit_kW) / soft_limit_kW)
throttle        = max(0.20, 1 / (1 + 1.15 × overload))
fabric_factor   = 0.90 / (1 + 0.12 × (scale_out_oversubscription − 1))
goodput         = throttle × fabric_factor
useful_per_MW   = accelerators × goodput / facility_MW
```

The soft limit marks the onset of throttling. The 0.20 floor only bounds
the simulated throttle ratio. Derating continues through +60 °C, where
28% of the nominal ceiling remains, or 25% with pump failover. Negative
excursions give no extra capacity. The ladder ceiling always applies.

1. Refuse thermal fit if the hottest rack exceeds the hard cutoff.
   The reason identifies the binding limit, `ladder` or `derated`.
2. Otherwise refuse if goodput falls below `min_goodput_floor` (default
   0.65). Equality passes each check. At oversubscription 1 the default
   floor can bind before the 1.35 multiplier. A lower floor can leave
   the stress cutoff binding.
3. Coherent admission also requires a matching upstream qualification.
   Without one, a thermal fit alone remains diagnostic. Malformed or
   mismatched inputs raise `ValueError`.

For example, a direct-to-chip rack at 66 kW with +60 °C excursion and
healthy pumps exceeds the derated cutoff of 49.896 kW (36.96 × 1.35).
At +15 °C the same tier has a stress cutoff of 146.124 kW, but a single
140 kW rack is still refused by the 132 kW ladder limit.

## Inputs, provenance and replay

- Use one site, up to 100,000 racks, 0.1–10,000 kW per rack, an excursion
  from −40 to +60 °C, oversubscription from 1 to 1,000, and a positive
  goodput floor at most 1. Identifiers must be printable and nonblank.
- A proof must match the requested site, fabric, workload and explicit
  scale-up domain size. The cluster must have enough accelerators for at
  least one such domain. Qualified scale-out bandwidth per accelerator
  and storage checkpoint bandwidth must each meet the independently
  specified positive minimum in Gbps. The model checks these fields,
  without independently authenticating the upstream measurements.
- Use calendar dates in `YYYY-MM-DD`. A cluster snapshot cannot postdate
  the reference date. Newer tier assumptions need an explicit, recorded
  `allow_retrospective_assumptions=True`. Future proofs are always refused.
  `proof_age_days` measures age at the snapshot. Set the cluster's
  `max_proof_age_days` to enforce an inclusive limit (0 means same day).
  The default `None` imposes **no expiry**, so even a very old proof may
  qualify. Set a limit when freshness matters.
- Save the code revision and `result.to_dict()` as strict JSON. The report
  retains unrounded values and reasons, both optional hot-rack inputs,
  requested and qualified bounds, dates, flags and failure domains.
  [The replay test](../tests/test_thermal_goodput.py) rebuilds a decision
  from JSON. Use the recorded reference date when repeating it.
- `rank_cooling_tiers` retains refused rows for inspection. Select
  `thermal_rank == 1` for a thermal fit or `coherent_rank == 1` for a
  qualified simulation. When no tier qualifies, every corresponding
  rank is null and the first row is only a diagnostic.

## Reproduce a refusal

```python
from datetime import date
from cooling.thermal_goodput import CoherentThermalCluster, evaluate_thermal_goodput

cluster = CoherentThermalCluster(
    fabric_id="demo", single_coherent_site=True, accelerators=4608,
    max_accelerators_per_fabric=16384, accelerators_per_rack=72,
    rack_it_kw=66, scale_out_oversubscription=1,
    provenance_as_of="2026-06-01", failure_domains=("loop-a", "loop-b"),
)
result = evaluate_thermal_goodput(
    cluster, "dtc_liquid", ambient_excursion_c=60, reference_date=date(2026, 6, 1)
)
assert not result.thermal_admitted
assert "binding=derated" in result.refusal_reason
print(result.to_dict())
```

Run the focused tests with
`python3 -m unittest discover -s tests -p 'test_thermal_goodput.py' -v`.
