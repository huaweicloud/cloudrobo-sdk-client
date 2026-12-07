"""Offline odometry and VLN trajectory replay; no actuator or cloud connection."""

import math
import unittest

from cloudrobo_r2c.robots.genisom.l1.navigation import Pose2D, WaypointFollower

ORIGIN = Pose2D(0.0, 0.0, 0.0)


class WaypointFollowerTests(unittest.TestCase):
    def setUp(self):
        self.controller = WaypointFollower(yaw_encoding="half_angle")

    def submit(self, values, origin=ORIGIN, at=10.0):
        self.controller.submit(values, origin, observed_at=at, now=at)

    def step(self, pose=ORIGIN, now=10.0, pose_at=None, armed=True):
        return self.controller.step(
            pose, pose_at=now if pose_at is None else pose_at, now=now, armed=armed
        )

    def assert_stopped(self, command, status):
        self.assertEqual(command.status, status)
        self.assertEqual((command.forward, command.lateral, command.yaw), (0, 0, 0))

    def test_anchor_to_image_pose_and_rotate_error_to_current_body(self):
        self.submit([[1, 0, 0, 1]] * 8, Pose2D(5.0, 4.0, math.pi / 2))
        command = self.step(Pose2D(5.0, 4.25, 0.0))
        self.assertEqual(command.waypoint_index, 0)
        self.assertAlmostEqual(command.forward, 0.0)
        self.assertAlmostEqual(command.lateral, 0.20)
        self.assertAlmostEqual(command.yaw, 0.20)
        self.assert_stopped(self.step(Pose2D(5.0, 5.0, math.pi / 2)), "complete")

    def test_advance_in_order_and_complete_from_measured_displacement(self):
        self.submit([[x * 0.25, 0, 0, 1] for x in range(1, 9)])
        for n in range(8):
            command = self.step(Pose2D(n * 0.25, 0, 0), now=10 + n * 0.2)
            self.assertEqual(command.waypoint_index, n)
            self.assertEqual((command.forward, command.lateral, command.yaw), (0.20, 0.0, 0.0))
        self.assert_stopped(self.step(Pose2D(2, 0, 0), now=12.5), "complete")

    def test_replacement_and_axis_limit(self):
        self.submit([1, 0, 0, 1] * 8)
        self.submit([[-1, -1, 0, 1] * 8], at=10.1)
        command = self.step(now=10.1)
        self.assertLess(command.forward, 0)
        self.assertAlmostEqual(command.forward, command.lateral)
        self.assertAlmostEqual(math.hypot(command.forward, command.lateral), 0.20)

    def test_heading_encoding_and_wrap(self):
        encoded = [0, 0, math.sin(0.15), math.cos(0.15)] * 8
        self.submit(encoded)
        self.assertAlmostEqual(self.step().yaw, 0.20)
        self.controller = WaypointFollower(yaw_encoding="full_angle")
        self.submit(encoded)
        self.assertAlmostEqual(self.step().yaw, 0.15)
        self.submit(encoded, Pose2D(0, 0, math.pi - 0.05), at=10.2)
        self.assert_stopped(self.step(Pose2D(0, 0, -math.pi + 0.1), now=10.2), "complete")
        with self.assertRaises(ValueError):
            WaypointFollower(yaw_encoding="auto")

    def test_half_angle_decodes_heading_independent_of_vector_length(self):
        for magnitude in (0.94, 0.40, 1.30):
            with self.subTest(magnitude=magnitude):
                self.controller = WaypointFollower(yaw_encoding="half_angle")
                self.submit([0.25, 0, magnitude * math.sin(0.08), magnitude * math.cos(0.08)] * 8)
                self.assertAlmostEqual(self.step().yaw, 0.16)

        self.controller = WaypointFollower(yaw_encoding="full_angle")
        with self.assertRaisesRegex(ValueError, "unit sine/cosine pair"):
            self.submit([0.25, 0, 0, 0.94] * 8)

    def test_half_angle_rejects_missing_direction_in_any_waypoint(self):
        for heading in ((0, 0), (1e-9, -1e-9), (math.inf, 1)):
            with self.subTest(heading=heading):
                self.controller = WaypointFollower(yaw_encoding="half_angle")
                self.submit([0.25, 0, 0, 1] * 8)
                with self.assertRaises(ValueError):
                    self.submit([0.25, 0, 0, 1] * 7 + [0.25, 0, *heading], at=11)
                self.assert_stopped(self.step(now=11), "rejected")

    def test_follow_xy_skips_near_points_and_uses_zero_turn(self):
        self.controller = WaypointFollower(yaw_encoding="half_angle", follow_xy=True)
        origin = Pose2D(5, 4, math.pi / 2)
        points = [[0.02, 0, 0.96, 0.02], [0.05, 0, 0.96, 0.02], [0.25, 0.15, 0, 0]] + [
            [0.25, 0.15, 0.90, 0.25]
        ] * 5
        self.submit(points, origin)
        first = self.step(origin)
        self.assertEqual(first.waypoint_index, 2)
        self.assertGreater(first.forward, 0)
        self.assertGreater(first.lateral, 0)
        self.assertEqual(first.yaw, 0)
        self.assertAlmostEqual(math.hypot(first.forward, first.lateral), 0.10)
        at_goal = Pose2D(4.85, 4.25, -1.0)
        self.assert_stopped(self.step(at_goal), "complete")

    def test_follow_xy_retains_radius_freshness_and_finite_value_checks(self):
        for waypoint in ([3.1, 0, 0, 0], [0.25, 0, math.nan, 0]):
            with self.subTest(waypoint=waypoint), self.assertRaises(ValueError):
                WaypointFollower(yaw_encoding="half_angle", follow_xy=True).submit(
                    [waypoint] * 8, ORIGIN, observed_at=10, now=10
                )
        self.controller = WaypointFollower(yaw_encoding="half_angle", follow_xy=True)
        self.submit([[0.25, 0, 0, 0]] * 8)
        self.assert_stopped(self.step(now=10.6, pose_at=10), "stale_pose")

    def test_front_camera_follow_stops_if_waypoint_is_behind_current_pose(self):
        self.controller = WaypointFollower(yaw_encoding="half_angle", follow_xy=True)
        self.submit([[0.25, 0, 0, 0]] * 8)
        self.assertGreater(self.step().forward, 0)
        self.assert_stopped(self.step(Pose2D(0.45, 0, 0)), "target_behind")
        self.assert_stopped(self.step(), "target_behind")

    def test_no_motion_after_cancel_disarm_stale_pose_or_path_timeout(self):
        path = [1, 0, 0, 1] * 8
        self.submit(path)
        self.assert_stopped(self.controller.cancel(), "cancelled")
        self.assert_stopped(self.step(), "cancelled")
        self.submit(path, at=11)
        self.assert_stopped(self.step(now=11, armed=False), "disarmed")
        self.assert_stopped(self.step(now=11, armed=True), "disarmed")
        self.submit(path, at=12)
        self.assert_stopped(self.step(now=12.51, pose_at=12), "stale_pose")
        self.assert_stopped(self.step(now=12.52), "stale_pose")
        self.submit(path, at=13)
        self.assert_stopped(self.step(now=16), "expired")
        self.submit(path, at=17)
        self.assert_stopped(self.step(pose=None, now=17), "stale_pose")

    def test_reject_incomplete_replayed_expired_and_malformed_paths(self):
        valid = [1, 0, 0, 1] * 8
        for bad in (
            valid[:-1],
            [0] * 32,
            [4, 0, 0, 1] * 8,
            [math.nan, 0, 0, 1] * 8,
            [True, 0, 0, 1] * 8,
            [[1, 0, 1] for _ in range(8)],
        ):
            with self.subTest(bad=bad):
                self.controller = WaypointFollower(yaw_encoding="half_angle")
                self.submit(valid)
                with self.assertRaises(ValueError):
                    self.submit(bad, at=11)
                self.assert_stopped(self.step(now=11), "rejected")
        with self.assertRaises(ValueError):
            self.submit(valid, at=10)
        for stamp in (7, 12, math.nan):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                self.controller.submit(valid, ORIGIN, observed_at=stamp, now=11)


if __name__ == "__main__":
    unittest.main()
