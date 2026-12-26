"""Unit and boundary tests for cooling.thermal_goodput."""

from __future__ import annotations

import datetime
import math
import unittest

from cooling.thermal_goodput import (
    CoherentThermalCluster,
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


class TestThermalGoodput(unittest.TestCase):
    def test_refuses_multi_site_over_ceiling_future_date_and_nan(self) -> None:
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(single_coherent_site=False), REF_DATE)
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(accelerators=50_000), REF_DATE)
        with self.assertRaises(ValueError):
            validate_thermal_cluster(_sample_cluster(provenance_as_of="2027-02-01"), REF_DATE)
        with self.assertRaises(ValueError):
            evaluate_thermal_goodput(_sample_cluster(), "dtc_liquid", ambient_excursion_c=math.nan, reference_date=REF_DATE)

    def test_high_density_120kw_rack_refuses_air_and_rdhx_admits_dtc_and_immersion(self) -> None:
        c = _sample_cluster(rack_it_kw=120.0)
        r_air = evaluate_thermal_goodput(c, "air", reference_date=REF_DATE)
        r_rdhx = evaluate_thermal_goodput(c, "rdhx", reference_date=REF_DATE)
        r_dtc = evaluate_thermal_goodput(c, "dtc_liquid", reference_date=REF_DATE)
        r_imm = evaluate_thermal_goodput(c, "immersion", reference_date=REF_DATE)

        self.assertFalse(r_air.admitted)
        self.assertFalse(r_rdhx.admitted)
        self.assertTrue(r_dtc.admitted)
        self.assertTrue(r_imm.admitted)
        self.assertEqual(r_dtc.thermal_throttle_ratio, 1.0)
        self.assertGreater(r_imm.useful_accelerators_per_facility_mw, r_dtc.useful_accelerators_per_facility_mw)

    def test_ambient_excursion_and_cdu_failover_trigger_throttling_and_lower_goodput(self) -> None:
        # At 130 kW/rack on DTC (ceiling 132 kW), normal operation is unthrottled,
        # while +6C ambient excursion + CDU failover drops effective ceiling and throttles the gang.
        c = _sample_cluster(rack_it_kw=130.0)
        normal = evaluate_thermal_goodput(c, "dtc_liquid", ambient_excursion_c=0.0, cdu_pump_failover=False, reference_date=REF_DATE)
        stressed = evaluate_thermal_goodput(c, "dtc_liquid", ambient_excursion_c=6.0, cdu_pump_failover=True, reference_date=REF_DATE)

        self.assertEqual(normal.thermal_throttle_ratio, 1.0)
        self.assertLess(stressed.thermal_throttle_ratio, 1.0)
        self.assertLess(stressed.useful_accelerators_per_facility_mw, normal.useful_accelerators_per_facility_mw)

    def test_rank_cooling_tiers_puts_admitted_highest_useful_per_mw_first(self) -> None:
        ranked = rank_cooling_tiers(_sample_cluster(rack_it_kw=120.0), reference_date=REF_DATE)
        self.assertEqual(len(ranked), 4)
        self.assertTrue(ranked[0]["admitted"])
        self.assertEqual(ranked[0]["tier_id"], "immersion")
        self.assertEqual(ranked[1]["tier_id"], "dtc_liquid")
        self.assertFalse(ranked[-1]["admitted"])


if __name__ == "__main__":
    unittest.main()
