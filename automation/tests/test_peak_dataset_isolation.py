"""Exercise peak dataset isolation through the private native child process."""

import json
import logging
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "automation/core"))
import aisbench_execution as execution
import aisbench_perf_matrix as matrix


NATIVE = '''
import argparse
import ast
import json
from pathlib import Path
import subprocess
from config import DATASET_PATH, WORK_PATH

args = argparse.ArgumentParser()
for name in ('input_len', 'output_len', 'data_num', 'concurrency', 'request_rate', 'repeat', 'dataset', 'dataset_type',
             'seed', 'repeat_rate', 'length_mean', 'length_std'):
    args.add_argument('--' + name)
args = args.parse_args()
profile = Path(DATASET_PATH)
path = profile / 'normal.jsonl'
if args.dataset and args.dataset != 'none':
    path = Path(args.dataset)
elif args.dataset_type == 'prefix_cache':
    # The native zero-prefix rows are a pure function of seed and row count.
    path = profile / 'zero-prefix.jsonl'
    count = int(args.data_num)
    rows = [dict(question='seed%d-n%d-row%06d-' % (int(args.seed or 1), count, index) + 'x' * int(args.input_len),
                 answer='none') for index in range(count)]
    path.write_text(''.join(json.dumps(row) + chr(10) for row in rows), encoding='utf-8')
elif not path.exists():
    count = int(args.data_num)
    rows = [dict(question='x' * int(args.input_len), answer='none') for _ in range(count)]
    path.write_text(''.join(json.dumps(row) + chr(10) for row in rows), encoding='utf-8')
    with Path('generator_receipt').open('w') as receipt:
        receipt.write(str(path))
dataset = Path(WORK_PATH) / 'ais_bench/datasets/gsm8k/test.jsonl'
dataset.parent.mkdir(parents=True, exist_ok=True)
dataset.unlink(missing_ok=True)
dataset.symlink_to(path)
Path('temp_api.py').write_text('models = [dict(generation_kwargs=dict(temperature=0))]')

def fake_benchmark(command, cwd, stdout_log, stderr_log, **kwargs):
    # Read the dataset and API file through the same paths the client uses.
    contents = dataset.read_text()
    tree = ast.parse(Path('temp_api.py').read_text())
    salts = [ast.literal_eval(node.value) for node in ast.walk(tree)
             if isinstance(node, ast.keyword) and node.arg == 'cache_salt']
    Path(stdout_log).parent.joinpath('observed.json').write_text(
        json.dumps(dict(path=str(dataset.resolve()), contents=contents, salts=salts)), encoding='utf-8')
    Path(stdout_log).write_text('Success Requests: ' + str(len(contents.splitlines())) + chr(10) +
                               'Failed Requests: 0' + chr(10), encoding='utf-8')
    Path(stderr_log).touch()
    return 0, False

# The parent and child use different module objects. Exercise the real
# interception and evidence path while replacing only the model client.
subprocess.run.__globals__['stream_process'] = fake_benchmark
for _ in range(int(args.repeat or 1)):
    subprocess.run('ais_bench --mode perf', shell=True, check=True)
'''

SAVE_FILE = '''
from pathlib import Path

def get_data(path, request_rate, npu, repeat_rate):
    text = Path(path).read_text()
    count = int(text.split('Success Requests: ')[1].splitlines()[0])
    return {
        'current_time': '20261215_123000', 'input_len': 256, 'output_len': 16, 'total_req': count,
        'max_cc': count / 4, 'cc': count / 4, 'rr': request_rate, 'repeat_rate': repeat_rate,
        'TTFT avg': 42.0, 'TTFT P90': 44.0, 'TPOT avg': 10.0, 'TPOT SLO_P90': 12.0,
        'E2E_time': 4.0, 'output_throughput': 16.0, 'single_output_throughput': 16.0,
        'E2E_throughput': 272.0, 'single_E2E_throughput': 272.0,
        'qps': 1.0, 'qpm': 60.0, 'input_token_throughput': 256.0, 'prefill_token_throughput': 256.0,
    }, ''
'''


class PeakDatasetIsolationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.work = self.root / "work"
        self.native = self.root / "native"
        self.native.mkdir()
        self.script = self.native / "aisbench_test.py"
        self.script.write_text(NATIVE, encoding="utf-8")
        (self.native / "save_file.py").write_text(SAVE_FILE, encoding="utf-8")
        (self.native / "config.py").write_text(
            f"DATASET_PATH = {str(self.root / 'dataset_cache')!r}\n"
            f"WORK_PATH = {str(self.work)!r}\n",
            encoding="utf-8",
        )

    def report(self, run):
        return json.loads((self.root / run / "evaluation.json").read_text(encoding="utf-8"))

    def observed(self, scope):
        return json.loads(Path(scope["artifact_dir"]).parent.joinpath("observed.json").read_text(encoding="utf-8"))

    def execute(self, name, *extra, isolate=False):
        return execution.execute_native(
            self.native, self.root / name, ["--input_len", "256", "--data_num", "4", *extra],
            echo=False, isolate_generated_normal=isolate,
        )

    def questions(self, scope):
        return [json.loads(line)["question"] for line in self.observed(scope)["contents"].splitlines()]

    def search(self, name, **overrides):
        case = matrix.build_case(dict(
            name=name, input_len=256, output_len=16, min_concurrency=100,
            max_concurrency=100, request_multiplier=4, confirm_min_requests=100, wait_seconds=0,
            **overrides), {}, 1)
        config = matrix.RunnerConfig(sys.executable, "", "", "TTFT avg", "TPOT avg",
                                     100, {}, [], "", [case])
        searcher = matrix.PeakSearcher(case, config, self.root, logging.getLogger(__name__))
        with patch.object(matrix, "BASE_DIR", self.native), patch.object(matrix, "AISBENCH_TEST_SCRIPT", self.script):
            best, rounds = searcher.search()
        return searcher, rounds

    def test_exploration_and_two_confirmations_use_private_files_and_distinct_salts(self):
        self.assertEqual(self.execute("fixed")["state"], "PASS")
        case = matrix.build_case(dict(
            name="normal_peak", input_len=256, output_len=16, min_concurrency=100,
            max_concurrency=100, request_multiplier=4, confirm_min_requests=100, wait_seconds=0,
        ), {}, 1)
        config = matrix.RunnerConfig(sys.executable, "", "", "TTFT avg", "TPOT avg",
                                     100, {}, [], "", [case])
        searcher = matrix.PeakSearcher(case, config, self.root, logging.getLogger(__name__))
        with patch.object(matrix, "BASE_DIR", self.native), patch.object(matrix, "AISBENCH_TEST_SCRIPT", self.script):
            best, rounds = searcher.search()
        self.assertEqual(searcher.termination, "capped")
        self.assertEqual(best.concurrency, 100)
        self.assertEqual([row.profile for row in rounds], ["explore", "confirm", "confirm"])
        paths = set()
        salts = set()
        for index, row in enumerate(rounds, start=1):
            directory = f"run_{index:03d}_cc_100_{row.profile}"
            report = self.report(directory)
            scope = report["main_scopes"][0]
            observed = self.observed(scope)
            receipt = self.root / directory / "native_runtime/generator_receipt"
            self.assertEqual(report["state"], "PASS")
            self.assertEqual(scope["success_requests"], 400)
            self.assertEqual(Path(observed["path"]).parent, self.root / directory / "generated_dataset")
            self.assertEqual(receipt.read_text(encoding="utf-8"), observed["path"])
            self.assertEqual(scope["dataset_source_file"], observed["path"])
            self.assertEqual(scope["peak_cache_isolation"]["dataset_sha256"], execution.file_digest(scope["dataset_file"]))
            self.assertEqual(observed["salts"], [scope["peak_cache_isolation"]["cache_salt"]])
            paths.add(observed["path"])
            salts.update(observed["salts"])
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(salts), 3)

    def test_zero_prefix_confirmation_rounds_use_fresh_seeds_and_private_datasets(self):
        searcher, rounds = self.search("zero_prefix", dataset_type="prefix_cache", repeat_rate="0")
        self.assertEqual(searcher.termination, "capped")
        self.assertEqual([row.profile for row in rounds], ["explore", "confirm", "confirm"])
        self.assertEqual({row.num_prompts for row in rounds}, {400})
        seeds, salts, seen = set(), set(), set()
        for row in rounds:
            report = self.report(Path(row.run_dir).name)
            scope = report["main_scopes"][0]
            self.assertEqual(report["state"], "PASS")
            self.assertIn("generated_zero_prefix_seed", report)
            seed_info = report["generated_zero_prefix_seed"]
            self.assertEqual(row.command[row.command.index("--seed") + 1], str(seed_info["effective"]))
            seeds.add(seed_info["effective"])
            observed = self.observed(scope)
            self.assertEqual(Path(observed["path"]).parent, Path(row.run_dir) / "generated_dataset")
            self.assertEqual(observed["salts"], [scope["peak_cache_isolation"]["cache_salt"]])
            salts.update(observed["salts"])
            questions = self.questions(scope)
            self.assertEqual(len(questions), 400)
            self.assertEqual(set(questions) & seen, set())
            seen.update(questions)
        self.assertEqual(len(seeds), 3)
        self.assertEqual(len(salts), 3)

    def test_variable_length_zero_prefix_confirmation_keeps_its_seed(self):
        _, rounds = self.search("zero_prefix_variable", dataset_type="prefix_cache", repeat_rate="0",
                                forward_args=["--length_mean", "256", "--length_std", "0"])
        self.assertEqual([row.profile for row in rounds], ["explore", "confirm", "confirm"])
        contents = []
        for row in rounds:
            report = self.report(Path(row.run_dir).name)
            scope = report["main_scopes"][0]
            self.assertEqual(report["state"], "PASS")
            self.assertNotIn("generated_zero_prefix_seed", report)
            self.assertNotIn("--seed", row.command)
            self.assertEqual(report["dataset_profile"]["native_cache_reuse"], "unchanged_within_profile")
            self.assertNotIn("peak_cache_isolation", scope)
            contents.append(self.observed(scope)["contents"])
        self.assertEqual(contents[0], contents[1])
        self.assertEqual(contents[1], contents[2])

    def test_repeated_scopes_in_a_trial_also_get_different_salts(self):
        result = self.execute("repeat", "--repeat", "2", isolate=True)
        self.assertEqual(result["state"], "PASS", result["reason"])
        first, second = [self.observed(scope) for scope in result["main_scopes"]]
        self.assertEqual(first["contents"], second["contents"])
        self.assertNotEqual(first["salts"], second["salts"])

    def test_fixed_prefix_and_explicit_dataset_keep_their_existing_paths(self):
        first = self.observed(self.execute("fixed1")["main_scopes"][0])
        second = self.observed(self.execute("fixed2")["main_scopes"][0])
        self.assertEqual(first, second)
        self.assertEqual(second["salts"], [])
        prefix = self.execute("prefix", "--dataset_type", "prefix_cache", isolate=True)
        self.assertTrue(prefix["dataset_profile"]["cache_applied"])
        self.assertEqual(self.observed(prefix["main_scopes"][0])["salts"], [])
        explicit = self.execute("explicit", "--dataset", first["path"], isolate=True)
        self.assertEqual(explicit["dataset_profile"]["mode"], "external_dataset")
        self.assertEqual(self.observed(explicit["main_scopes"][0]), first)

    def test_wrong_row_count_stops_before_the_client_is_invoked(self):
        self.script.write_text(NATIVE.replace("range(count)", "range(count - 1)"), encoding="utf-8")
        result = self.execute("incomplete", isolate=True)
        self.assertEqual(result["state"], "ERROR")
        self.assertIn("incomplete", result["reason"])
        self.assertFalse((self.root / "incomplete/scope_001/observed.json").exists())


if __name__ == "__main__":
    unittest.main()
