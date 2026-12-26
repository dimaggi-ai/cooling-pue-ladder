"""Unit and boundary regression tests for cooling.thermal_goodput."""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import unittest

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


class TestThermalGoodput(unittest.TestCase):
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
        # but coherent_cluster_admitted MUST stay False.
        r_thermal_only = evaluate_thermal_goodput(_sample_cluster(), "dtc_liquid", reference_date=REF_DATE)
        d_only = r_thermal_only.to_dict()
        self.assertTrue(r_thermal_only.thermal_admitted)
        self.assertFalse(r_thermal_only.coherent_cluster_admitted)
        self.assertEqual(r_thermal_only.fabric_qualification_status, FABRIC_STATUS_THERMAL_ONLY)
        self.assertIsNone(r_thermal_only.upstream_qualification_id)
        self.assertNotIn("admitted", d_only)
        self.assertIn("upstream_fabric_qualification_required", r_thermal_only.coherent_refusal_reason or "")

        # With matching upstream fabric qualification bound, coherent_cluster_admitted is True.
        c_bound = _sample_cluster(upstream_fabric_qualification=_sample_upstream_qual())
        r_bound = evaluate_thermal_goodput(c_bound, "dtc_liquid", reference_date=REF_DATE)
        self.assertTrue(r_bound.thermal_admitted)
        self.assertTrue(r_bound.coherent_cluster_admitted)
        self.assertEqual(r_bound.fabric_qualification_status, FABRIC_STATUS_UPSTREAM_BOUND)
        self.assertEqual(r_bound.upstream_qualification_id, "fab-qual-site-a-001")
        self.assertIsNone(r_bound.coherent_refusal_reason)

        # Mismatched fabric_id or scale_up_domain_size fails closed.
        with self.assertRaises(ValueError):
            validate_thermal_cluster(
                _sample_cluster(upstream_fabric_qualification=_sample_upstream_qual(fabric_id="other-fabric")),
                REF_DATE,
            )
        with self.assertRaises(ValueError):
            validate_thermal_cluster(
                _sample_cluster(upstream_fabric_qualification=_sample_upstream_qual(scale_up_domain_size=144)),
                REF_DATE,
            )

    # --- AS-TH-2 regressions: CDU failover inapplicable on air & strict bool check ---

    def test_as_th_2_air_ignores_inapplicable_cdu_failover_and_rejects_non_bool(self) -> None:
        self.assertFalse(COOLING_TIERS["air"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["rdhx"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["dtc_liquid"].has_cdu_loop)
        self.assertTrue(COOLING_TIERS["immersion"].has_cdu_loop)

        c_air = CoherentThermalCluster("x", True, 4608, 16384, 72, 30.0, 1.0, "2026-06-01", ("loop",))
        r_no_fault = evaluate_thermal_goodput(
            c_air, "air", cdu_pump_failover=False, min_goodput_floor=0.89, reference_date=REF_DATE
        )
        r_cdu_fault = evaluate_thermal_goodput(
            c_air, "air", cdu_pump_failover=True, min_goodput_floor=0.89, reference_date=REF_DATE
        )

        self.assertAlmostEqual(r_cdu_fault.effective_pue, 1.45, places=6)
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
        self.assertAlmostEqual(by_tier["air"]["effective_pue"], 1.45, places=4)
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

        # DTC +15C: nameplate=132.0, derated=108.24, hard_cutoff=1.35*108.24=146.124
        r_140 = evaluate_thermal_goodput(
            dataclasses.replace(base, rack_it_kw=140.0),
            "dtc_liquid",
            ambient_excursion_c=15.0,
            min_goodput_floor=0.5,
            reference_date=REF_DATE,
        )
        self.assertAlmostEqual(r_140.nameplate_max_rack_kw, 132.0, places=3)
        self.assertAlmostEqual(r_140.effective_derated_max_rack_kw, 108.24, places=3)
        self.assertAlmostEqual(r_140.hard_cutoff_rack_kw, 146.124, places=3)
        self.assertTrue(r_140.thermal_admitted)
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
                self.assertAlmostEqual(d["hard_cutoff_rack_kw"], 146.124, places=3)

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
