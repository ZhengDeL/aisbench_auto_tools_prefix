"""Regression coverage for independent TTFT / TPOT tolerance and the legacy shared option."""
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import aisbench_configuration as cfg
import aisbench_perf_matrix as matrix


class SplitToleranceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.root = Path(__file__).resolve().parents[2]
        self.base = dict(name='test', input_len=256, output_len=16, min_concurrency=1,
                         max_concurrency=10, ttft_limit=13, tpot_limit=30, wait_seconds=0)

    def plan(self, environment=None, **values):
        env = cfg.effective_environment(environment or {}, self.root)
        config = self.directory / "test.env"
        scene = dict(name="a", input_len=256, output_len=16, concurrency=[2, "max"],
                     ttft_limit=13, tpot_limit=30, peak_min_cc=1, peak_max_cc=4)
        scene.update(values)
        config.write_text("SCENARIOS_JSON=$(cat <<'JSON'\n" + json.dumps([scene]) + "\nJSON\n)\n")
        plan = cfg.build_plan(env, config)
        self.assertEqual((len(plan['peak']), len(plan['fixed'])), (1, 1))
        self.assertNotIn("tolerance", str(plan['fixed']))
        self.assertNotIn("tolerance", str(plan['peak'][0]['extra_args']))
        return plan['peak'][0]

    def case(self, **overrides):
        return matrix.build_case({**self.base, **overrides}, {}, 1)

    def config(self, case, mode="p90"):
        return matrix.RunnerConfig("", sys.executable, "", *cfg.PEAK_SLA_COLUMNS[mode],
                                   10, {}, [], str(self.directory), [case])

    def cli(self, *tokens, defaults=None, cases=None):
        path = self.directory / 'cases.py'
        defaults = {**self.base, **(defaults or {})}
        path.write_text("DEFAULT_CASE = " + repr(defaults) + "\nSEARCH_CASES = " + repr(cases or [{}]))
        with patch.object(sys, 'argv', ['matrix', '--config-file', str(path), *tokens]):
            args, extra = matrix.parse_args()
            return matrix.load_runner_config(args, extra)

    def pair(self, spec):
        if isinstance(spec, matrix.SearchCase):
            spec = spec.tolerances()
        return spec['ttft_tolerance'], spec['tpot_tolerance']

    def test_layer_precedence_and_explicit_zero(self):
        env = dict(PEAK_SLO_TOLERANCE='0.1', PEAK_TTFT_TOLERANCE='0.02', PEAK_TPOT_TOLERANCE='0.03')
        for options, expected in [
            ({}, (.02, .03)),
            (dict(peak_slo_tolerance=.04), (.04, .04)),
            (dict(peak_slo_tolerance=0, peak_ttft_tolerance=.07), (.07, 0)),
            (dict(peak_tpot_tolerance=0), (.02, 0)),
            (dict(peak_ttft_tolerance=.09, peak_tpot_tolerance=.08), (.09, .08)),
        ]:
            with self.subTest(options=options):
                self.assertEqual(self.pair(self.plan(env, **options)), expected)
        self.assertEqual(self.pair(self.plan()), (0, 0))
        self.assertEqual(self.pair(self.plan({'PEAK_TTFT_TOLERANCE': '.03'})), (.03, 0))
        self.assertEqual(self.pair(self.plan({'PEAK_TPOT_TOLERANCE': '.04'})), (0, .04))
        self.assertEqual(self.pair(self.plan({'PEAK_SLO_TOLERANCE': '.02'})), (.02, .02))
        self.assertEqual(self.pair(self.plan({**env, 'PEAK_TTFT_TOLERANCE': ''})), (.1, .03))

    def test_invalid_values(self):
        for key in ('ttft', 'tpot'):
            name = 'peak_' + key + '_tolerance'
            for bad in (-.001, 1.001, True, 'NaN', 'infinity', '5%', 'x'):
                with self.subTest(key=key, bad=bad):
                    with self.assertRaises(ValueError):
                        self.plan({name.upper(): str(bad)})
                    with self.assertRaises(ValueError):
                        self.plan(**{name: bad})
                    with self.assertRaises(ValueError):
                        self.case(**{name: bad})
            with self.assertRaises(ValueError):
                self.plan(**{name: None})
            with self.assertRaises(ValueError):
                self.cli('--' + key + '-tolerance', 'nan')
            with self.assertRaises(ValueError):
                self.plan(**{key + '_limit': 1.7e308, name: 1})
        self.assertEqual(self.pair(self.plan(peak_ttft_tolerance=1, peak_tpot_tolerance=0)), (1, 0))

    def test_matrix_cli_combined_and_no_native_leakage(self):
        conf = self.cli('--slo-tolerance=.08', '--ttft-tolerance', '0', '--tpot-tolerance=.03')
        case = conf.cases[0]
        self.assertEqual(self.pair(case), (0, .03))
        argv = matrix.build_run_command(conf, case, 1, 4)
        options = [s.split('=', 1)[0] for s in argv[2:] if s.startswith('--')]
        self.assertFalse(any('tolerance' in s for s in options), options)
        for option in ('--ttft-tolerance', '--tpot_tolerance=.3', '--peak_ttft_tolerance', '--slo-tolerance'):
            with self.assertRaises(ValueError):
                matrix.validate_aisbench_arguments([option])

    def test_matrix_cli_cases_and_legacy_override(self):
        defaults = dict(slo_tolerance=.06, ttft_tolerance=.02)
        rows = [dict(name='first', peak_slo_tolerance=.03), dict(name='second', peak_tpot_tolerance=.04)]
        conf = self.cli('--cases-json', json.dumps(rows), defaults=defaults)
        self.assertEqual([self.pair(s) for s in conf.cases], [(.03, .03), (.02, .04)])
        conf = self.cli('--ttft-tolerance=.07', defaults=defaults, cases=rows)
        self.assertEqual([self.pair(s) for s in conf.cases], [(.07, .03), (.07, .04)])
        conf = self.cli('--slo-tolerance=0', defaults=defaults, cases=rows)
        self.assertEqual([self.pair(s) for s in conf.cases], [(0, 0), (0, 0)])
        self.assertEqual(self.pair(self.cli('--case-name', 'custom', defaults=defaults, cases=rows).cases[0]),
                         (.03, .03))

    def test_all_metrics_strict_tolerated_and_exceeded(self):
        for mode, columns in cfg.PEAK_SLA_COLUMNS.items():
            for ttft, tpot, upper_f, upper_p in [(0, .02, 13000, 30.6), (.02, 0, 13260, 30),
                                                  (.02, .03, 13260, 30.9), (.1, .05, 14300, 31.5)]:
                case = self.case(ttft_tolerance=ttft, tpot_tolerance=tpot, slo_tolerance=.25)
                conf = self.config(case, mode)
                for f in (12999, 13000, upper_f, upper_f + .1):
                    for p in (29.9, 30, upper_p, upper_p + .1):
                        raw = dict(zip(columns, (f, p)))
                        passed, reason, metrics = matrix.resolve_threshold_reason(case, raw, *columns)
                        self.assertEqual(passed, f <= upper_f and p <= upper_p, (mode, f, p, reason))
                        self.assertEqual(metrics, raw)
                        result = SimpleNamespace(state='PASS' if passed else 'SLO_FAIL', metrics=metrics, scopes=[])
                        policy = matrix.slo_metadata(case, result, conf)
                        self.assertEqual(policy['strict_slo_passed'], f <= 13000 and p <= 30)
                        self.assertEqual(self.pair(policy), (ttft, tpot))
                        self.assertEqual(policy['effective_limits'], dict(ttft_limit=upper_f/1000, tpot_limit=upper_p))
                        if passed and not policy['strict_slo_passed']:
                            self.assertIn('容差通过', reason)

    def test_exact_millisecond_limit_with_fractional_seconds(self):
        for mode, columns in cfg.PEAK_SLA_COLUMNS.items():
            for base, rate, exact_ms in [(5.04, .02, 5140.8), (5.1408, 0, 5140.8),
                                         (.11, .02, 112.2), (.1122, 0, 112.2)]:
                case = self.case(ttft_limit=base, ttft_tolerance=rate, tpot_tolerance=0)
                conf = self.config(case, mode)
                runner = matrix.PeakSearcher(case, conf, self.directory, logging.getLogger('limit'))
                for delta in (-.1, 0, .1):
                    row = dict(zip(columns, (exact_ms + delta, 30)))
                    passed, _, metrics = matrix.resolve_threshold_reason(case, row, *columns)
                    self.assertEqual(passed, delta <= 0, (mode, base, rate, delta))
                    if not delta:
                        result = SimpleNamespace(state='PASS', metrics=metrics, scopes=[])
                        self.assertEqual(runner.sla_pressure(result), (1, 1))
                        self.assertEqual(matrix.slo_metadata(case, result, conf)['strict_slo_passed'], rate == 0)

    def test_disabled_and_invalid_measurement(self):
        cols = cfg.PEAK_SLA_COLUMNS['avg']
        for a, b, f, p in [(0, 30, 50000, 30.6), (13, 0, 13260, 200)]:
            case = self.case(ttft_limit=a, tpot_limit=b, ttft_tolerance=.02, tpot_tolerance=.02)
            self.assertTrue(matrix.resolve_threshold_reason(case, dict(zip(cols, (f, p))), *cols)[0])
            for invalid in ({}, {cols[0]: 1}, dict(zip(cols, (float('nan'), 1))), dict(zip(cols, (1, -1)))):
                self.assertFalse(matrix.resolve_threshold_reason(case, invalid, *cols)[0])

    def test_pressure_and_strict_metadata_use_distinct_thresholds(self):
        case = self.case(ttft_tolerance=.02, tpot_tolerance=.03)
        conf = self.config(case)
        peak = matrix.PeakSearcher(case, conf, self.directory, logging.getLogger('tolerance'))
        raw = {'TTFT P90': 13260, 'TPOT SLO_P90': 30.9}
        result = SimpleNamespace(state='PASS', metrics=raw, scopes=[dict(phase='main', raw_row=raw)])
        self.assertEqual(peak.sla_pressure(result), (1, 1))
        self.assertIs(matrix.slo_metadata(case, result, conf)['strict_slo_passed'], False)
        self.assertEqual(self.pair(peak.summary()), (.02, .03))
        self.assertEqual(self.pair(peak.summary()['settings']), (.02, .03))

    def test_peak_boundary_depends_on_which_metric_is_relaxed(self):
        for mode, cols in cfg.PEAK_SLA_COLUMNS.items():
            for a, b, highest in [(0, 0, 5), (.2, 0, 5), (0, .2, 5), (.2, .2, 6)]:
                case = self.case(confirm_runs=0, ttft_tolerance=a, tpot_tolerance=b, wait_seconds=0)
                runner = matrix.PeakSearcher(case, self.config(case, mode), self.directory, logging.getLogger('test'))
                def evaluate(sequence_id, concurrency, **options):
                    row = dict(zip(cols, (2600 * concurrency, 6 * concurrency)))
                    ok, why, _ = matrix.resolve_threshold_reason(case, row, *cols)
                    return matrix.EvaluationResult(sequence_id, concurrency, 100, ok, why, 0, row, row, [],
                                                   '', '', '', '', '', '', trial_id=str(sequence_id),
                                                   state='PASS' if ok else 'SLO_FAIL')
                with patch.object(matrix, 'run_single_evaluation', evaluate):
                    best, history = runner.search()
                self.assertEqual(best.concurrency, highest)
                self.assertEqual(runner.summary()['observed_failure'], highest + 1)
                self.assertEqual(len(history), len(set(r.concurrency for r in history)))
                self.assertEqual(runner.summary()['strict_slo_passed'], highest == 5)


if __name__ == '__main__':
    unittest.main()
