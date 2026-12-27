"""Unit and boundary regression tests for cooling.thermal_goodput."""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import unittest

from cooling import ladder
from cooling.thermal_goodput import (
    COOLING_TIERS,
    FABRIC_STATUS_THERMAL_ONLY,
    FABRIC_STATUS_UPSTREAM_BOUND,
    CoherentThermalCluster,
    UpstreamFabricQualification,
    evaluate_thermal_goodput,
    rank_cooling_tiers,
    validate_thermal_cluster,
)

REF_DATE = datetime.date(2026, 12, 26)


def _sample_cluster(**overrides) -> CoherentThermalCluster:
    base = dict(
        fabric_id="site-a-nvl72-fabric-1",
        single_coherent_site=True,
        accelerators=4608,
        max_accelerators_per_fabric=16384,
        accelerators_per_rack=72,
        rack_it_kw=120.0,
        scale_out_oversubscription=1.0,
        provenance_as_of="2026-06-01",
        failure_domains=("cdu-loop-a", "cdu-loop-b"),
    )
    base.update(overrides)
    return CoherentThermalCluster(**base)


def _sample_upstream_qual(**overrides) -> UpstreamFabricQualification:
    base = dict(
        qualification_id="fab-qual-site-a-001",
        site_id="site-a",
        fabric_id="site-a-nvl72-fabric-1",
        workload_id="llm-pretrain-dense-70b",
        scale_up_domain_size=72,
        scale_out_bw_gbps_per_accel=400.0,
        storage_checkpoint_bw_gbps=12000.0,
        qualified_as_of="2026-06-01",
        evidence_class="SIMULATED",
    )
    base.update(overrides)
    return UpstreamFabricQualification(**base)


def _sample_bound_cluster(**overrides) -> CoherentThermalCluster:
    base = dict(
        site_id="site-a",
        workload_id="llm-pretrain-dense-70b",
        scale_up_domain_size=72,
        min_scale_out_bw_gbps_per_accel=350.0,
        min_storage_checkpoint_bw_gbps=10000.0,
        upstream_fabric_qualification=_sample_upstream_qual(),
    )
    base.update(overrides)
    return _sample_cluster(**base)


