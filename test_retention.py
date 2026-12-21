#!/usr/bin/env python3
"""v1.5.2 configuration, filtering, backward-compatibility, comparison tests."""
import importlib.util
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
import compare_kiri_podman_vms as mod


def source(outliers=5, base=10, n=100):
    return {'benchmark_version': '1.4.0', 'runs': n, 'engine': 'kiri',
            'benchmarks': {'ps': {'samples_ms': [base] * (n - outliers) + [base * 7] * outliers},
                           'run': {'samples_ms': [base*2] * n}},
            'test_c': {'untouched': True}}


class RetentionTests(unittest.TestCase):
    def test_custom_runs_and_five_exclusions(self):
        result = mod.apply_filter(source(5), 3, 5, 75)
        meta = result['outlier_analysis']['tests']['ps']
        self.assertEqual((meta['raw_count'], meta['retained_count']), (100, 95))
        self.assertEqual(len(meta['removed']), 5)
        self.assertEqual(meta['status'], 'filtered')
        self.assertEqual(result['outlier_analysis']['minimum_retained_pct'], 75.0)

    def test_proportional_limit_blocks_more_than_allowed(self):
        self.assertEqual(mod.apply_filter(source(4, n=10), 3, 5, 60)['outlier_analysis']['tests']['ps']['status'], 'filtered')
        a = mod.apply_filter(source(4, n=10), 3, 5, 75)['outlier_analysis']['tests']['ps']
        self.assertEqual(a['status'], 'unstable_low_retention')
        self.assertEqual(a['retained_count'], 10)
        self.assertEqual(a['removed'], [])

    def test_more_than_max_candidates_keeps_all(self):
        a = mod.apply_filter(source(5), 3, 3, 0)['outlier_analysis']['tests']['ps']
        self.assertEqual(a['status'], 'unstable_too_many_outliers')
        self.assertEqual(a['retained_count'], 100)

    def test_zero_disables_pct(self):
        a = mod.apply_filter(source(4, n=10), 3, 4, 0)['outlier_analysis']['tests']['ps']
        self.assertEqual(a['retained_count'], 6)
        self.assertEqual(a['status'], 'filtered')

    def test_min_three_remains(self):
        kept, removed, status, _ = mod.filter_samples([1, 1, 10, 100, 100], 3, 10, 0)
        self.assertEqual(status, 'unstable_too_few_samples')
        self.assertEqual(len(kept), 5)
        self.assertEqual(removed, [])

    def test_invalid_pct(self):
        for pct in (-1, 101, float('nan'), float('inf'), True):
            with self.subTest(pct=pct), self.assertRaises(ValueError):
                mod.apply_filter(source(), 3, 5, pct)

    def test_parse_cli(self):
        opts, rest = mod.parse_wrapper_args(['--min-retained-pct', '60', '--runs', '100', '--max-outliers', '5'])
        self.assertEqual(opts.min_retained_pct, 60)
        self.assertEqual(opts.max_outliers, 5)
        self.assertEqual(rest, ['--runs', '100'])

    def test_sibling_roundtrip_and_legacy_v151(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/'test.json'
            raw = mod._raw_sibling(path)
            record = source(5)
            raw.write_text(json.dumps(record))
            filtered = mod.apply_filter(record, 3, 5, 60)
            path.write_text(json.dumps(filtered))
            validated, _ = mod._load_verified_pair(path)
            self.assertEqual(validated, filtered)
            legacy = mod.apply_filter(record, 3, 2)
            legacy['outlier_analysis'].pop('minimum_retained_pct')
            legacy['outlier_analysis']['implementation_version'] = '1.5.1'
            path.write_text(json.dumps(legacy))
            validated, _ = mod._load_verified_pair(path)
            self.assertEqual(validated, legacy)

    def test_tamper_pct_metadata_detected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/'test.json'
            record = source(4, n=10)
            mod._raw_sibling(path).write_text(json.dumps(record))
            filtered = mod.apply_filter(record, 3, 5, 75)
            filtered['outlier_analysis']['minimum_retained_pct'] = 60
            path.write_text(json.dumps(filtered))
            with self.assertRaisesRegex(ValueError, 'disagrees'):
                mod._load_verified_pair(path)

    def test_mixed_policy_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            paths=[]
            for n, pct in [(0, 60), (1, 75)]:
                path=Path(td)/f'{n}.json'
                doc=source(5)
                doc['engine']='kiri' if n == 0 else 'podman'
                mod._raw_sibling(path).write_text(json.dumps(doc))
                path.write_text(json.dumps(mod.apply_filter(doc, 3, 5, pct)))
                paths.append(path)
            with self.assertRaisesRegex(ValueError, 'policies differ'):
                mod._filtered_compare(['--compare', *map(str, paths)])

    def test_30_vs_28_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            paths=[]
            for i, count in enumerate((0, 2)):
                path=Path(td)/f'{i}.json'
                doc=source(count, n=30)
                doc['engine']='kiri' if i == 0 else 'podman'
                mod._raw_sibling(path).write_text(json.dumps(doc))
                path.write_text(json.dumps(mod.apply_filter(doc, 3, 5, 60)))
                paths.append(path)
            with patch.object(mod, '_run_core_compare', return_value=(
                0, 'TEST C: HTTP SERVICE AND NAME ROUTING\nC1 single observation\n', '')):
                self.assertEqual(mod._filtered_compare(['--compare', *map(str, paths)]), 0)

if __name__=='__main__':
    unittest.main()
