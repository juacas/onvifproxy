import math
import unittest

from app.spherical_ptz import grid, project, tilt_radians, unproject, validate_spherical_config


class SphericalProjectionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = validate_spherical_config({
            "hfov_degrees": 90, "vfov_degrees": 60,
            "tilt_zero_position": 0.1, "tilt_degrees_per_unit": 90,
            "k1": -0.02, "k2": 0.002, "k3": 0.0001,
        })

    def test_roundtrip_pixels(self):
        for tilt in (math.radians(-30), 0, math.radians(30)):
            for u, v in ((0.1, 0.15), (0.5, 0.5), (0.85, 0.8)):
                with self.subTest(tilt=tilt, u=u, v=v):
                    pan, dt = unproject(self.cfg, u, v, tilt)
                    x, y = project(self.cfg, pan, tilt + dt, tilt)
                    self.assertLess(math.hypot((x-u)*1920, (y-v)*1080), 0.01)

    def test_level_horizon_and_meridian_are_straight(self):
        lines = grid(self.cfg, 0)
        horizon = next(line for line in lines if line["kind"] == "elevation" and line["angle"] == 0)
        meridian = next(line for line in lines if line["kind"] == "pan" and line["angle"] == 0)
        self.assertTrue(all(abs(v - 0.5) < 1e-10 for _, v in horizon["points"]))
        self.assertTrue(all(abs(u - 0.5) < 1e-10 for u, _ in meridian["points"]))

    def test_horizon_and_center_pan_curve_at_nonzero_tilt(self):
        cfg = dict(self.cfg, k1=0, k2=0, k3=0)
        for tilt in (math.radians(-22), math.radians(22)):
            horizon = [project(cfg, p, 0, tilt)[1] for p in (math.radians(-20), 0, math.radians(20))]
            expected = 0.5 + 0.5 / math.tan(math.radians(30)) * math.tan(tilt)
            for value in horizon:
                self.assertAlmostEqual(value, expected)
            center = project(cfg, 0, tilt, tilt)
            left = project(cfg, math.radians(-20), tilt, tilt)
            right = project(cfg, math.radians(20), tilt, tilt)
            self.assertAlmostEqual(center[1], 0.5)
            self.assertAlmostEqual(left[1], right[1])
            self.assertGreater((center[1] - left[1]) * tilt, 0)

    def test_two_stage_trajectory_ends_at_optical_center(self):
        tilt = math.radians(-20)
        u, v = 0.8, 0.3
        pan, delta_tilt = unproject(self.cfg, u, v, tilt)
        target = project(self.cfg, pan, tilt + delta_tilt, tilt)
        intermediate = project(self.cfg, 0, tilt + delta_tilt, tilt)
        end = project(self.cfg, 0, tilt, tilt)
        self.assertAlmostEqual(target[0], u, places=5)
        self.assertAlmostEqual(target[1], v, places=5)
        self.assertAlmostEqual(intermediate[0], self.cfg["cx"])
        self.assertAlmostEqual(end[0], self.cfg["cx"])
        self.assertAlmostEqual(end[1], self.cfg["cy"])

    def test_pixels_intrinsics_and_tilt_calibration(self):
        cfg = validate_spherical_config({"image_width": 1920, "image_height": 1080,
                                        "fx": 960, "fy": 540, "cx_pixels": 940,
                                        "cy_pixels": 530, "tilt_zero_position": 0.1,
                                        "tilt_degrees_per_unit": -90})
        self.assertAlmostEqual(cfg["hfov_degrees"], 90)
        self.assertAlmostEqual(tilt_radians(cfg, 0.2), math.radians(-9))
        self.assertEqual(unproject(cfg, 940/1920, 530/1080, 0), (0.0, 0.0))

    def test_invalid_distortion_fails_closed(self):
        cfg = dict(self.cfg, k1=-100)
        with self.assertRaises(ValueError):
            unproject(cfg, 1, 1, 0)

    def test_estimated_grid_scale_can_follow_vertical_fov(self):
        source = {"hfov_degrees": 70, "vfov_degrees": 80, "tilt_zero_position": 1,
                  "tilt_degrees_per_unit": -90, "grid_position_source": "estimated",
                  "grid_tilt_zero_position": 0.8, "grid_tilt_degrees_per_unit": 60}
        fixed = validate_spherical_config(source)
        automatic = validate_spherical_config({**source, "grid_tilt_scale_mode": "fov"})
        inverted = validate_spherical_config({**source, "grid_tilt_scale_mode": "fov", "tilt_invert": True})
        self.assertEqual(fixed["grid_tilt_degrees_per_unit"], 60)
        self.assertEqual(automatic["grid_tilt_degrees_per_unit"], 80)
        self.assertEqual(inverted["grid_tilt_degrees_per_unit"], -80)

    def test_pan_curve_compresses_near_vertical_orientation(self):
        cfg = dict(self.cfg, k1=0, k2=0, k3=0)
        def span(tilt):
            left = project(cfg, math.radians(-30), tilt, tilt)
            right = project(cfg, math.radians(30), tilt, tilt)
            return right[0] - left[0]
        self.assertLess(span(math.radians(-88.2)), span(math.radians(-82.2)) / 3)
