#!/usr/bin/env python3
"""Unit tests for optional 1.5.0 filtering, no container engines required."""
import importlib.util
import unittest
from pathlib import Path

import compare_kiri_podman_vms as benchmark


class OutlierFilterTests(unittest.TestCase):
    def test_110_second_outlier(self):
        x = [58.893, 65.810, 62.185, 48.093, 61.658, 56.594, 50.016,
             157.071, 59.179, 47.267, 60.095, 46.050, 42.856, 51.796,
             63.177, 57.323, 110796.397, 121.354, 65.172, 50.829,
             50.870, 67.132, 60.344, 54.261, 47.536, 77.062, 57.749,
             63.892, 50.421, 70.886]
        kept, removed, status, baseline = benchmark.filter_samples(x)
        self.assertEqual(status, "filtered")
        self.assertEqual([item["run"] for item in removed], [17])
        self.assertEqual(len(kept), 29)
        self.assertEqual(len(x), 30)
        self.assertAlmostEqual(baseline, 59.036)

    def test_low_outlier(self):
        kept, removed, status, _ = benchmark.filter_samples([9, 10, 10, 10, 10, 1])
        self.assertEqual(status, "filtered")
        self.assertEqual(len(kept), 5)
        self.assertEqual(removed[0]["run"], 6)

    def test_no_outliers(self):
        _, removed, status, _ = benchmark.filter_samples([9, 10, 11, 10, 9])
        self.assertEqual(status, "no_outliers")
        self.assertFalse(removed)

    def test_too_many_candidates(self):
        x = [10, 10, 10, 10, 50, 60, 70]
        kept, removed, status, _ = benchmark.filter_samples(x)
        self.assertEqual(status, "unstable_too_many_outliers")
        self.assertEqual(kept, x)
        self.assertFalse(removed)

    def test_do_not_modify_original_json(self):
        data = {"benchmarks": {"ps": {"samples_ms": [9, 10, 10, 11, 100]},
                               "run": {"samples_ms": [9, 10, 10, 11, 100]}}}
        out = benchmark.apply_filter(data, 3, 2)
        self.assertEqual(len(data["benchmarks"]["ps"]["samples_ms"]), 5)
        self.assertEqual(len(out["benchmarks"]["ps"]["samples_ms"]), 4)
        self.assertIn("outlier_analysis", out)

    def test_typos_alias(self):
        opts, other = benchmark.parse_wrapper_args(["--inbnore-outlines", "--runs", "30"])
        self.assertTrue(opts.ignore_outliers)
        self.assertEqual(other, ["--runs", "30"])


if __name__ == "__main__":
    unittest.main()
