"""CLI behavior, including the CI-gate exit codes."""

import contextlib
import io
import sys
import unittest

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])

from cooling.cli import main  # noqa: E402


def run(*argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(list(argv))
    return code, buf.getvalue()


class TestCli(unittest.TestCase):
    def test_ladder_lists_all_rungs(self):
        code, out = run("ladder")
        self.assertEqual(code, 0)
        for name in ("legacy-air", "contained-air", "rear-door-hx",
                     "direct-to-chip", "immersion"):
            self.assertIn(name, out)

    def test_gate_blocks_air_at_nvl72_density(self):
        code, out = run("gate", "--density", "120", "--rung",
                        "contained-air")
        self.assertEqual(code, 1)
        self.assertIn("BLOCKED", out)

    def test_gate_passes_liquid_at_nvl72_density(self):
        code, out = run("gate", "--density", "120", "--rung",
                        "direct-to-chip")
        self.assertEqual(code, 0)
        self.assertIn("OK", out)

    def test_gate_blocks_beyond_ladder(self):
        code, out = run("gate", "--density", "250")
        self.assertEqual(code, 1)

    def test_capacity_prints_freed_mw(self):
        code, out = run("capacity", "--feed-mw", "10",
                        "--pue-from", "1.5", "--pue-to", "1.2")
        self.assertEqual(code, 0)
        self.assertIn("+1.67 MW", out)

    def test_fleet_runs(self):
        code, out = run("fleet")
        self.assertEqual(code, 0)
        self.assertIn("2024", out)

    def test_validate_passes(self):
        code, out = run("validate")
        self.assertEqual(code, 0)
        self.assertNotIn("FAIL\n", out)

    def test_invalid_input_exits_2_without_traceback(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            code, _ = run("gate", "--density", "0")
        self.assertEqual(code, 2)
        self.assertIn("error:", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            code, _ = run("capacity", "--feed-mw", "-10",
                          "--pue-from", "1.5", "--pue-to", "1.2")
        self.assertEqual(code, 2)

    def test_admission_verdicts_keep_planning_limits_visible(self):
        cases = (
            (("--density", "100", "--racks", "1", "--feeder-step-mw", "10"), 0, "ADMIT"),
            (("--density", "100", "--racks", "1000"), 1, "DENY"),
            (("--density", "100", "--racks", "10", "--halls", "2", "--feeder-step-mw", "1.5"), 1, "STAGGER"),
            (("--density", "250"), 1, "no rung on the ladder"),
        )
        for args, expected_code, verdict in cases:
            with self.subTest(args=args):
                code, out = run("admit", *args)
                self.assertEqual(code, expected_code)
                self.assertIn(verdict, out)
                self.assertIn("Planning model: annual climate-average PUE", out)
                self.assertIn("not instantaneous or worst-hour draw", out)
                self.assertIn("No peak-power safety clearance or authority to energize equipment.", out)
                self.assertLess(out.index("Planning model:"), out.index(verdict))

    def test_admission_help_states_planning_boundary(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as exit:
            main(["admit", "--help"])
        self.assertEqual(exit.exception.code, 0)
        text = " ".join(buf.getvalue().split())
        self.assertIn("annual climate-average PUE", text)
        self.assertIn("not peak-power safety clearance or authority to energize equipment", text)

    def test_nonfinite_admission_inputs_exit_2(self):
        for flag in ("--density", "--feed-mw", "--feeder-limit-mw",
                     "--feeder-step-mw", "--need-ride-through"):
            for value in ("nan", "inf", "-inf"):
                with self.subTest(flag=flag, value=value):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        code, out = run("admit", "--density", "100",
                                        f"{flag}={value}")
                    self.assertEqual(code, 2)
                    self.assertIn("error:", err.getvalue())
                    self.assertNotIn("ADMIT", out)
                    self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
