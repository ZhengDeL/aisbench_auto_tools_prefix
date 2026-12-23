"""Recover only the batch CSV from committed worker rows, without running a task."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from aisbench_batch_results import (IDENTITY_COLUMNS, accuracy_ordinals, atomic_bytes, atomic_json,
                                    merged_csv_bytes, merged_distribution, metric_rows, verified_partial_rows)
from aisbench_logging import timestamp, validate_output_path
from aisbench_result_adapter import read_scope_index


RECOVERY_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
                   csv.Error, OverflowError, RuntimeError)
TASK_FIELDS = IDENTITY_COLUMNS[:-1] + ['output_label', 'host_output_dir', 'planned_scenarios']
SAFE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')


def process_identity(pid: int) -> dict[str, Any]:
    """PID plus kernel start identity; a reused PID is never the old owner."""
    identity = {"pid": pid, "start_identity": "", "boot_id": ""}
    if os.name == "posix":
        try:
            raw = Path("/proc/{}/stat".format(pid)).read_text(encoding="utf-8")
            fields = raw.rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return identity
            identity["start_identity"] = fields[19]
            identity["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except (OSError, IndexError):
            pass
    elif os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                exit_code = wintypes.DWORD()
                if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
                    return identity
                times = [wintypes.FILETIME() for _ in range(4)]
                if kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                    identity["start_identity"] = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            finally:
                kernel.CloseHandle(handle)
    return identity


def recovery_task(status):
    """Persist only the publication identity; never pass the environment to recovery."""
    return {key: status[key] for key in TASK_FIELDS}


def _check_owner(owner):
    pid = owner.get('pid')
    start = owner.get('start_identity')
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start.isdecimal():
        raise ValueError('批次缺少可信管理进程身份')
    current = process_identity(pid)
    if current['start_identity'] == start and current['boot_id'] == owner.get('boot_id'):
        raise ValueError('管理进程仍在运行，不能同时重建汇总')
    if os.name == 'posix':
        if not owner.get('boot_id') or not Path('/proc/self/stat').is_file():
            raise ValueError('无法核实管理进程身份')
        if not current['boot_id']:
            try:
                raw = Path('/proc/{}/stat'.format(pid)).read_text(encoding='utf-8')
            except FileNotFoundError:
                return
            if raw.rsplit(')', 1)[1].split()[0] != 'Z':
                raise ValueError('管理进程状态未知')


def _json(path):
    if path.is_symlink():
        raise ValueError('不接受链接的批次元数据')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('批次元数据损坏')
    return data


@contextmanager
def _publication_lock(batch):
    # Take the lock before reading any workers. A slow reader must never replace
    # a newer snapshot written by a parallel orphan or by a manual rebuild.
    path = batch / '.metrics-recovery.lock'
    if path.is_symlink():
        raise ValueError('不能使用链接的汇总锁')
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('无效的汇总锁')
        if os.name == 'posix':
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        yield
    finally:
        os.close(fd)


def _task_rows(task, verified):
    run_id = task['run_id']
    if not SAFE_NAME.fullmatch(run_id) or not SAFE_NAME.fullmatch(task['output_label']):
        raise ValueError('无效任务或运行标识')
    output = Path(task['host_output_dir'])
    if not output.is_absolute() or output.resolve() != output:
        raise ValueError('任务输出目录须为真实绝对路径')
    result = output / 'scenario_results' / run_id
    if task.get('result_dir') and Path(task['result_dir']) != result:
        raise ValueError('任务结果目录与运行标识不一致')
    source, scopes = result / 'all_results.csv', result / 'result_scopes.json'
    if result.resolve() != result or source.is_symlink() or scopes.is_symlink():
        raise ValueError('任务结果路径含链接')
    if not source.exists() and not scopes.exists():
        if task.get('completed_tests') or task.get('peak_rounds'):
            raise ValueError(f'{run_id} 缺少已提交的任务结果')
        return []  # A parallel worker may not have started yet.
    index, content = read_scope_index(result, recover_prefix=True)
    if index is None or content is None:
        raise ValueError(f'{run_id} 缺少测量索引或 CSV 校验值')
    rows = metric_rows(content, accuracy_ordinals(index))
    if set(index) != set(range(len(rows))):
        raise ValueError(f'{run_id} 测量索引不完整')
    plan = task.get('planned_scenarios')
    position = 0
    for row in rows:
        if plan and (position >= len(plan) or row['scenario'] != plan[position]):
            raise ValueError(f'{run_id} 场景与任务计划不一致')
        if row['status'] != 'peak_round':
            position += 1
    rejected = {}
    verified_partial_rows(rows, index, result, output, rejected, verified_manifests=verified)
    if rejected:
        raise ValueError(f'{run_id} 测量来源校验失败 (行号从 0 起) {sorted(rejected)}')
    identity = {key: str(task[key]) for key in IDENTITY_COLUMNS[:-1]}
    return [dict(identity, source_csv=str(source), **row,
                 **merged_distribution(row, index[i], result, output)) for i, row in enumerate(rows)]


def _preserve_previous(target, content):
    if target.is_symlink():
        raise ValueError('不能覆盖链接的汇总文件')
    if not target.exists():
        return
    current = target.read_bytes()
    if not current or current == content:
        return
    old = csv.DictReader(io.StringIO(current.decode('utf-8-sig'), newline=''), strict=True)
    new = csv.DictReader(io.StringIO(content.decode('utf-8'), newline=''), strict=True)
    fields = old.fieldnames
    if not fields or len(fields) != len(set(fields)) or not set(fields).issubset(new.fieldnames):
        raise ValueError('已有表头不匹配，保留原汇总')
    previous = Counter()
    for row in old:
        if None in row or None in row.values():
            raise ValueError('已有汇总行列数异常，保留原汇总')
        previous[tuple(row[key] for key in fields)] += 1
    if previous - Counter(tuple(row[key] for key in fields) for row in new):
        raise ValueError('重建将丢失或改变已有记录，保留原汇总')


def rebuild_metrics(batch, *, expected_owner=None, worker_run=None, verified_manifests=None):
    """Refresh the convenience CSV only. Never certify, resume or unlock a batch."""
    batch = Path(batch).absolute()
    if batch.is_symlink() or not SAFE_NAME.fullmatch(batch.name):
        raise ValueError('无效批次目录')
    native = Path(__file__).resolve().parents[2] / 'aisbench_auto_tools_prefix'
    batch = validate_output_path(batch, [native])
    state = _json(batch / 'batch_state.json')
    if state.get('batch_id') != batch.name or (expected_owner and state.get('owner') != expected_owner):
        raise ValueError('批次身份不匹配')
    _check_owner(state['owner'])
    tasks = state.get('recovery_tasks')
    if tasks is None:  # v2026.12.17 archived the identities in its last publication.
        snapshot = _json(batch / 'batch_results.json')
        if snapshot.get('batch_id') != batch.name or snapshot.get('publication_state') != 'committed':
            raise ValueError('历史批次快照身份不匹配')
        tasks = snapshot['tasks']
    if not isinstance(tasks, list) or not tasks:
        raise ValueError('没有可恢复的任务')
    if state.get('configuration_count', len(tasks)) != len(tasks):
        raise ValueError('任务数量与批次计划不匹配')
    ids = {task['run_id'] for task in tasks}
    if len(ids) != len(tasks) or (worker_run and worker_run not in ids):
        raise ValueError('运行标识重复或与批次不符')
    with _publication_lock(batch):
        merged = []
        counts = {}
        for task in tasks:
            rows = _task_rows(task, verified_manifests)
            counts[task['run_id']] = len(rows)
            merged.extend(rows)
        if not merged:
            raise ValueError('尚无已提交且可核验的结果')
        target = batch / 'merged_metrics.csv'
        receipt = batch / 'metrics_recovery.json'
        if receipt.is_symlink():
            raise ValueError('恢复记录不能是链接')
        content = merged_csv_bytes(merged)
        _preserve_previous(target, content)
        atomic_bytes(target, content)
        atomic_json(receipt, dict(schema_version=1, batch_id=batch.name, recovered_at=timestamp(),
                                  rows=len(merged), rows_by_run=counts, metrics_only=True,
                                  csv_sha256=hashlib.sha256(content).hexdigest()))
        return len(merged)


def run_rebuild(arguments):
    if len(arguments) != 2 or arguments[0] != '--rebuild-metrics':
        print('用法  bash run_benchmark.sh --rebuild-metrics <批次目录>', file=sys.stderr)
        return 2
    batch = Path(arguments[1]).absolute()
    try:
        count = rebuild_metrics(batch)
    except RECOVERY_ERRORS as error:
        print(f'汇总恢复失败 ({type(error).__name__}) {error}', file=sys.stderr)
        return 1
    print(f"已核验并恢复 {count} 行到 {batch / 'merged_metrics.csv'}。未补跑或变更批次状态。")
    return 0


class OrphanPublisher:
    """Offload evidence checks so a long archive scan cannot consume a trial timeout."""

    def __init__(self, batch, result, manager_pid):
        self.batch, self.result, self.manager_pid = batch, result, manager_pid
        self.thread = None
        self.pending = False
        self.published = False
        self.lock = threading.Lock()
        self.verified = set()
        self.next_check = 0.0

    def check_parent(self):
        # Catch a manager lost between a completed row and a long next trial.
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + 2
            if not self.published and self.thread is None:
                self.refresh()

    def refresh(self, *, final=False):
        if os.getppid() == self.manager_pid:
            return  # The normal path does no extra disk reads.
        if final:
            thread = self.thread
            if thread is not None:
                thread.join()
            self._publish()  # Recheck all archives before reporting completion.
            return
        with self.lock:
            self.pending = True
            if self.thread is not None:
                return
            self.thread = threading.Thread(target=self._drain, daemon=True)
            try:
                self.thread.start()
            except RuntimeError as error:
                self.thread = None
                self._warning(error)

    def _drain(self):
        while True:
            with self.lock:
                if not self.pending:
                    self.thread = None
                    return
                self.pending = False
            self._publish(self.verified)

    def _publish(self, verified=None):
        try:
            rebuild_metrics(self.batch, worker_run=self.result.name, verified_manifests=verified)
            self.published = True
        except RECOVERY_ERRORS as error:
            self.published = False
            self._warning(error)

    def _warning(self, error):
        # Keep the task's primary log and exit code independent of CSV recovery.
        try:
            atomic_json(self.result / 'metrics_recovery_error.json',
                        dict(time=timestamp(), error=type(error).__name__, message=str(error),
                             batch=str(self.batch), run_id=self.result.name))
        except OSError:
            pass