class TestThermalGoodput(unittest.TestCase):
    def test_ladder_ceiling_even_for_one_hot_rack_and_valid_proof(self) -> None:
        for tier, name, ceiling, baseline, rejected in (
            ("air", "contained-air", 20.0, 1.0775, 30.0),
            ("rdhx", "rear-door-hx", 50.0, 1.101, 60.0),
            ("dtc_liquid", "direct-to-chip", 132.0, 1.0375, 170.0),
            ("immersion", "immersion", 200.0, 1.025, 240.0),
        ):
            with self.subTest(tier=tier):
                c = _sample_bound_cluster(rack_it_kw=ceiling / 2)
                r = evaluate_thermal_goodput(c, tier, hottest_rack_it_kw=ceiling, reference_date=REF_DATE)
                self.assertEqual((r.rung_name, r.climate, r.water_mode), (name, "temperate", "evaporative"))
                self.assertEqual(r.nameplate_max_rack_kw, ceiling)
                self.assertEqual(r.hard_cutoff_rack_kw, ceiling)
                self.assertEqual(r.base_pue, ladder.pue(ladder.rung(name), "temperate", "evaporative"))
                self.assertAlmostEqual(r.effective_pue, baseline)
                self.assertAlmostEqual(r.total_facility_mw, 64 * (ceiling / 2) * baseline / 1000)
                self.assertTrue(r.thermal_admitted)
                self.assertTrue(r.coherent_cluster_admitted)
                self.assertEqual(r.to_dict()["capacity_basis"], "qualified_simulation")
                for overload in (
                    dataclasses.replace(c, hottest_rack_it_kw=math.nextafter(ceiling, math.inf)),
                    dataclasses.replace(c, rack_it_kw=rejected),
                ):
                    refused = evaluate_thermal_goodput(overload, tier, reference_date=REF_DATE)
                    self.assertNotIn(ladder.rung(name), ladder.feasible_rungs(refused.hottest_rack_it_kw))
                    self.assertFalse(refused.thermal_admitted)
                    self.assertFalse(refused.coherent_cluster_admitted)
                    self.assertIn("binding=ladder", refused.refusal_reason)
                    self.assertEqual(refused.coherent_refusal_reason, refused.refusal_reason)
                    self.assertEqual(refused.to_dict()["capacity_basis"], "diagnostic_only")

    def test_heat_and_pump_derate_through_60c_and_enforce_lower_cutoff(self) -> None:
        for tier, ceiling in (("air", 20), ("rdhx", 50), ("dtc_liquid", 132), ("immersion", 200)):
            for pump in (False, True):
                with self.subTest(tier=tier, pump=pump):
                    applied = pump and tier != "air"
                    options = dict(ambient_excursion_c=60.0, cdu_pump_failover=pump,
                                   min_goodput_floor=0.5, reference_date=REF_DATE)
                    r = evaluate_thermal_goodput(_sample_bound_cluster(rack_it_kw=ceiling / 2), tier, **options)
                    derated = ceiling * (0.25 if applied else 0.28)
                    self.assertEqual(r.cdu_failover_applied, applied)
                    self.assertAlmostEqual(r.effective_pue, r.base_pue + 0.48 + (0.015 if applied else 0.0))
                    self.assertAlmostEqual(r.effective_derated_max_rack_kw, derated)
                    self.assertAlmostEqual(r.hard_cutoff_rack_kw, derated * 1.35)
                    self.assertFalse(r.thermal_admitted)
                    self.assertFalse(r.coherent_cluster_admitted)
                    self.assertIn("binding=derated", r.refusal_reason)

                    c = _sample_bound_cluster(rack_it_kw=ceiling / 4)
                    cutoff = r.hard_cutoff_rack_kw
                    at = evaluate_thermal_goodput(c, tier, hottest_rack_it_kw=cutoff, **options)
                    above = evaluate_thermal_goodput(
                        c, tier, hottest_rack_it_kw=math.nextafter(cutoff, math.inf), **options
                    )
                    self.assertTrue(at.coherent_cluster_admitted)
                    self.assertLess(at.thermal_throttle_ratio, 1.0)
                    self.assertGreater(above.collective_goodput_ratio, 0.5)
                    self.assertFalse(above.coherent_cluster_admitted)
                    self.assertIn("binding=derated", above.refusal_reason)

    def test_goodput_slope_saturation_oversubscription_and_exact_floor(self) -> None:
        c = _sample_bound_cluster(rack_it_kw=100, scale_out_oversubscription=2)
        options = dict(ambient_excursion_c=15.0, hottest_rack_it_kw=120.0, reference_date=REF_DATE)
        r = evaluate_thermal_goodput(c, "dtc_liquid", **options)
        throttle = 1 / (1 + 1.15 * (120 - 108.24) / 108.24)
        self.assertAlmostEqual(r.thermal_throttle_ratio, throttle)
        self.assertAlmostEqual(r.collective_goodput_ratio, throttle * 0.90 / 1.12)
        self.assertAlmostEqual(r.useful_accelerators, 4608 * throttle * 0.90 / 1.12)
        self.assertAlmostEqual(r.useful_accelerators_per_facility_mw, r.useful_accelerators / (6.4 * 1.1575))
        floor = r.collective_goodput_ratio
        equal = evaluate_thermal_goodput(c, "dtc_liquid", min_goodput_floor=floor, **options)
        self.assertTrue(equal.coherent_cluster_admitted)
        raised = math.nextafter(floor, math.inf)
        refused = evaluate_thermal_goodput(c, "dtc_liquid", min_goodput_floor=raised, **options)
        self.assertFalse(refused.thermal_admitted)
        self.assertFalse(refused.coherent_cluster_admitted)
        self.assertEqual(refused.refusal_reason, f"goodput_below_floor:{floor}<{raised}")
        extreme = evaluate_thermal_goodput(c, "dtc_liquid", hottest_rack_it_kw=1000, reference_date=REF_DATE)
        self.assertEqual(extreme.thermal_throttle_ratio, 0.20)
        self.assertFalse(extreme.thermal_admitted)

    def test_replay_decision_from_json_alone_without_rounding(self) -> None:
        for density in (176.147156, 176.147158):
            c = _sample_bound_cluster(rack_it_kw=density, scale_out_oversubscription=1.23456789,
                                      hottest_rack_it_kw=density + 1, max_proof_age_days=0)
            result = evaluate_thermal_goodput(
                c, "dtc_liquid", ambient_excursion_c=0.012345, cdu_pump_failover=True,
                min_goodput_floor=0.65000001, reference_date=REF_DATE,
                hottest_rack_it_kw=density + 0.5, allow_retrospective_assumptions=True,
            )
            d = json.loads(json.dumps(result.to_dict(), allow_nan=False))
            self.assertEqual(d["rack_it_kw"], density)
            self.assertEqual(d["hottest_rack_it_kw"], density + 1)
            self.assertFalse(d["thermal_admitted"])
            self.assertIn(f"hot_rack_kw={density + 1}>", d["refusal_reason"])
            proof = UpstreamFabricQualification(
                d["upstream_qualification_id"], d["qualified_site_id"], d["qualified_fabric_id"],
                d["qualified_workload_id"], d["qualified_scale_up_domain_size"],
                d["qualified_scale_out_bw_gbps_per_accel"], d["qualified_storage_checkpoint_bw_gbps"],
                d["upstream_qualified_as_of"], d["upstream_qualification_evidence_class"],
            )
            restored = CoherentThermalCluster(
                d["fabric_id"], d["single_coherent_site"], d["accelerators"], d["max_accelerators_per_fabric"],
                d["accelerators_per_rack"], d["rack_it_kw"], d["scale_out_oversubscription"],
                d["cluster_as_of"], tuple(d["failure_domains"]), d["requested_scale_up_domain_size"],
                d["cluster_hottest_rack_it_kw"], proof, d["requested_site_id"], d["requested_workload_id"],
                d["requested_min_scale_out_bw_gbps_per_accel"], d["requested_min_storage_checkpoint_bw_gbps"],
                d["max_proof_age_days"],
            )
            self.assertEqual(restored, c)
            rerun = evaluate_thermal_goodput(
                restored, d["tier_id"], d["ambient_excursion_c"], d["cdu_pump_failover"],
                d["min_goodput_floor"], datetime.date.fromisoformat(d["reference_date"]),
                hottest_rack_it_kw=d["scenario_hottest_rack_it_kw"],
                allow_retrospective_assumptions=d["allow_retrospective_assumptions"],
            )
            self.assertEqual(rerun.to_dict(), d)

    def test_bad_proof_labels_invisible_names_and_impossible_domain(self) -> None:
        for invalid in (
            _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(evidence_class=[])),
            _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(evidence_class={})),
            _sample_bound_cluster(failure_domains=("\u200b",)),
            _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(qualification_id="\u200b")),
            _sample_bound_cluster(accelerators=1, scale_up_domain_size=16384,
                                  upstream_fabric_qualification=_sample_upstream_qual(scale_up_domain_size=16384)),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(invalid, "dtc_liquid", reference_date=REF_DATE)
        one_domain = evaluate_thermal_goodput(_sample_bound_cluster(accelerators=72), "dtc_liquid",
                                              reference_date=REF_DATE)
        self.assertTrue(one_domain.coherent_cluster_admitted)

    def test_proof_age_at_snapshot_and_inclusive_caller_limit(self) -> None:
        c = _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of="2026-05-31"))
        for limit in (None, 1):
            r = evaluate_thermal_goodput(dataclasses.replace(c, max_proof_age_days=limit), "dtc_liquid",
                                          reference_date=REF_DATE)
            self.assertTrue(r.coherent_cluster_admitted)
            self.assertEqual(r.to_dict()["proof_age_days"], 1)
            self.assertEqual(r.to_dict()["max_proof_age_days"], limit)
        for limit in (0, -1, False, 1.0):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "max_proof_age_days"):
                validate_thermal_cluster(dataclasses.replace(c, max_proof_age_days=limit), REF_DATE)
        ancient = _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of="0001-01-01"))
        self.assertGreater(evaluate_thermal_goodput(ancient, "dtc_liquid", reference_date=REF_DATE).proof_age_days, 365)
        with self.assertRaisesRegex(ValueError, "max_proof_age_days"):
            validate_thermal_cluster(dataclasses.replace(ancient, max_proof_age_days=365), REF_DATE)

    def test_refusals_are_unranked_even_when_all_tiers_fail(self) -> None:
        rows = rank_cooling_tiers(_sample_bound_cluster(rack_it_kw=201), reference_date=REF_DATE)
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertIsNone(row["thermal_rank"])
            self.assertIsNone(row["coherent_rank"])
            self.assertEqual(row["capacity_basis"], "diagnostic_only")
        thermal = rank_cooling_tiers(_sample_cluster(), reference_date=REF_DATE)
        self.assertEqual([r["thermal_rank"] for r in thermal], [1, 2, None, None])
        self.assertTrue(all(r["coherent_rank"] is None for r in thermal))
        bound = rank_cooling_tiers(_sample_bound_cluster(), reference_date=REF_DATE)
        self.assertEqual([r["coherent_rank"] for r in bound], [1, 2, None, None])

    def test_one_hot_rack_refusal_recovers_only_when_both_scenarios_clear(self) -> None:
        c = _sample_bound_cluster(rack_it_kw=110.0, hottest_rack_it_kw=133.0)
        corrected = dataclasses.replace(c, hottest_rack_it_kw=132.0)
        for cluster, scenario, admitted in ((c, 130, False), (corrected, 133, False), (corrected, 132, True)):
            with self.subTest(cluster_hot=cluster.hottest_rack_it_kw, scenario_hot=scenario):
                r = evaluate_thermal_goodput(
                    cluster, "dtc_liquid", hottest_rack_it_kw=scenario, reference_date=REF_DATE
                )
                self.assertEqual(r.coherent_cluster_admitted, admitted)
                self.assertEqual(r.capacity_basis, "qualified_simulation" if admitted else "diagnostic_only")
                self.assertEqual(r.hottest_rack_it_kw, max(scenario, cluster.hottest_rack_it_kw))

    def test_refuses_multi_site_over_ceiling_future_date_and_nan(self) -> None:
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(single_coherent_site=False), REF_DATE)
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(accelerators=50_000), REF_DATE)
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(provenance_as_of="2027-02-01"), REF_DATE)
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(
                _sample_cluster(), "dtc_liquid", ambient_excursion_c=math.nan, reference_date=REF_DATE
            )

    def test_high_density_120kw_rack_refuses_air_and_rdhx_admits_dtc_and_immersion(self) -> None:
        c = _sample_cluster(rack_it_kw=120.0)
        r_air = evaluate_thermal_goodput(c, "air", reference_date=REF_DATE)
        r_rdhx = evaluate_thermal_goodput(c, "rdhx", reference_date=REF_DATE)
        r_dtc = evaluate_thermal_goodput(c, "dtc_liquid", reference_date=REF_DATE)
        r_imm = evaluate_thermal_goodput(c, "immersion", reference_date=REF_DATE)

        self.assertFalse(r_air.thermal_admitted)
        self.assertFalse(r_rdhx.thermal_admitted)
        self.assertTrue(r_dtc.thermal_admitted)
        self.assertTrue(r_imm.thermal_admitted)
        self.assertEqual(r_dtc.thermal_throttle_ratio, 1.0)
        self.assertGreater(
            r_imm.useful_accelerators_per_facility_mw, r_dtc.useful_accelerators_per_facility_mw
        )

    def test_ambient_excursion_and_cdu_failover_trigger_throttling_and_lower_goodput(self) -> None:
        c = _sample_cluster(rack_it_kw=130.0)
        normal = evaluate_thermal_goodput(
            c, "dtc_liquid", ambient_excursion_c=0.0, cdu_pump_failover=False, reference_date=REF_DATE
        )
        stressed = evaluate_thermal_goodput(
            c, "dtc_liquid", ambient_excursion_c=6.0, cdu_pump_failover=True, reference_date=REF_DATE
        )

        self.assertEqual(normal.thermal_throttle_ratio, 1.0)
        self.assertLess(stressed.thermal_throttle_ratio, 1.0)
        self.assertLess(
            stressed.useful_accelerators_per_facility_mw, normal.useful_accelerators_per_facility_mw
        )
        self.assertTrue(stressed.cdu_failover_applied)

    def test_rank_cooling_tiers_puts_admitted_highest_useful_per_mw_first(self) -> None:
        ranked = rank_cooling_tiers(_sample_cluster(rack_it_kw=120.0), reference_date=REF_DATE)
        self.assertEqual(len(ranked), 4)
        self.assertTrue(ranked[0]["thermal_admitted"])
        self.assertEqual(ranked[0]["tier_id"], "immersion")
        self.assertEqual(ranked[1]["tier_id"], "dtc_liquid")
        self.assertFalse(ranked[-1]["thermal_admitted"])

    # --- AS-TH-1 regressions: strict fabric gate & separated thermal vs coherent admission ---

    def test_as_th_1_rejects_invalid_labels_bools_and_integer_counts(self) -> None:
        for bad_domains in ((" ",), (None,), ("",), ("cdu-a", "   "), (), "cdu-a", ["cdu-a"]):
            with self.subTest(failure_domains=bad_domains):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        _sample_cluster(failure_domains=bad_domains), "dtc_liquid", reference_date=REF_DATE
                    )
        for bad_id in ("", "   ", None, 123):
            with self.subTest(fabric_id=bad_id):
                with self.assertRaises(ValueError):
                    validate_thermal_cluster(_sample_cluster(fabric_id=bad_id), REF_DATE)
        for bad_site in (1, "true", None):
            with self.subTest(single_coherent_site=bad_site):
                with self.assertRaises(ValueError):
                    validate_thermal_cluster(_sample_cluster(single_coherent_site=bad_site), REF_DATE)
        for bad_counts in (
            {"accelerators": True},
            {"accelerators": 4608.0},
            {"accelerators": 0},
            {"max_accelerators_per_fabric": False},
            {"max_accelerators_per_fabric": 16384.0},
            {"accelerators_per_rack": 72.0},
            {"scale_up_domain_size": 0},
            {"scale_up_domain_size": True},
            {"scale_up_domain_size": 72.5},
            {"scale_up_domain_size": 16385},  # > max_accelerators_per_fabric
        ):
            with self.subTest(bad_counts=bad_counts):
                with self.assertRaises(ValueError):
                    validate_thermal_cluster(_sample_cluster(**bad_counts), REF_DATE)

    def test_as_th_1_separates_thermal_fit_from_coherent_fabric_admission(self) -> None:
        # Without upstream fabric qualification, thermal_admitted can be True,
        # but coherent_cluster_admitted MUST stay False (bare thermal-only caller).
        r_thermal_only = evaluate_thermal_goodput(_sample_cluster(), "dtc_liquid", reference_date=REF_DATE)
        d_only = r_thermal_only.to_dict()
        self.assertTrue(r_thermal_only.thermal_admitted)
        self.assertFalse(r_thermal_only.coherent_cluster_admitted)
        self.assertEqual(r_thermal_only.fabric_qualification_status, FABRIC_STATUS_THERMAL_ONLY)
        self.assertIsNone(r_thermal_only.upstream_qualification_id)
        self.assertNotIn("admitted", d_only)
        self.assertIn("upstream_fabric_qualification_required", r_thermal_only.coherent_refusal_reason or "")
        for field_name in (
            "requested_site_id",
            "requested_workload_id",
            "requested_scale_up_domain_size",
            "requested_min_scale_out_bw_gbps_per_accel",
            "requested_min_storage_checkpoint_bw_gbps",
            "qualified_site_id",
            "qualified_fabric_id",
            "qualified_workload_id",
            "qualified_scale_up_domain_size",
            "qualified_scale_out_bw_gbps_per_accel",
            "qualified_storage_checkpoint_bw_gbps",
            "upstream_qualified_as_of",
            "upstream_qualification_evidence_class",
        ):
            self.assertIsNone(d_only[field_name])
        json.dumps(d_only, allow_nan=False)

        # Thermal-only caller with explicit cluster expectations but missing proof stays refused
        # for coherent admission while recording requested expectations and None qualified bounds.
        c_req_no_proof = _sample_bound_cluster(upstream_fabric_qualification=None)
        r_req_no_proof = evaluate_thermal_goodput(c_req_no_proof, "dtc_liquid", reference_date=REF_DATE)
        d_req_no_proof = r_req_no_proof.to_dict()
        self.assertTrue(r_req_no_proof.thermal_admitted)
        self.assertFalse(r_req_no_proof.coherent_cluster_admitted)
        self.assertEqual(r_req_no_proof.fabric_qualification_status, FABRIC_STATUS_THERMAL_ONLY)
        self.assertEqual(d_req_no_proof["requested_site_id"], "site-a")
        self.assertEqual(d_req_no_proof["requested_workload_id"], "llm-pretrain-dense-70b")
        self.assertEqual(d_req_no_proof["requested_scale_up_domain_size"], 72)
        self.assertEqual(d_req_no_proof["requested_min_scale_out_bw_gbps_per_accel"], 350.0)
        self.assertEqual(d_req_no_proof["requested_min_storage_checkpoint_bw_gbps"], 10000.0)
        self.assertIsNone(d_req_no_proof["qualified_site_id"])
        self.assertIsNone(d_req_no_proof["upstream_qualified_as_of"])
        self.assertIsNone(d_req_no_proof["upstream_qualification_evidence_class"])
        json.dumps(d_req_no_proof, allow_nan=False)

        # With independent cluster expectations and matching upstream proof, coherent_cluster_admitted is True
        # and requested vs qualified audit fields are serialized in strict JSON.
        c_bound = _sample_bound_cluster()
        r_bound = evaluate_thermal_goodput(c_bound, "dtc_liquid", reference_date=REF_DATE)
        d_bound = r_bound.to_dict()
        self.assertTrue(r_bound.thermal_admitted)
        self.assertTrue(r_bound.coherent_cluster_admitted)
        self.assertEqual(r_bound.fabric_qualification_status, FABRIC_STATUS_UPSTREAM_BOUND)
        self.assertEqual(r_bound.upstream_qualification_id, "fab-qual-site-a-001")
        self.assertIsNone(r_bound.coherent_refusal_reason)
        self.assertEqual(d_bound["requested_site_id"], "site-a")
        self.assertEqual(d_bound["qualified_site_id"], "site-a")
        self.assertEqual(d_bound["fabric_id"], "site-a-nvl72-fabric-1")
        self.assertEqual(d_bound["qualified_fabric_id"], "site-a-nvl72-fabric-1")
        self.assertEqual(d_bound["requested_workload_id"], "llm-pretrain-dense-70b")
        self.assertEqual(d_bound["qualified_workload_id"], "llm-pretrain-dense-70b")
        self.assertEqual(d_bound["requested_scale_up_domain_size"], 72)
        self.assertEqual(d_bound["qualified_scale_up_domain_size"], 72)
        self.assertEqual(d_bound["requested_min_scale_out_bw_gbps_per_accel"], 350.0)
        self.assertEqual(d_bound["qualified_scale_out_bw_gbps_per_accel"], 400.0)
        self.assertEqual(d_bound["requested_min_storage_checkpoint_bw_gbps"], 10000.0)
        self.assertEqual(d_bound["qualified_storage_checkpoint_bw_gbps"], 12000.0)
        self.assertEqual(d_bound["upstream_qualified_as_of"], "2026-06-01")
        self.assertEqual(d_bound["upstream_qualification_evidence_class"], "SIMULATED")
        self.assertEqual(d_bound["evidence_class"], "SIMULATED")
        json.dumps(d_bound, allow_nan=False)

        # Mismatched fabric_id or scale_up_domain_size fails closed.
        with self.assertRaisesRegex(ValueError, "fabric_id"):
            validate_thermal_cluster(
                _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(fabric_id="other-fabric")),
                REF_DATE,
            )
        with self.assertRaisesRegex(ValueError, "scale_up_domain_size"):
            validate_thermal_cluster(
                _sample_bound_cluster(upstream_fabric_qualification=_sample_upstream_qual(scale_up_domain_size=144)),
                REF_DATE,
            )

    def test_as_th_1_requires_independent_cluster_expectations_and_rejects_mismatches_and_undersized_proof(
        self,
    ) -> None:
        # Bare cluster cannot default missing expectations from the upstream proof or accelerators_per_rack.
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(
                _sample_cluster(upstream_fabric_qualification=_sample_upstream_qual()),
                "dtc_liquid",
                reference_date=REF_DATE,
            )

        for missing_field in (
            "site_id",
            "workload_id",
            "scale_up_domain_size",
            "min_scale_out_bw_gbps_per_accel",
            "min_storage_checkpoint_bw_gbps",
        ):
            with self.subTest(missing_cluster_field=missing_field):
                with self.assertRaisesRegex(ValueError, missing_field):
                    validate_thermal_cluster(
                        _sample_bound_cluster(**{missing_field: None}),
                        REF_DATE,
                    )

        # Invalid optional cluster requirements fail closed even without an upstream proof.
        for bad_req in (
            {"site_id": ""},
            {"site_id": "   "},
            {"workload_id": ""},
            {"min_scale_out_bw_gbps_per_accel": 0.0},
            {"min_scale_out_bw_gbps_per_accel": -1.0},
            {"min_scale_out_bw_gbps_per_accel": True},
            {"min_scale_out_bw_gbps_per_accel": math.nan},
            {"min_storage_checkpoint_bw_gbps": 0.0},
            {"min_storage_checkpoint_bw_gbps": math.inf},
        ):
            with self.subTest(bad_cluster_req=bad_req):
                with self.assertRaises(ValueError):
                    validate_thermal_cluster(_sample_cluster(**bad_req), REF_DATE)

        # Targeted mismatches and undersized proofs fail closed.
        for field_pattern, qual_override in (
            ("site_id", {"site_id": "site-b"}),
            ("fabric_id", {"fabric_id": "other-fabric"}),
            ("workload_id", {"workload_id": "other-workload"}),
            ("scale_up_domain_size", {"scale_up_domain_size": 36}),
            ("scale_up_domain_size", {"scale_up_domain_size": 144}),
            ("scale_out_bw_gbps_per_accel", {"scale_out_bw_gbps_per_accel": 1e-9}),
            ("scale_out_bw_gbps_per_accel", {"scale_out_bw_gbps_per_accel": 349.999}),
            ("storage_checkpoint_bw_gbps", {"storage_checkpoint_bw_gbps": 1e-9}),
            ("storage_checkpoint_bw_gbps", {"storage_checkpoint_bw_gbps": 9999.999}),
        ):
            with self.subTest(qual_override=qual_override):
                with self.assertRaisesRegex(ValueError, field_pattern):
                    evaluate_thermal_goodput(
                        _sample_bound_cluster(
                            upstream_fabric_qualification=_sample_upstream_qual(**qual_override)
                        ),
                        "dtc_liquid",
                        reference_date=REF_DATE,
                    )

        # Combined gap reproducer: wrong site/workload, 1e-9 bandwidths, and post-cluster proof date.
        bogus_qual = _sample_upstream_qual(
            site_id="wrong-site",
            workload_id="wrong-workload",
            scale_out_bw_gbps_per_accel=1e-9,
            storage_checkpoint_bw_gbps=1e-9,
            qualified_as_of="2026-12-25",
        )
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(
                _sample_cluster(upstream_fabric_qualification=bogus_qual),
                "dtc_liquid",
                reference_date=REF_DATE,
            )
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(
                _sample_bound_cluster(upstream_fabric_qualification=bogus_qual),
                "dtc_liquid",
                reference_date=REF_DATE,
            )

        # Exact equality on bandwidth floors, scale-up domain, and cutoff date is admitted.
        exact_qual = _sample_upstream_qual(
            scale_up_domain_size=72,
            scale_out_bw_gbps_per_accel=350.0,
            storage_checkpoint_bw_gbps=10000.0,
            qualified_as_of="2026-06-01",
        )
        r_exact = evaluate_thermal_goodput(
            _sample_bound_cluster(upstream_fabric_qualification=exact_qual),
            "dtc_liquid",
            reference_date=REF_DATE,
        )
        d_exact = r_exact.to_dict()
        self.assertTrue(r_exact.thermal_admitted)
        self.assertTrue(r_exact.coherent_cluster_admitted)
        self.assertEqual(d_exact["requested_min_scale_out_bw_gbps_per_accel"], 350.0)
        self.assertEqual(d_exact["qualified_scale_out_bw_gbps_per_accel"], 350.0)
        self.assertEqual(d_exact["requested_min_storage_checkpoint_bw_gbps"], 10000.0)
        self.assertEqual(d_exact["qualified_storage_checkpoint_bw_gbps"], 10000.0)
        self.assertEqual(d_exact["upstream_qualified_as_of"], "2026-06-01")
        json.dumps(d_exact, allow_nan=False)

    # --- AS-TH-2 regressions: CDU failover inapplicable on air & strict bool check ---

    def test_as_th_2_air_ignores_inapplicable_cdu_failover_and_rejects_non_bool(self) -> None:
        self.assertFalse(COOLING_TIERS["air"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["rdhx"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["dtc_liquid"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["immersion"].has_cdu_loop)

        c_air = CoherentThermalCluster("x", True, 4608, 16384, 72, 20.0, 1.0, "2026-06-01", ("loop",))
        r_no_fault = evaluate_thermal_goodput(
            c_air, "air", cdu_pump_failover=False, min_goodput_floor=0.89, reference_date=REF_DATE
        )
        r_cdu_fault = evaluate_thermal_goodput(
            c_air, "air", cdu_pump_failover=True, min_goodput_floor=0.89, reference_date=REF_DATE
        )

        self.assertAlmostEqual(r_cdu_fault.effective_pue, 1.0775, places=6)
        self.assertAlmostEqual(r_cdu_fault.collective_goodput_ratio, 0.900, places=6)
        self.assertEqual(r_cdu_fault.effective_pue, r_no_fault.effective_pue)
        self.assertEqual(r_cdu_fault.collective_goodput_ratio, r_no_fault.collective_goodput_ratio)
        self.assertTrue(r_cdu_fault.thermal_admitted)
        self.assertFalse(r_cdu_fault.cdu_failover_applied)
        self.assertEqual(r_cdu_fault.cdu_failover_note, "not_applicable_no_cdu_loop")

        # Ranking skips inapplicable CDU fault for air while applying it to liquid tiers.
        ranked = rank_cooling_tiers(
            c_air, cdu_pump_failover=True, min_goodput_floor=0.89, reference_date=REF_DATE
        )
        by_tier = {row["tier_id"]: row for row in ranked}
        self.assertFalse(by_tier["air"]["cdu_failover_applied"])
        self.assertEqual(by_tier["air"]["cdu_failover_note"], "not_applicable_no_cdu_loop")
        self.assertAlmostEqual(by_tier["air"]["effective_pue"], 1.0775, places=4)
        self.assertTrue(by_tier["air"]["thermal_admitted"])
        self.assertTrue(by_tier["dtc_liquid"]["cdu_failover_applied"])

        # Non-bool cdu_pump_failover values MUST raise ValueError.
        for bad_flag in ("false", "true", 1, 0, None):
            with self.subTest(cdu_pump_failover=bad_flag):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        c_air, "air", cdu_pump_failover=bad_flag, min_goodput_floor=0.89, reference_date=REF_DATE
                    )
                with self.assertRaises(ValueError):
                    rank_cooling_tiers(c_air, cdu_pump_failover=bad_flag, reference_date=REF_DATE)

    # --- AS-TH-3 regressions: hard cutoff enforced on derated ceiling ---

    def test_as_th_3_derated_thermal_hard_cutoff_boundaries_under_heat(self) -> None:
        base = CoherentThermalCluster("x", True, 4608, 16384, 72, 120.0, 1.0, "2026-06-01", ("loop",))

        # DTC +15C: the ladder's 132 kW ceiling binds before 1.35 * 108.24 = 146.124.
        r_140 = evaluate_thermal_goodput(
            dataclasses.replace(base, rack_it_kw=140.0),
            "dtc_liquid",
            ambient_excursion_c=15.0,
            min_goodput_floor=0.5,
            reference_date=REF_DATE,
        )
        self.assertAlmostEqual(r_140.nameplate_max_rack_kw, 132.0, places=3)
        self.assertAlmostEqual(r_140.effective_derated_max_rack_kw, 108.24, places=3)
        self.assertAlmostEqual(r_140.derated_cutoff_rack_kw, 146.124, places=3)
        self.assertEqual(r_140.hard_cutoff_rack_kw, 132.0)
        self.assertFalse(r_140.thermal_admitted)
        self.assertIn("binding=ladder", r_140.refusal_reason)
        self.assertLess(r_140.thermal_throttle_ratio, 1.0)

        for over_kw in (150.0, 178.2):
            with self.subTest(rack_it_kw=over_kw):
                r_over = evaluate_thermal_goodput(
                    dataclasses.replace(base, rack_it_kw=over_kw),
                    "dtc_liquid",
                    ambient_excursion_c=15.0,
                    min_goodput_floor=0.5,
                    reference_date=REF_DATE,
                )
                self.assertFalse(r_over.thermal_admitted)
                self.assertIn("thermal_envelope_exceeded", r_over.refusal_reason or "")
                d = r_over.to_dict()
                self.assertAlmostEqual(d["nameplate_max_rack_kw"], 132.0, places=3)
                self.assertAlmostEqual(d["effective_derated_max_rack_kw"], 108.24, places=3)
                self.assertAlmostEqual(d["derated_cutoff_rack_kw"], 146.124, places=3)
                self.assertEqual(d["hard_cutoff_rack_kw"], 132.0)

    # --- AS-TH-4 regressions: physical bounds, finite metrics, strict JSON ---

    def test_as_th_4_extreme_rack_kw_and_out_of_bounds_inputs_raise_value_error(self) -> None:
        base = _sample_cluster()
        for bad_kw in (1e-309, 5e-324, 1e308, 0.0, 0.05, 10_000.1, -10.0, math.nan, math.inf, -math.inf):
            with self.subTest(rack_it_kw=bad_kw):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        dataclasses.replace(base, rack_it_kw=bad_kw), "dtc_liquid", reference_date=REF_DATE
                    )

        for bad_exc in (-40.1, 60.1, math.nan, math.inf, -math.inf, True):
            with self.subTest(ambient_excursion_c=bad_exc):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        base, "dtc_liquid", ambient_excursion_c=bad_exc, reference_date=REF_DATE
                    )

        for bad_floor in (0.0, -0.1, 1.01, math.nan, math.inf, False):
            with self.subTest(min_goodput_floor=bad_floor):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        base, "dtc_liquid", min_goodput_floor=bad_floor, reference_date=REF_DATE
                    )

        # Exceeding rack count upper bound (100_000) raises ValueError.
        with self.assertRaises(ValueError):
            validate_thermal_cluster(
                _sample_cluster(accelerators=100_001, max_accelerators_per_fabric=200_000, accelerators_per_rack=1),
                REF_DATE,
            )

        # Minimum valid physical boundary (1 rack, 0.1 kW, cold ambient -40C) produces strict finite JSON
        # and positive facility MW.
        r_min = evaluate_thermal_goodput(
            _sample_cluster(accelerators=1, accelerators_per_rack=1, rack_it_kw=0.1),
            "immersion",
            ambient_excursion_c=-40.0,
            reference_date=REF_DATE,
        )
        d_min = r_min.to_dict()
        self.assertGreater(d_min["total_facility_mw"], 0.0)
        self.assertGreaterEqual(d_min["effective_pue"], 1.0)
        json.dumps(d_min, allow_nan=False)

    # --- AS-TH-5 regressions: canonical dates, temporal cutoff, bound provenance ---

    def test_as_th_5_canonical_dates_and_historical_leak_prevention(self) -> None:
        base = _sample_cluster()

        # ISO week date and non-canonical formats MUST be rejected.
        for bad_date in ("2026-W23-1", "2026-6-1", "2026-02-30", "2026-06-01\n", "not-a-date", 20260601):
            with self.subTest(provenance_as_of=bad_date):
                with self.assertRaises(ValueError):
                    evaluate_thermal_goodput(
                        dataclasses.replace(base, provenance_as_of=bad_date),
                        "dtc_liquid",
                        reference_date=REF_DATE,
                    )

        # Historical cutoff (2025-01-01) with 2026-06-01 tier assumptions MUST fail by default.
        c_hist = dataclasses.replace(base, provenance_as_of="2025-01-01")
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(c_hist, "dtc_liquid", reference_date=datetime.date(2025, 1, 1))

        # Explicitly allowing retrospective assumptions succeeds and flags retrospective_assumptions_used=True.
        r_retro = evaluate_thermal_goodput(
            c_hist,
            "dtc_liquid",
            reference_date=datetime.date(2025, 1, 1),
            allow_retrospective_assumptions=True,
        )
        d_retro = r_retro.to_dict()
        self.assertTrue(r_retro.retrospective_assumptions_used)
        self.assertTrue(d_retro["retrospective_assumptions_used"])
        self.assertEqual(d_retro["tier_as_of"], "2026-06-01")
        self.assertEqual(d_retro["cluster_as_of"], "2025-01-01")
        self.assertEqual(d_retro["reference_date"], "2025-01-01")
        self.assertEqual(d_retro["tier_source"], COOLING_TIERS["dtc_liquid"].source)
        self.assertEqual(d_retro["evidence_class"], "SIMULATED")
        self.assertEqual(d_retro["tier_evidence_class"], "ASSUMPTION")

        # Current scenario has retrospective_assumptions_used=False and binds all provenance fields.
        r_curr = evaluate_thermal_goodput(base, "dtc_liquid", reference_date=REF_DATE)
        d_curr = r_curr.to_dict()
        self.assertFalse(d_curr["retrospective_assumptions_used"])
        self.assertEqual(d_curr["tier_as_of"], "2026-06-01")
        self.assertEqual(d_curr["cluster_as_of"], "2026-06-01")
        self.assertEqual(d_curr["reference_date"], "2026-12-26")
        self.assertEqual(d_curr["tier_source"], COOLING_TIERS["dtc_liquid"].source)
        self.assertEqual(d_curr["evidence_class"], "SIMULATED")

    def test_as_th_5_upstream_proof_temporal_cutoff_enforced_even_in_retrospective_mode(self) -> None:
        # Proof dated after cluster provenance_as_of (even before reference_date) MUST fail closed.
        for future_proof_date in ("2026-06-02", "2026-12-25"):
            c_post = _sample_bound_cluster(
                provenance_as_of="2026-06-01",
                upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of=future_proof_date),
            )
            with self.subTest(qualified_as_of=future_proof_date):
                with self.assertRaisesRegex(ValueError, "qualified_as_of"):
                    validate_thermal_cluster(c_post, REF_DATE)
                with self.assertRaisesRegex(ValueError, "qualified_as_of"):
                    evaluate_thermal_goodput(c_post, "dtc_liquid", reference_date=REF_DATE)
                with self.assertRaisesRegex(ValueError, "qualified_as_of"):
                    rank_cooling_tiers(c_post, reference_date=REF_DATE)

        # Proof newer than min(cluster_as_of, reference_date) MUST still fail closed in retrospective mode.
        for ref_d, proof_date in (
            (datetime.date(2025, 1, 1), "2025-01-02"),
            (datetime.date(2025, 1, 1), "2026-06-01"),
            (REF_DATE, "2025-01-02"),
        ):
            with self.subTest(reference_date=ref_d, qualified_as_of=proof_date):
                c_retro_bad = _sample_bound_cluster(
                    provenance_as_of="2025-01-01",
                    upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of=proof_date),
                )
                with self.assertRaisesRegex(ValueError, "qualified_as_of"):
                    evaluate_thermal_goodput(
                        c_retro_bad,
                        "dtc_liquid",
                        reference_date=ref_d,
                        allow_retrospective_assumptions=True,
                    )

        # Retrospective cooling assumptions with proof dated on exact cutoff (2025-01-01) is admitted.
        c_retro_ok = _sample_bound_cluster(
            provenance_as_of="2025-01-01",
            upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of="2025-01-01"),
        )
        r_retro_ok = evaluate_thermal_goodput(
            c_retro_ok,
            "dtc_liquid",
            reference_date=datetime.date(2025, 1, 1),
            allow_retrospective_assumptions=True,
        )
        d_retro_ok = r_retro_ok.to_dict()
        self.assertTrue(r_retro_ok.coherent_cluster_admitted)
        self.assertTrue(r_retro_ok.retrospective_assumptions_used)
        self.assertEqual(d_retro_ok["upstream_qualified_as_of"], "2025-01-01")
        json.dumps(d_retro_ok, allow_nan=False)

        # Proof dated earlier than cutoff is admitted.
        r_earlier = evaluate_thermal_goodput(
            _sample_bound_cluster(
                provenance_as_of="2026-06-01",
                upstream_fabric_qualification=_sample_upstream_qual(qualified_as_of="2026-05-31"),
            ),
            "dtc_liquid",
            reference_date=REF_DATE,
        )
        self.assertTrue(r_earlier.coherent_cluster_admitted)
        self.assertEqual(r_earlier.to_dict()["upstream_qualified_as_of"], "2026-05-31")

    # --- AS-TH-6 regressions: hot-rack subset vs homogeneous all-racks-hot ---

    def test_as_th_6_one_hot_rack_subset_vs_all_racks_hot(self) -> None:
        # 64 racks total (4608 accelerators / 72 per rack):
        # All racks hot at 140 kW vs 1 hot rack at 140 kW and 63 racks at 100 kW (mean = 100.625 kW).
        c_all_hot = _sample_cluster(rack_it_kw=140.0)
        mean_one_hot = (63 * 100.0 + 140.0) / 64.0
        c_one_hot = _sample_cluster(rack_it_kw=mean_one_hot, hottest_rack_it_kw=140.0)

        r_all = evaluate_thermal_goodput(c_all_hot, "dtc_liquid", reference_date=REF_DATE)
        r_one = evaluate_thermal_goodput(c_one_hot, "dtc_liquid", reference_date=REF_DATE)

        # Synchronous collective throttling and useful accelerators are identical (slowest rank caps the gang).
        self.assertAlmostEqual(r_one.thermal_throttle_ratio, r_all.thermal_throttle_ratio, places=6)
        self.assertAlmostEqual(r_one.collective_goodput_ratio, r_all.collective_goodput_ratio, places=6)
        self.assertAlmostEqual(r_one.useful_accelerators, r_all.useful_accelerators, places=6)
        self.assertLess(r_one.thermal_throttle_ratio, 1.0)

        # Total facility MW is significantly lower with 1 hot rack than with all 64 racks hot.
        self.assertLess(r_one.total_facility_mw, r_all.total_facility_mw)
        self.assertGreater(
            r_one.useful_accelerators_per_facility_mw, r_all.useful_accelerators_per_facility_mw
        )
        self.assertEqual(r_all.rack_load_profile, "homogeneous")
        self.assertEqual(r_one.rack_load_profile, "heterogeneous_hot_rack_subset")
        self.assertAlmostEqual(r_one.hottest_rack_it_kw, 140.0, places=3)

        # A single hot rack exceeding the hard cutoff refuses thermal admission even if average rack kW is low.
        r_hot_cutoff = evaluate_thermal_goodput(
            _sample_cluster(rack_it_kw=90.0),
            "dtc_liquid",
            ambient_excursion_c=15.0,
            min_goodput_floor=0.5,
            reference_date=REF_DATE,
            hottest_rack_it_kw=150.0,
        )
        self.assertFalse(r_hot_cutoff.thermal_admitted)
        self.assertIn("thermal_envelope_exceeded", r_hot_cutoff.refusal_reason or "")

        # A hottest_rack_it_kw exceeding total cluster IT load (e.g., 1 rack with mean 90 kW, hot 150 kW)
        # violates power conservation and raises ValueError.
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(
                _sample_cluster(accelerators=72, accelerators_per_rack=72, rack_it_kw=90.0),
                "dtc_liquid",
                reference_date=REF_DATE,
                hottest_rack_it_kw=150.0,
            )


if __name__ == "__main__":
    unittest.main()
