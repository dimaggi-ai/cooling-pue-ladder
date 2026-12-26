# Thermal-Throttling Collective Cascade & Useful Capacity per Facility MW

`cooling/thermal_goodput.py` extends `cooling-pue-ladder` from facility PUE alone to coherent-cluster thermal envelope evaluation and useful capacity per facility MW (`useful_accelerators_per_facility_mw`).

## Model Boundaries & Guarantees
- **Separate Thermal Fit vs Coherent-Cluster Admission:** `thermal_admitted` checks only the thermal envelope and collective goodput floor. Bare thermal-only callers without an upstream proof continue to work with `coherent_cluster_admitted = False` and `fabric_qualification_status = "thermal_envelope_only_requires_upstream_fabric_v1"`. Full `coherent_cluster_admitted` requires independent cluster-side expectations (`site_id`, `workload_id`, explicit `scale_up_domain_size`, positive `min_scale_out_bw_gbps_per_accel`, and positive `min_storage_checkpoint_bw_gbps`) paired with an `UpstreamFabricQualification` whose `site_id`, `fabric_id`, `workload_id`, and `scale_up_domain_size` match exactly and whose `scale_out_bw_gbps_per_accel` and `storage_checkpoint_bw_gbps` meet or exceed the cluster minimums; missing cluster requirements are never defaulted from the proof or `accelerators_per_rack`. Every result audits requested vs qualified IDs, bounds, `upstream_qualified_as_of`, and `upstream_qualification_evidence_class` in `to_dict()`.
- **Equipment-Aware CDU Failover:** Each cooling tier declares `has_cdu_loop: bool`. Air cooling (`has_cdu_loop=False`) incurs zero PUE or goodput penalty under `cdu_pump_failover=True` and reports `cdu_failover_applied=False`, `cdu_failover_note="not_applicable_no_cdu_loop"`.
- **Derated Thermal Safety Cutoff:** Both `nameplate_max_rack_kw` and `effective_derated_max_rack_kw` are reported alongside `hard_cutoff_rack_kw = 1.35 * effective_derated_max_rack_kw`. The hard thermal cutoff is enforced on the derated available cooling ceiling, never on an un-derated nameplate ceiling during heat excursions.
- **Homogeneous vs Hot-Rack Subset Load:** Total facility power scales with average cluster rack load (`rack_it_kw * rack_count`). Optional `hottest_rack_it_kw` (defaulting to `rack_it_kw` for homogeneous racks) drives worst-rank synchronous collective throttling and the hard thermal cutoff via `max(rack_it_kw, hottest_rack_it_kw)`, modelling a hot rack subset slowing the entire synchronous collective gang (`NVLink` / `InfiniBand` / `ICI`) without inflating cluster-wide power.
- **Strict Bounds, Finite JSON & Temporal Provenance:** All inputs are strictly typed and physically bounded (`0.1 <= rack_it_kw <= 10_000.0`, `-40.0 <= ambient_excursion_c <= 60.0`, `0.0 < min_goodput_floor <= 1.0`, `1 <= rack_count <= 100_000`), derived metrics are validated finite and strict-JSON serializable (`allow_nan=False`), dates must be canonical `YYYY-MM-DD`, cooling tier assumptions newer than `reference_date` or `cluster_as_of` are rejected unless `allow_retrospective_assumptions=True` is explicitly set (and recorded), and upstream fabric qualifications newer than `min(cluster_as_of, reference_date)` always fail closed even in retrospective mode.

## Run

```bash
python3 -m unittest discover -s tests -p 'test_thermal_goodput.py' -v
```

All outputs are synthetic and labelled `SIMULATED`; cooling ceilings are dated `ASSUMPTION` parameters bound with `tier_as_of`, `cluster_as_of`, `reference_date`, `tier_source`, and requested vs qualified upstream fabric provenance (`upstream_qualified_as_of`, `upstream_qualification_evidence_class`) in every result.
