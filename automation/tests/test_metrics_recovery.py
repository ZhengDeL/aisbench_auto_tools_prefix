"""Recovery scenarios use isolated files and processes. No Docker daemon or model."""
import csv
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'automation/core'
sys.path.insert(0, str(CORE))
import aisbench_batch_results as results
import aisbench_recovery as recovery
import aisbench_run_manager as manager
from aisbench_worker import Worker, CANONICAL_COLUMNS


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def rows(path):
    with path.open(encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream, strict=True))


def wait_until(condition):
    deadline = time.monotonic() + 15
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError('child did not reach the expected checkpoint')
        time.sleep(.05)


class TestRecovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='metrics recovery ')
        self.addCleanup(directory.cleanup)
        self.batch = Path(directory.name).resolve() / 'batch'
        self.batch.mkdir()
        self.target = self.batch / 'merged_metrics.csv'
        self.state = self.batch / 'batch_state.json'
        self.owner = dict(recovery.process_identity(os.getpid()), start_identity='0')
        self.tasks = []
        self.worker = self.create_task('alpha')

    def create_task(self, name):
        output = self.batch / 'tasks' / name
        run_id = 'run_' + name
        worker = Worker.__new__(Worker)
        worker.result = output / 'scenario_results' / run_id
        worker.result.mkdir(parents=True)
        worker.output, worker.rows, worker.scopes = output, [], []
        worker.save_rows()
        task = dict(task=name, run_id=run_id, output_label=name, service_id='', model='model',
                    host_output_dir=str(output), result_dir=str(worker.result), endpoint='http://localhost',
                    planned_scenarios=['fixed', 'peak'], state='running')
        self.tasks.append(task)
        self.save_plan()
        return worker

    def save_plan(self):
        results.atomic_json(self.state, dict(batch_id=self.batch.name, owner=self.owner, state='running',
                                             recovery_tasks=[recovery.recovery_task(t) for t in self.tasks]))

    @staticmethod
    def append(worker, status='passed'):
        source = worker.result / ('scope_' + str(len(worker.rows))) / 'metrics.csv'
        source.parent.mkdir()
        raw = dict.fromkeys(CANONICAL_COLUMNS, '2')
        raw['current_time'] = '2026-01-01 00:00:00'
        content = results.csv_bytes(list(raw), [raw])
        source.write_bytes(content)
        item = dict(path=source.name, sha256=hashlib.sha256(content).hexdigest(), size=len(content))
        results.atomic_json(source.parent / 'artifact_manifest.json', dict(files=[item]))
        scope = dict(scope_id='scope_main', source_csv=str(source), state='PASS',
                     counts=dict(total=2, success=2, failed=0, planned=2))
        worker.append_row({'name': 'fixed' if status == 'passed' else 'peak'}, raw, status, scope=scope)
        return source

    def test_legacy_stale_snapshot_and_incomplete_peak(self):
        self.append(self.worker)
        self.assertEqual(results.publish_batch(self.batch, self.batch.name, self.tasks), [])
        results.atomic_json(self.state, dict(batch_id=self.batch.name, owner=self.owner, state='running'))
        original = (self.batch / 'batch_results.json').read_bytes()
        snapshot = Path(load(self.batch / 'batch_results.json')['metrics_csv'])
        self.append(self.worker, 'peak_round')
        self.append(self.worker, 'peak_round')
        self.assertEqual(len(rows(self.target)), 1)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 3)
        data = rows(self.target)
        self.assertEqual([r['status'] for r in data], ['passed', 'peak_round', 'peak_round'])
        self.assertEqual(len(data[0]), 75)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 3)
        self.assertEqual((self.batch / 'batch_results.json').read_bytes(), original)
        self.assertEqual(len(rows(snapshot)), 1)
        self.assertEqual(load(self.state)['state'], 'running')
        self.assertEqual(load(self.batch / 'metrics_recovery.json')['csv_sha256'],
                         hashlib.sha256(self.target.read_bytes()).hexdigest())

    def test_parallel_workers_before_first_manager_publication(self):
        other = self.create_task('beta')
        self.append(other)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 1)
        self.append(self.worker)
        self.append(other, 'peak_round')
        self.assertEqual(recovery.rebuild_metrics(self.batch), 3)
        actual = self.target.read_bytes()
        self.assertEqual([r['task'] for r in rows(self.target)], ['alpha', 'beta', 'beta'])
        self.assertFalse((self.batch / 'batch_results.json').exists())
        self.assertEqual(results.publish_batch(self.batch, self.batch.name, self.tasks), [])
        self.assertEqual(actual, self.target.read_bytes())

    def test_percentiles_are_taken_from_the_selected_stage(self):
        source = self.append(self.worker)
        performance = source.parent / 'artifacts/experiment/performances/test/result.csv'
        performance.parent.mkdir(parents=True)
        statistics = ['Min', 'Max', 'Median', 'P75', 'P90', 'P99']
        header = ['Performance Parameters', 'Stage', 'N', *statistics]
        native = [{'Performance Parameters': metric, 'Stage': stage, 'N': '2',
                   **dict(zip(statistics, ['1', '6', '2', '3', '4', '5'] if stage == 'total' else ['9'] * 6))}
                  for metric in ('TTFT', 'TPOT', 'Custom') for stage in ('total', 'stable')]
        for measurement in native:
            if measurement['Performance Parameters'] in ('TTFT', 'TPOT'):
                for statistic in statistics:
                    measurement[statistic] += ' ms'
        content = results.csv_bytes(header, native)
        performance.write_bytes(content)
        manifest = source.parent / 'artifact_manifest.json'
        data = load(manifest)
        data['files'].append(dict(path=performance.relative_to(source.parent).as_posix(),
                                  sha256=hashlib.sha256(content).hexdigest(), size=len(content)))
        results.atomic_json(manifest, data)
        self.worker.scopes[0]['scope'].update(phase='main', summarizer='default_perf', measurement_stage='total')
        self.worker.save_rows()
        self.assertEqual(recovery.rebuild_metrics(self.batch), 1)
        row, = rows(self.target)
        self.assertEqual(len(row), 81)
        self.assertEqual([row['Custom ' + k] for k in statistics], ['1', '6', '2', '3', '4', '5'])
        self.assertEqual((row['TTFT P90'], row['TPOT SLO_P90']), ('2', '2'))
        self.assertEqual((row['TTFT P99'], row['TPOT Median']), ('5', '2'))

    def test_manual_mode_rejects_arguments_instead_of_starting_work(self):
        with patch.object(manager, 'supervise') as launch, patch.object(manager.signal, 'signal') as signals:
            self.assertEqual(manager.main(['run_benchmark.sh', '--rebuild-metrics']), 2)
            self.assertEqual(manager.main(['run_benchmark.sh', 'config.env', '--rebuild-metrics', 'x']), 2)
            launch.assert_not_called()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signals.assert_any_call(sig, manager._signal_request)

    def test_mid_commit_reads_only_matching_prefix_and_preserves_newer_rows(self):
        self.append(self.worker)
        index = self.worker.result / 'result_scopes.json'
        first = index.read_bytes()
        self.append(self.worker, 'peak_round')
        second = index.read_bytes()
        index.write_bytes(first)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 1)
        index.write_bytes(second)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 2)
        index.write_bytes(first)
        with self.assertRaises(ValueError):
            recovery.rebuild_metrics(self.batch)
        self.assertEqual(len(rows(self.target)), 2)

    def test_tampered_origin_and_bad_index_cannot_erase_or_invent_data(self):
        self.append(self.worker)
        self.assertEqual(recovery.rebuild_metrics(self.batch), 1)
        original = self.target.read_bytes()
        path = self.append(self.worker, 'peak_round')
        path.write_bytes(path.read_bytes() + b'\n')
        with self.assertRaises(ValueError):
            recovery.rebuild_metrics(self.batch)
        for filename in ['all_results.csv', 'result_scopes.json']:
            (self.worker.result / filename).write_bytes(b'bad')
            with self.assertRaises(ValueError):
                recovery.rebuild_metrics(self.batch)
        self.assertEqual(self.target.read_bytes(), original)

    def test_refuse_active_owner_wrong_run_and_untrusted_identity(self):
        self.append(self.worker)
        for fields in (dict(owner=recovery.process_identity(os.getpid())), dict(owner={}),
                       dict(batch_id='wrong')):
            state = load(self.state)
            results.atomic_json(self.state, dict(state, **fields))
            with self.assertRaises(ValueError):
                recovery.rebuild_metrics(self.batch)
            self.save_plan()
        with self.assertRaises(ValueError):
            recovery.rebuild_metrics(self.batch, worker_run='wrong')
        self.tasks[0]['run_id'] = '../other'
        self.save_plan()
        with self.assertRaises(ValueError):
            recovery.rebuild_metrics(self.batch)
        self.assertFalse(self.target.exists())

    def test_next_launch_repairs_only_after_safe_lease_checks(self):
        self.append(self.worker)
        locks = manager.ResourceLocks()
        locks.directory = self.batch / 'locks'
        locks.directory.mkdir()
        task = self.tasks[0]
        job = SimpleNamespace(daemon_id='daemon', metadata=dict(host_output_dir=task['host_output_dir'],
                                                                container_name='example', service_key='svc'))
        runtime = self.worker.output / '.launcher' / task['run_id'] / 'runtime.json'
        runtime.parent.mkdir(parents=True)
        lease = locks.directory / 'fixture.active.json'
        record = dict(schema_version=1, batch_id=self.batch.name, batch_path=str(self.batch),
                      daemon_id=job.daemon_id, container_name='example', image='image',
                      runtime_path=str(runtime), run_id=task['run_id'], owner=self.owner,
                      resources=locks._exclusive_resources(job), host_output_dir=task['host_output_dir'])
        results.atomic_json(lease, record)
        with self.assertRaises(manager.RunError):
            locks._check_active([job])
        self.assertTrue(lease.exists())
        self.assertFalse(self.target.exists())
        results.atomic_json(runtime, dict(container_name='example', image='image', container_id='c' * 64,
                                          run_id=task['run_id'], complete=True, worker_exit=1))
        locks._check_active([job])
        self.assertFalse(lease.exists())
        self.assertEqual(load(self.state)['state'], 'interrupted')
        self.assertIsNone(load(self.state)['exit_code'])
        self.assertEqual(len(rows(self.target)), 1)

    def test_manager_present_no_worker_publication_and_errors_nonfatal(self):
        publisher = recovery.OrphanPublisher(self.batch, self.worker.result, os.getppid())
        self.worker.publisher = publisher
        self.append(self.worker)
        publisher.refresh(final=True)
        self.assertFalse(self.target.exists())
        publisher.manager_pid = -1
        with patch.object(recovery, 'atomic_bytes', side_effect=OSError('disk full')):
            publisher.refresh(final=True)
        self.assertEqual(load(self.worker.result / 'metrics_recovery_error.json')['error'], 'OSError')
        publisher.refresh(final=True)
        self.assertEqual(len(rows(self.target)), 1)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux signals and procfs')
    def test_hangup_survives_then_manager_kill_worker_refreshes(self):
        # Start a real session leader as the supervisor. Its detached worker
        # commits another round after the parent disappears, before task exit.
        self.append(self.worker)
        child = """
import os, sys, time
from pathlib import Path
from test_metrics_recovery import TestRecovery, load, wait_until, Worker, recovery
batch = Path(sys.argv[1])
task = load(batch/'batch_state.json')['recovery_tasks'][0]
w = Worker.__new__(Worker)
w.output = Path(task['host_output_dir'])
w.result = w.output / 'scenario_results' / task['run_id']
w.rows, w.scopes = [], []
from test_metrics_recovery import rows
w.rows = rows(w.result/'all_results.csv')
w.scopes = load(w.result/'result_scopes.json')['rows']
w.publisher = recovery.OrphanPublisher(batch, w.result, os.getppid())
(batch/'ready').touch()
wait_until(lambda: os.getppid() != w.publisher.manager_pid)
w.publisher.check_parent()
wait_until(lambda: (batch/'merged_metrics.csv').exists())
TestRecovery.append(w, 'peak_round')
wait_until(lambda: len(rows(batch/'merged_metrics.csv')) == 2)
w.publisher.refresh(final=True)
(batch/'done').touch()
"""
        supervisor = """
import os, subprocess, sys, time
from pathlib import Path
from test_metrics_recovery import manager, results, recovery, load, wait_until
batch = Path(sys.argv[1])
def supervise(script, arguments):
    path = batch/'batch_state.json'
    results.atomic_json(path, dict(load(path), owner=recovery.process_identity(os.getpid())))
    subprocess.Popen([sys.executable, '-B', '-c', sys.argv[2], str(batch)], start_new_session=True)
    wait_until(lambda: (batch/'check').exists())
    (batch/'alive').touch()
    wait_until(lambda: False)
manager.supervise = supervise
manager.main(['run_benchmark.sh'])
"""
        with subprocess.Popen([sys.executable, '-B', '-c', supervisor, str(self.batch), child],
                              cwd=str(Path(__file__).parent), start_new_session=True) as process:
            try:
                wait_until(lambda: (self.batch / 'ready').exists())
                process.send_signal(signal.SIGHUP)
                (self.batch / 'check').touch()
                wait_until(lambda: (self.batch / 'alive').exists())
                self.assertFalse(self.target.exists())
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
        wait_until(lambda: (self.batch / 'done').exists())
        self.assertEqual([r['status'] for r in rows(self.target)], ['passed', 'peak_round'])
        self.assertFalse((self.worker.result / 'metrics_recovery_error.json').exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires bash and Linux procfs')
    def test_cli_serializes_orphans_and_rejects_links(self):
        self.append(self.worker)
        script = ['bash', str(ROOT / 'run_benchmark.sh'), '--rebuild-metrics', str(self.batch)]
        jobs = [subprocess.Popen(script, cwd=str(self.batch)) for _ in range(4)]
        self.assertEqual([p.wait(timeout=20) for p in jobs], [0] * len(jobs))
        self.assertEqual(len(rows(self.target)), 1)
        original = self.target.read_bytes()
        self.target.rename(self.batch / 'saved')
        self.target.symlink_to('saved')
        self.assertNotEqual(subprocess.call(script, cwd=str(self.batch)), 0)
        self.assertEqual(original, (self.batch / 'saved').read_bytes())
        self.assertFalse((self.batch / 'outputs').exists())


if __name__ == '__main__':
    unittest.main()
