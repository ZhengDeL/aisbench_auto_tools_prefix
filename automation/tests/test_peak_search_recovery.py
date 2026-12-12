"""Deterministic regressions for peak-search recovery and fresh proof."""

import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import aisbench_configuration as configuration
import aisbench_perf_matrix as matrix
import aisbench_worker as worker


class PeakSearchRecoveryTests(unittest.TestCase):
    def search(self, actual_limit, *, confirm_min_requests=100, noisy_116=False,
               exploratory_limit=117, search_range=(80, 150), initial_probe=None,
               max_trials=40, confirm_overrides=None, sample_metrics=None, hard_cap=True,
               floor_concurrency=1, ttft_limit=13, tpot_limit=30, slo_tolerance=0,
               confirm_runs=3):
        options = {
            "name": "peak_recovery",
            "input_len": 65536,
            "output_len": 600,
            "min_concurrency": search_range[0],
            "max_concurrency": search_range[1],
            "floor_concurrency": floor_concurrency,
            "request_multiplier": 4,
            "ttft_limit": ttft_limit,
            "tpot_limit": tpot_limit,
            "slo_tolerance": slo_tolerance,
            "wait_seconds": 0,
            "confirm_min_requests": confirm_min_requests,
            "max_trials": max_trials,
        }
        if confirm_runs is not None:
            options["confirm_runs"] = confirm_runs
        case = matrix.build_case(options, {}, 1)
        config = matrix.RunnerConfig(
            "", "", "", "TTFT P90", "TPOT P90", search_range[1] if hard_cap else 0,
            {}, [], "", [case]
        )
        logger = logging.Logger("peak-search-recovery")
        logger.addHandler(logging.NullHandler())
        calls = []
        overrides = {cc: iter(outcomes) for cc, outcomes in (confirm_overrides or {}).items()}

        def evaluate(concurrency, profile, sequence_id, **_):
            calls.append((concurrency, profile))
            if profile == "explore":
                passed = concurrency <= exploratory_limit
            else:
                passed = concurrency <= actual_limit
                if concurrency in overrides:
                    passed = next(overrides[concurrency], passed)
                elif (noisy_116 and concurrency == 116
                        and calls.count((116, "confirm")) == 2):
                    passed = True
            state = "PASS" if passed else "SLO_FAIL"
            metrics = sample_metrics(concurrency, profile, passed) if sample_metrics else {}
            num_prompts = concurrency * case.request_multiplier
            if profile == "confirm":
                num_prompts = max(num_prompts, case.confirm_min_requests)
            return matrix.EvaluationResult(
                sequence_id, concurrency, num_prompts, passed, state,
                0, metrics, metrics, [], "", "", "", "", "", "",
                state=state, profile=profile, trial_id=f"trial-{sequence_id}",
                selected_scope_id="scope_001",
            )

        with tempfile.TemporaryDirectory() as directory:
            engine = matrix.PeakSearcher(case, config, Path(directory), logger)
            with patch.object(matrix, "run_single_evaluation", side_effect=evaluate):
                if initial_probe is not None:
                    engine.evaluate(initial_probe)
                best, history = engine.search()
        return best, engine, history, calls

    def assert_fresh_proof(self, engine, concurrency, states):
        trials = engine.confirmation_trials[concurrency]
        self.assertEqual([trial.state for trial in trials], states)
        self.assertTrue(all(trial.profile == "confirm" for trial in trials))
        self.assertEqual(len({trial.trial_id for trial in trials}), len(states))
        self.assertEqual(len({trial.sequence_id for trial in trials}), len(states))
        return trials

    def test_default_and_explicit_confirmation_count_each_independent_boundary_trial(self):
        for configured, required in ((None, 2), (3, 3)):
            with self.subTest(confirm_runs=configured):
                best, engine, history, calls = self.search(117, confirm_runs=configured)

                self.assertEqual((best.concurrency, engine.termination), (117, "boundary_confirmed"))
                self.assertEqual(calls[-2 * required:],
                                 [(117, "confirm")] * required + [(118, "confirm")] * required)
                self.assertEqual(len(history), 6 + 2 * required)
                self.assert_fresh_proof(engine, 117, ["PASS"] * required)
                self.assert_fresh_proof(engine, 118, ["SLO_FAIL"] * required)
                self.assertEqual(engine.summary()["settings"]["confirm_runs"], required)

    def test_default_and_explicit_confirmation_keep_mixed_upper_point_unstable(self):
        for configured, required in ((None, 2), (3, 3)):
            with self.subTest(confirm_runs=configured):
                best, engine, history, _ = self.search(
                    115, noisy_116=True, confirm_runs=configured
                )

                self.assertEqual((best.concurrency, engine.termination), (115, "unstable"))
                self.assertEqual(len(history), 9 + required)
                self.assertEqual(engine.confirmed_fail, {})
                self.assert_fresh_proof(engine, 115, ["PASS"] * required)
                self.assert_fresh_proof(engine, 116, ["SLO_FAIL", "PASS"])
                self.assertFalse(engine.confirmation_attempts[-1]["complete"])
                self.assertEqual(engine.confirmation_attempts[-1]["required_runs"], required)

    def test_confirmation_count_flows_from_environment_and_scenario(self):
        release_root = Path(__file__).resolve().parents[2]
        scenes = [
            {"name": "inherits", "concurrency": ["max"]},
            {"name": "explicit_three", "concurrency": ["max"], "peak_confirm_runs": 3},
        ]
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "benchmark.env"
            config_path.write_text(
                "SCENARIOS_JSON=$(cat <<'JSON'\n" + json.dumps(scenes) + "\nJSON\n)\n",
                encoding="utf-8",
            )
            environments = (
                ({}, [2, 3]),
                ({"PEAK_CONFIRM_RUNS": "3"}, [3, 3]),
                ({"PEAK_CONFIRM_RUNS": "4"}, [4, 3]),
            )
            for environment, expected in environments:
                with self.subTest(environment=environment):
                    effective = configuration.effective_environment(environment, release_root)
                    plan = configuration.build_plan(effective, config_path)
                    self.assertEqual([int(case["peak_confirm_runs"]) for case in plan["peak"]], expected)
                    for scene, required in zip(plan["peak"], expected):
                        task = Mock(values=effective, run_id="confirm-config", index=0, output=Path(directory))
                        task.run_container.return_value = 1
                        worker.Worker.peak(task, scene)
                        argv = task.run_container.call_args.args[0]
                        self.assertEqual(argv.count("--confirm-runs"), 1)
                        self.assertEqual(argv[argv.index("--confirm-runs") + 1], str(required))

    def test_standalone_cli_inherits_two_or_accepts_explicit_three(self):
        for options, required in (([], 2), (["--confirm-runs", "3"], 3)):
            with self.subTest(options=options):
                with patch.object(sys, "argv", ["aisbench_perf_matrix.py", *options]):
                    args, forwarded = matrix.parse_args()
                config = matrix.load_runner_config(args, forwarded)
                self.assertTrue(config.cases)
                self.assertTrue(all(case.confirm_runs == required for case in config.cases))

    def test_compatible_recovery_anchor_skips_halving_without_certifying_noisy_bound(self):
        best, engine, history, calls = self.search(115, noisy_116=True)

        self.assertEqual([cc for cc, _ in calls],
                         [115, 133, 124, 119, 117, 118, 117, 116, 115, 115, 115, 116])
        self.assertEqual(sum(trial.num_prompts for trial in history), 5680)
        self.assertEqual((best.concurrency, engine.termination), (115, "unstable"))
        self.assertEqual(engine.unstable_points, {116})
        self.assertEqual(engine.confirmed_fail, {})

        trials = self.assert_fresh_proof(engine, 115, ["PASS"] * 3)
        self.assertEqual(trials, history[8:11])
        self.assertNotIn(history[0], trials)
        self.assertIs(best, trials[-1])
        self.assert_fresh_proof(engine, 116, ["SLO_FAIL", "PASS"])

    def test_more_distant_anchor_gets_one_fresh_probe_without_confirmation_credit(self):
        best, engine, history, calls = self.search(
            153, exploratory_limit=156, search_range=(156, 157), initial_probe=150
        )

        self.assertEqual(calls[:6],
                         [(150, "explore"), (156, "explore"), (157, "explore"),
                          (156, "confirm"), (155, "confirm"), (150, "confirm")])
        self.assertEqual(calls.count((150, "confirm")), 1)
        self.assertNotIn(150, engine.confirmation_trials)
        self.assertNotIn((77, "confirm"), calls)
        self.assertEqual((best.concurrency, engine.termination), (153, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 153, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 154, ["SLO_FAIL"] * 3)
        self.assertEqual(len(history), len(calls))

    def test_higher_confirmation_request_floor_skips_incompatible_anchor(self):
        best, engine, history, calls = self.search(
            115, confirm_min_requests=500, noisy_116=True
        )

        self.assertEqual(calls[6:10],
                         [(117, "confirm"), (116, "confirm"), (58, "confirm"), (87, "confirm")])
        self.assertEqual(len(history), 19)
        self.assertEqual(sum(trial.num_prompts for trial in history), 9404)
        self.assertEqual((best.concurrency, engine.termination), (115, "unstable"))
        self.assertEqual(history[0].num_prompts, 460)
        self.assertEqual(history[8].num_prompts, 500)
        self.assert_fresh_proof(engine, 115, ["PASS"] * 3)

    def test_reversed_failure_resumes_near_confirmed_pass_and_observed_upper_failure(self):
        best, engine, history, calls = self.search(120)

        self.assertEqual(calls[:10],
                         [(115, "explore"), (133, "explore"), (124, "explore"),
                          (119, "explore"), (117, "explore"), (118, "explore"),
                          (117, "confirm"), (117, "confirm"), (117, "confirm"),
                          (118, "confirm")])
        # A passing check of 118 invalidates the exploratory failure at 118.
        # Continue above this new passing point using the nearby upper observations.
        resumed_probes = calls[10:]
        self.assertEqual(resumed_probes[0], (119, "confirm"))
        self.assertTrue(all(profile == "confirm" and 118 <= cc <= 124
                            for cc, profile in resumed_probes))
        self.assertLessEqual(len(history), 20)
        self.assertEqual((best.concurrency, engine.termination), (120, "boundary_confirmed"))
        self.assertEqual(list(engine.confirmed_fail), [121])
        self.assert_fresh_proof(engine, 117, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 120, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 121, ["SLO_FAIL"] * 3)

    def test_reversed_failure_does_not_certify_below_conflicting_fresh_pass(self):
        best, engine, history, _ = self.search(
            118, confirm_overrides={119: (True,), 120: (True, True)}
        )

        self.assertEqual((best.concurrency, engine.termination), (118, "unstable"))
        self.assertEqual(list(engine.confirmed_fail), [119])
        self.assertIn(120, engine.unstable_points)
        self.assertTrue(any(trial.concurrency == 122 and trial.profile == "confirm"
                            and trial.state == "SLO_FAIL" for trial in history))
        self.assert_fresh_proof(engine, 118, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 119, ["SLO_FAIL"] * 3)
        self.assert_fresh_proof(engine, 120, ["PASS", "SLO_FAIL"])

    def test_reversed_floor_resumes_strictly_above_its_fresh_pass(self):
        best, engine, history, calls = self.search(
            5, exploratory_limit=0, search_range=(1, 16)
        )

        self.assertEqual(calls[:5],
                         [(8, "explore"), (4, "explore"), (2, "explore"),
                          (1, "explore"), (1, "confirm")])
        self.assertEqual(history[3].state, "SLO_FAIL")
        self.assertEqual(history[4].state, "PASS")
        self.assertEqual(calls[5], (2, "confirm"))
        self.assertTrue(all(cc > 1 and profile == "confirm" for cc, profile in calls[5:]))
        self.assertEqual((best.concurrency, engine.termination), (5, "boundary_confirmed"))
        self.assertEqual(list(engine.confirmed_fail), [6])
        self.assert_fresh_proof(engine, 1, ["PASS"])
        self.assert_fresh_proof(engine, 5, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 6, ["SLO_FAIL"] * 3)

    def test_reversed_floor_can_reach_distant_boundary_within_trial_budget(self):
        for limit, outcome in ((100, "boundary_confirmed"), (150, "capped")):
            with self.subTest(limit=limit):
                best, engine, history, calls = self.search(limit, exploratory_limit=0, max_trials=34)

                first_fresh = calls.index((1, "confirm"))
                self.assertEqual(calls[first_fresh + 1], (40, "confirm"))
                self.assertTrue(all(cc > 1 and profile == "confirm"
                                    for cc, profile in calls[first_fresh + 1:]))
                self.assertLessEqual(len(history), 34)
                self.assertEqual(engine.termination, outcome)
                self.assertEqual(best.concurrency, limit)
                self.assert_fresh_proof(engine, limit, ["PASS"] * 3)
                if outcome == "boundary_confirmed":
                    self.assertEqual(list(engine.confirmed_fail), [limit + 1])
                    self.assert_fresh_proof(engine, limit + 1, ["SLO_FAIL"] * 3)
                else:
                    self.assertEqual(engine.confirmed_fail, {})

    def test_near_sla_probe_reduces_rounds_and_keeps_noisy_boundary_unstable(self):
        def metrics(cc, profile, passed):
            if profile == "explore":
                pressure = 1 + (cc - 117.5) * (0.002 if passed else 0.034)
            else:
                pressure = 0.98 if passed else 1.02
            return {"TTFT P90": str(13000 * pressure), "TPOT P90": "19"}

        best, engine, history, calls = self.search(115, noisy_116=True, sample_metrics=metrics)

        self.assertEqual([cc for cc, _ in calls],
                         [115, 119, 117, 118, 117, 116, 115, 115, 115, 116])
        self.assertEqual(sum(trial.num_prompts for trial in history), 4652)
        self.assertEqual((best.concurrency, engine.termination), (115, "unstable"))
        self.assertEqual(engine.confirmed_fail, {})
        self.assertEqual(self.assert_fresh_proof(engine, 115, ["PASS"] * 3), history[6:9])
        self.assert_fresh_proof(engine, 116, ["SLO_FAIL", "PASS"])

    def test_one_sided_probe_consumes_its_hint_even_when_next_point_passes(self):
        def metrics(cc, profile, passed):
            pressure = 0.98 if cc <= 130 else 1.10
            return {"TTFT P90": str(13000 * pressure), "TPOT P90": "19"}

        best, engine, _, calls = self.search(130, exploratory_limit=130, sample_metrics=metrics)

        self.assertEqual(calls[:3], [(115, "explore"), (119, "explore"), (135, "explore")])
        self.assertEqual((best.concurrency, engine.termination), (130, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 130, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 131, ["SLO_FAIL"] * 3)

    def test_bracket_interpolates_earliest_metric_crossing(self):
        def metrics(cc, profile, passed):
            ttft = 13000 * (0.65 + (cc - 115) * 0.022)
            tpot = 30 * (1 + (cc - 119.5) / 45)
            return {"TTFT P90": str(ttft), "TPOT P90": str(tpot)}

        best, engine, _, calls = self.search(119, exploratory_limit=119, sample_metrics=metrics)

        self.assertEqual(calls[:3], [(115, "explore"), (133, "explore"), (120, "explore")])
        self.assertEqual((best.concurrency, engine.termination), (119, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 119, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 120, ["SLO_FAIL"] * 3)

    def test_single_enabled_metric_uses_effective_sla_limit_for_prediction(self):
        def metrics(cc, profile, passed):
            pressure = 1 + (cc - 117.5) * 0.004
            return {"TPOT P90": str(33 * pressure)}

        best, engine, _, calls = self.search(
            117, sample_metrics=metrics, ttft_limit=0, slo_tolerance=0.10
        )

        self.assertEqual(calls[:3], [(115, "explore"), (119, "explore"), (117, "explore")])
        self.assertEqual((best.concurrency, engine.termination), (117, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 117, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 118, ["SLO_FAIL"] * 3)

    def test_adaptive_exploration_preserves_bisection_depth_for_all_integer_boundaries(self):
        for limit in range(79, 151):
            with self.subTest(limit=limit):
                def metrics(cc, profile, passed):
                    distance = cc - limit - 0.5
                    pressure = 1 + distance * (0.002 if passed else 0.018)
                    return {"TTFT P90": str(13000 * pressure), "TPOT P90": "19"}

                best, engine, _, calls = self.search(
                    limit, exploratory_limit=limit, sample_metrics=metrics, floor_concurrency=80
                )

                self.assertLessEqual(sum(profile == "explore" for _, profile in calls), 7)
                if limit == 79:
                    self.assertIsNone(best)
                    self.assertEqual(engine.termination, "no_pass")
                    self.assert_fresh_proof(engine, 80, ["SLO_FAIL"] * 3)
                    continue
                expected = "capped" if limit == 150 else "boundary_confirmed"
                self.assertEqual((best.concurrency, engine.termination), (limit, expected))
                self.assert_fresh_proof(engine, limit, ["PASS"] * 3)
                if limit != 150:
                    self.assertEqual(list(engine.confirmed_fail), [limit + 1])
                    self.assert_fresh_proof(engine, limit + 1, ["SLO_FAIL"] * 3)

    def test_missing_configured_percentile_keeps_midpoint_selection(self):
        def metrics(cc, profile, passed):
            pressure = 0.99 if passed else 1.24
            return {"TTFT avg": str(13000 * pressure), "TPOT P90": "unavailable"}

        best, engine, _, calls = self.search(117, sample_metrics=metrics)

        self.assertEqual([cc for cc, profile in calls if profile == "explore"],
                         [115, 133, 124, 119, 117, 118])
        self.assertEqual((best.concurrency, engine.termination), (117, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 117, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 118, ["SLO_FAIL"] * 3)

    def test_high_first_failure_checks_soft_floor_before_searching_below_it(self):
        def metrics(cc, profile, passed):
            pressure = 1 + (cc - 75.5) * 0.012
            return {"TTFT P90": str(13000 * pressure), "TPOT P90": "19"}

        best, engine, _, calls = self.search(
            75, exploratory_limit=75, sample_metrics=metrics
        )

        self.assertEqual(calls[:3], [(115, "explore"), (80, "explore"), (40, "explore")])
        self.assertEqual((best.concurrency, engine.termination), (75, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 75, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 76, ["SLO_FAIL"] * 3)

    def test_upward_expansion_checks_window_top_after_its_midpoint_passes(self):
        best, engine, _, calls = self.search(
            610, exploratory_limit=610, search_range=(200, 200), hard_cap=False
        )

        self.assertEqual(calls[:5], [(200, "explore"), (300, "explore"), (400, "explore"),
                                     (600, "explore"), (800, "explore")])
        self.assertEqual((best.concurrency, engine.termination), (610, "boundary_confirmed"))
        self.assert_fresh_proof(engine, 610, ["PASS"] * 3)
        self.assert_fresh_proof(engine, 611, ["SLO_FAIL"] * 3)


if __name__ == "__main__":
    unittest.main()
