#!/usr/bin/env python3
"""Offline regression tests for filtered v1.5.1 comparisons."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
import compare_kiri_podman_vms as mod


def make_data(value):
    return {'benchmark_version': '1.4.0', 'runs': 30,
            'engine': 'kiri' if value == 10 else 'podman',
            'benchmarks': {'ps': {'samples_ms': [value]*29 + [value*7]},
                           'run': {'samples_ms': [value*3]*30}},
            'test_c': {'unchanged': True}}


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = []
        for i, val in enumerate((10, 20)):
            path = Path(self.tmp.name)/f'engine{i}.json'
            raw = mod._raw_sibling(path)
            doc = make_data(val)
            raw.write_text(json.dumps(doc))
            path.write_text(json.dumps(mod.apply_filter(doc, 3.0, 2)))
            self.paths.append(path)

    def test_filtered_counts_29_vs_29(self):
        a, raw = mod._load_verified_pair(self.paths[0])
        self.assertEqual(len(a['benchmarks']['ps']['samples_ms']), 29)
        self.assertEqual(len(json.loads(raw.read_text())['benchmarks']['ps']['samples_ms']), 30)

    def test_accept_30_vs_29(self):
        # Only the second engine has a flagged sample.
        first = self.paths[0]
        original = json.loads(mod._raw_sibling(first).read_text())
        original['benchmarks']['ps']['samples_ms'] = [10]*30
        mod._raw_sibling(first).write_text(json.dumps(original))
        first.write_text(json.dumps(mod.apply_filter(original, 3.0, 2)))
        result = SimpleNamespace(returncode=0, stdout='RAW HEADER\nTEST C: HTTP SERVICE AND NAME ROUTING\nC1 descriptive\nC3 not comparable\n', stderr='')
        with patch.object(mod, '_run_core_compare', return_value=(result.returncode, result.stdout, result.stderr)) as run:
            self.assertEqual(mod._filtered_compare(['--compare', *(str(p) for p in self.paths)]), 0)
            self.assertEqual(run.call_args.args[0], [str(mod._raw_sibling(p)) for p in self.paths])

    def test_tamper_detected(self):
        bad = self.paths[0]
        doc = json.loads(bad.read_text())
        doc['benchmarks']['ps']['median_ms'] = 0.001
        bad.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            mod._load_verified_pair(bad)

    def test_missing_original_detected(self):
        mod._raw_sibling(self.paths[0]).unlink()
        with self.assertRaisesRegex(ValueError, 'Missing original'):
            mod._load_verified_pair(self.paths[0])

    def test_http_tamper_detected(self):
        bad = self.paths[0]
        doc = json.loads(bad.read_text())
        doc['test_c']['unchanged'] = False
        bad.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            mod._load_verified_pair(bad)

if __name__ == '__main__':
    unittest.main()
