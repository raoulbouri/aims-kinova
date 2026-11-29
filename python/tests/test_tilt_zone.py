"""Height-dependent tilt limit (low_zone_z_m): a tilted camera may look from high up but never reach the toy tilted."""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from kinova import safety  # noqa: E402
from kinova.arms import FakeArm  # noqa: E402
from kinova.envelope import (Envelope, Routine, RoutineStopped, _quat_xyz, _slerp, _tilt_of_quat,  # noqa: E402
                             tilt_from_down_deg)

ZONED = Envelope(name="zoned", box_min=[0.10, -0.20, 0.04], box_max=[0.42, 0.33, 0.61], max_lin_speed=0.05,
                 max_ang_speed=30.0, max_tilt_deg=38.0, low_zone_z_m=0.188, low_zone_max_tilt_deg=5.0,
                 max_joint_torque_nm=0.7, max_rotation_deg=360.0)
DOWN = (180.0, 0.0, 90.0)
TILT30 = (150.0, 0.0, 90.0)                                  # 30 deg from straight down


def pose(x, y, z, r):
    return {"x": x, "y": y, "z": z, "theta_x": r[0], "theta_y": r[1], "theta_z": r[2]}


def routine(start):
    return Routine(FakeArm(pose=start), ZONED, cap_lin=0.10, cap_ang=30.0, assume_yes=True)


class TestQuaternionMatchesKortexTilt(unittest.TestCase):
    def test_random_angles(self):
        rng = random.Random(0)
        for _ in range(500):
            a = [rng.uniform(-180, 180) for _ in range(3)]
            self.assertAlmostEqual(_tilt_of_quat(_quat_xyz(*a)), tilt_from_down_deg(a[0], a[1]), places=6)

    def test_slerp_ends(self):
        q0, q1 = _quat_xyz(*DOWN), _quat_xyz(*TILT30)
        self.assertAlmostEqual(_tilt_of_quat(_slerp(q0, q1, 0.0)), 0.0, places=6)
        self.assertAlmostEqual(_tilt_of_quat(_slerp(q0, q1, 1.0)), 30.0, places=6)
        self.assertAlmostEqual(_tilt_of_quat(_slerp(q0, q1, 0.5)), 15.0, places=6)


class TestZoneRules(unittest.TestCase):
    def test_tilted_views_allowed_above_the_line(self):
        r = routine(pose(0.20, 0.05, 0.30, DOWN))
        self.assertTrue(r.move_to_pose(0.20, 0.05, 0.30, *TILT30)["ok"])       # tilt in place, high up
        self.assertTrue(r.move_to_pose(0.22, 0.10, 0.20, *TILT30)["ok"])       # move while tilted, still above
        self.assertTrue(r.move_to_pose(0.22, 0.10, 0.20, *DOWN)["ok"])          # straighten up above the line
        self.assertTrue(r.move_to_pose(0.22, 0.10, 0.06, *DOWN)["ok"])          # then descend upright
        self.assertIsNone(r.stopped)

    def test_tilted_target_in_the_low_zone_is_refused(self):
        r = routine(pose(0.22, 0.10, 0.10, DOWN))
        with self.assertRaises(RoutineStopped):
            r.move_to_pose(0.22, 0.10, 0.10, 175.0, 8.0, 90.0)                    # 8 deg tilt down low
        self.assertIn("tilted", r.stopped)

    def test_tilted_start_cannot_descend_into_the_zone_even_ending_upright(self):
        r = routine(pose(0.22, 0.10, 0.25, TILT30))
        with self.assertRaises(RoutineStopped):
            r.move_to_pose(0.22, 0.10, 0.10, *DOWN)
        self.assertIn("low zone", r.stopped)

    def test_cannot_tilt_while_leaving_the_zone(self):
        r = routine(pose(0.22, 0.10, 0.10, DOWN))
        with self.assertRaises(RoutineStopped):
            r.move_to_pose(0.22, 0.10, 0.25, *TILT30)
        self.assertIn("low zone", r.stopped)

    def test_mild_tilt_into_zone_allowed_within_low_limit(self):
        r = routine(pose(0.22, 0.10, 0.25, (176.0, 0.0, 90.0)))                  # 4 deg
        self.assertTrue(r.move_to_pose(0.22, 0.10, 0.10, 177.0, 2.0, 90.0)["ok"])

    def test_rotation_needs_upright_tool_even_high_up(self):
        r = routine(pose(0.20, 0.05, 0.30, TILT30))
        with self.assertRaises(RoutineStopped):
            r.rotate(30.0)
        self.assertIn("rotation needs the tool", r.stopped)
        r2 = routine(pose(0.22, 0.10, 0.06, DOWN))
        self.assertTrue(r2.rotate(30.0)["ok"])

    def test_cannot_start_tilted_in_the_zone(self):
        with self.assertRaises(safety.SafetyError):
            routine(pose(0.22, 0.10, 0.10, TILT30))

    def test_bad_zone_settings_rejected(self):
        for kw in ({"low_zone_z_m": 0.9}, {"low_zone_max_tilt_deg": 40.0}):
            bad = Envelope(**dict(ZONED.__dict__, **kw))
            with self.assertRaises(safety.SafetyError):
                bad.check_caps(0.10, 30.0)

    def test_summary_mentions_the_zone(self):
        self.assertIn("at or below z=0.188", ZONED.summary())

    def test_no_zone_keeps_old_behaviour(self):
        plain = Envelope(**dict(ZONED.__dict__, low_zone_z_m=None, max_tilt_deg=5.0))
        self.assertEqual(plain.check_path((0.2, 0, 0.1) + TILT30, (0.2, 0, 0.3) + DOWN), [])
        with self.assertRaises(safety.SafetyError):
            plain.check_pose(0.2, 0.0, 0.3, *TILT30)


if __name__ == "__main__":
    unittest.main()
