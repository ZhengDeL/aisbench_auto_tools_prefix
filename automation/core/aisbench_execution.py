"""Run a private native copy, recording each benchmark invocation separately.

The private child instruments subprocess.run and applies narrowly recorded
compatibility changes only to its per-trial runtime copy. Original native source
files remain untouched. Each repeat and prefix preparation has explicit evidence.
"""
from __future__ import annotations

import argparse
import ast
import csv
from concurrent.futures import Future
from decimal import Decimal, InvalidOperation
import hashlib
import importlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import subprocess
import sys
import threading
import time
import types
import uuid
from urllib.parse import urlsplit

from aisbench_result_adapter import (read_last_result, read_accuracy_scope,
                                     read_stage_result, validate_stable_scope)
_ACTIVE_PROCESSES = []
_CONSOLE_FAILURES = {}
PEAK_PRIVATE_DATASET = "disabled_for_peak_trial"


def disable_console_mirror(descriptor, error):
    _CONSOLE_FAILURES[descriptor] = dict(
        stream="stdout" if descriptor == 1 else "stderr",
        error_type=type(error).__name__, errno=getattr(error, "errno", None))
    try:
        sink = os.open(os.devnull, os.O_WRONLY)
        if sink != descriptor:
            try:
                os.dup2(sink, descriptor)
            finally:
                os.close(sink)
    except OSError:
        pass


def console_message(message):
    """Status text is optional; the independent raw files own the evidence."""
    try:
        print(message, flush=True)
    except (OSError, ValueError, UnicodeError) as error:
        disable_console_mirror(1, error)


class RawConsoleMirror:
    """Best-effort bounded-memory tails; console I/O never owns raw capture."""

    def __init__(self, stdout_path, stderr_path, enabled):
        self.enabled = enabled
        self.paths = {1: Path(stdout_path), 2: Path(stderr_path)}
        self.done = threading.Event()
        self.notice = threading.Event()
        self.stopped = {1: threading.Event(), 2: threading.Event()}
        self.lock = threading.Lock()
        self.failures = list(_CONSOLE_FAILURES.values())
        self.threads = {}
        self.sealed = False
        if not enabled:
            return
        for descriptor in self.paths:
            if descriptor in _CONSOLE_FAILURES:
                self.stopped[descriptor].set()
            else:
                reader = threading.Thread(target=self._tail, args=(descriptor,), daemon=True)
                self.threads[descriptor] = reader
                reader.start()

    def _save_failure(self, failures):
        try:
            atomic_json(self.paths[1].parent / "console_forwarding.json",
                        dict(schema_version=1, state="degraded", raw_capture_enabled=True,
                             console_complete=False, failures=failures))
        except (OSError, ValueError):
            # Raw-file failures remain fatal in the mandatory capture path.
            pass

    def _degrade(self, descriptor, error, reason):
        with self.lock:
            if self.sealed or self.stopped[descriptor].is_set():
                return
            self.stopped[descriptor].set()
            disable_console_mirror(descriptor, error)
            self.failures.append(dict(_CONSOLE_FAILURES[descriptor], reason=reason))

    def _tail(self, descriptor):
        try:
            with self.paths[descriptor].open("rb", buffering=0) as source:
                while not self.stopped[descriptor].is_set():
                    block = source.read(65536)
                    if not block:
                        if self.done.is_set():
                            return
                        self.notice.wait(.02)
                        self.notice.clear()
                        continue
                    pending = memoryview(block)
                    while pending and not self.stopped[descriptor].is_set():
                        try:
                            written = os.write(descriptor, pending)
                        except InterruptedError:
                            continue
                        if written <= 0:
                            raise OSError("console write made no progress")
                        pending = pending[written:]
        except (OSError, ValueError) as error:
            self._degrade(descriptor, error, "console tail write/read failed")

    def finish(self):
        if not self.enabled:
            return
        self.done.set()
        self.notice.set()
        # A blocked observer must not extend a request/process deadline or
        # keep the engine alive. Each tail owns at most one 64KiB block.
        deadline = time.monotonic() + .25
        for reader in self.threads.values():
            reader.join(timeout=max(0, deadline - time.monotonic()))
        for descriptor, reader in self.threads.items():
            if reader.is_alive():
                self._degrade(descriptor, TimeoutError("console tail did not drain"),
                              "console backpressure; bounded 0.25s final drain exhausted")
        with self.lock:
            self.sealed = True
            failures = list(self.failures)
        if failures:
            # Only the controlling thread commits evidence, once all observers
            # are finished or sealed. Late blocked writes cannot mutate files
            # after the caller creates its artifact manifest.
            self._save_failure(failures)


def split_native_pipeline(command):
    """Split only the exact upstream performance command template."""
    suffix = " 2>&1 | tee -a aisbench.log | tee -a aisbench_all.log"
    template = (r"ais_bench --models vllm_api_chat_temp --datasets "
                r"gsm8k_gen_0_shot_cot_str_perf --mode perf --summarizer \S+ "
                r"--work-dir .+ --debug --num-warmups 0")
    if command.endswith(suffix) and re.fullmatch(template, command[:-len(suffix)]):
        return command[:-len(suffix)], True
    return command, False


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def request_count(text, label, stage="total"):
    return request_count_lines(text.splitlines(), label, stage)


def request_count_lines(lines, label, stage="total"):
    """Read one named stage; never let another stage replace its counters."""
    if stage not in ("total", "stable"):
        raise ValueError("request counter stage must be total or stable")
    value = None
    for line in lines:
        plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
        match = re.search(r"\b" + re.escape(label) + r"\b(.*)", plain)
        if not match:
            continue
        tail = match.group(1)
        stage_cell = re.match(r"\s*[|│]\s*([^|│]+?)\s*[|│]", tail)
        if stage_cell and not re.fullmatch(r"[+\-]?\d[\d,]*(?:\.\d+)?", stage_cell.group(1).strip()):
            if stage_cell.group(1).strip() != stage:
                continue
            tail = tail[stage_cell.end():]
        elif stage != "total":
            # Legacy unqualified counters describe the full run, not stable.
            continue
        value = None
        token = re.fullmatch(r"\s*(?:[|│]\s*|[:=]\s*)?([+\-]?\d[\d,]*(?:\.\d+)?)\s*(?:[|│].*)?", tail)
        if token:
            raw = token.group(1)
            if "," in raw and not re.fullmatch(r"[+\-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
                continue
            try:
                from decimal import Decimal
                number = Decimal(raw.replace(",", ""))
                if number >= 0 and number == number.to_integral_value():
                    value = int(number)
            except (ValueError, ArithmeticError):
                pass
    return value


def request_count_file(path, label, stage="total"):
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        return request_count_lines(handle, label, stage)


def measurement_command(command, phase, accuracy=False):
    """Select the actual summarizer without rewriting the native source.

    Prefix preparation sends too few requests to define a stable interval. It
    remains a complete-run preparation scope; only main scopes use stable.
    The caller retains both original and effective commands as evidence.
    """
    flags = re.findall(r"(?<!\S)--summarizer(?==|\s|$)", command)
    matches = list(re.finditer(r"(?<!\S)--summarizer(?:=|\s+)(?P<quote>['\"]?)(?P<value>[A-Za-z0-9_-]+)(?P=quote)(?=\s|$)", command))
    if len(flags) != len(matches):
        raise ValueError("benchmark command has an unrecognized summarizer argument")
    if len(matches) > 1:
        raise ValueError("benchmark command has multiple summarizers")
    requested = matches[0].group("value") if matches else "default_perf"
    if not accuracy and requested not in ("default_perf", "stable_stage"):
        raise ValueError("unsupported benchmark summarizer: " + requested)
    actual, reason = requested, ""
    if phase == "prefix" and requested == "stable_stage" and not accuracy:
        match = matches[0]
        command = command[:match.start("value")] + "default_perf" + command[match.end("value"):]
        actual = "default_perf"
        reason = "prefix preparation uses complete-run statistics; stable stage applies to main scopes only"
    return command, dict(summarizer=actual, requested_summarizer=requested,
                         measurement_stage="stable" if actual == "stable_stage" and not accuracy else "total",
                         summarizer_reason=reason)


class StreamingLogReader:
    """The pinned native parser iterates readlines once; avoid materializing it."""
    def __init__(self, handle):
        self.handle = handle
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return self.handle.__exit__(*args)
    def readlines(self):
        return iter(self.handle)
    def __iter__(self):
        return iter(self.handle)
    def __next__(self):
        return next(self.handle)
    def __getattr__(self, name):
        return getattr(self.handle, name)


def streaming_native_open(filename, mode="r", *args, **kwargs):
    handle = open(filename, mode, *args, **kwargs)
    return StreamingLogReader(handle) if "r" in mode and "b" not in mode else handle


def option(arguments, name, default=None):
    value = default
    for index, token in enumerate(arguments):
        if token == name and index + 1 < len(arguments):
            value = arguments[index + 1]
        elif token.startswith(name + "="):
            value = token.split("=", 1)[1]
    return value


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def restore_generation_template(native_root, evidence_dir, source_root, arguments):
    """Restore only the pinned template's lost native substitution marker."""
    native_root, evidence_dir, source_root = map(lambda p: Path(p).resolve(),
                                               (native_root, evidence_dir, source_root))
    metadata_file = evidence_dir / "generation_template.json"
    target, source = native_root / "default_api.py", source_root / "default_api.py"
    metadata = dict(schema_version=1, compatibility="ac06-generation-placeholder-v1",
                    runtime_file=str(target), source_file=str(source),
                    evidence_file=str(metadata_file), state="checking", action="none",
                    original_sha256=None, patched_sha256=None, requests_started=False,
                    stage="before_native_execution",
                    requested=dict(enable_think="--enable_think" in arguments,
                                   test_accuracy="--test_accuracy" in arguments))
    try:
        if (native_root != evidence_dir / "native_runtime" or native_root == source_root
                or source_root in native_root.parents or source_root == evidence_dir
                or source_root in evidence_dir.parents):
            raise ValueError("generation compatibility requires an isolated per-trial native_runtime copy")
        if target.is_symlink() or source.is_symlink():
            raise ValueError("generation template must not be a symlink")
        if not target.exists():
            if source.exists():
                raise ValueError("canonical generation template was not copied into the private runtime")
            metadata.update(state="not_applicable", action="template_not_present")
            atomic_json(metadata_file, metadata)
            return metadata
        if not source.is_file():
            raise ValueError("generation template must be copied from a regular canonical source file")
        original = target.read_bytes()
        metadata.update(original_sha256=hashlib.sha256(original).hexdigest(),
                        source_sha256=file_digest(source))
        if metadata["original_sha256"] != metadata["source_sha256"]:
            raise ValueError("private generation template differs from its canonical source before adaptation")
        tree = ast.parse(original.decode("utf-8"), filename=str(target))
        keywords = [node for node in ast.walk(tree) if isinstance(node, ast.keyword)
                    and node.arg == "generation_kwargs"]
        if len(keywords) != 1:
            raise ValueError("generation template has missing or ambiguous generation_kwargs")
        value = keywords[0].value
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Name) or value.func.id != "dict":
            raise ValueError("unsupported generation_kwargs template structure")
        marker = b"generation_kwargs_for_replace"
        if marker in original:
            if (original.count(marker) != 1 or value.keywords or len(value.args) != 1
                    or not isinstance(value.args[0], ast.Name) or value.args[0].id != marker.decode()):
                raise ValueError("legacy generation marker is ambiguous or outside its dict argument")
            patched, action = original, "legacy_placeholder_preserved"
        else:
            expected = "10bf4220fa786299c3b0f6296fce1e9ad830dc2c8f4aabe1865ef9812774c778"
            block = (b"generation_kwargs=dict(\n            temperature=0,\n"
                     b"            ignore_eos=True,\n        )")
            replacement = (b"generation_kwargs=dict(\n            generation_kwargs_for_replace\n        )")
            if metadata["original_sha256"] != expected or original.count(block) != 1:
                raise ValueError("unknown generation template; only exact pinned ac06 bytes may be restored")
            patched, action = original.replace(block, replacement, 1), "restored_known_ac06_placeholder"
        original_file, patched_file = (evidence_dir / "generation_template.original.py",
                                       evidence_dir / "generation_template.patched.py")
        original_file.write_bytes(original)
        patched_file.write_bytes(patched)
        if patched != original:
            target.write_bytes(patched)
        # The canonical source remains byte-identical even if a future caller
        # changes the runtime layout; never silently broaden the patch target.
        if file_digest(source) != metadata["source_sha256"]:
            raise ValueError("canonical generation template changed during private adaptation")
        metadata.update(state="ready", action=action, patched_sha256=file_digest(target),
                        original_snapshot=str(original_file), patched_snapshot=str(patched_file),
                        native_modifier_sha256=file_digest(native_root / "aisbench_test.py")
                        if (native_root / "aisbench_test.py").is_file() else None)
        atomic_json(metadata_file, metadata)
        return metadata
    except (OSError, ValueError, SyntaxError, UnicodeError) as error:
        metadata.update(state="invalid", reason=str(error))
        atomic_json(metadata_file, metadata)
        raise


def prepare_accuracy_dataset(native_root, evidence_dir, arguments, source_root):
    """Preserve genuine GSM8K questions and gold answers for accuracy mode."""
    if "--test_accuracy" not in arguments:
        return list(arguments), None
    explicit = option(arguments, "--dataset", "none")
    injected = explicit == "none"
    source = source_root / "GSM8K.jsonl" if injected else Path(explicit)
    if not source.is_absolute():
        source = source_root / source
    source = source.resolve()
    metadata = dict(schema_version=1, state="preparing", source_file=str(source),
                    mode="native_gsm8k_subset" if injected else "explicit_dataset",
                    input_len_policy="original_questions_without_synthetic_padding",
                    requested_input_len=option(arguments, "--input_len", "3500"),
                    source_line_numbers=[], sample_count=0, skipped_invalid_lines=[])
    destination = evidence_dir / "accuracy_dataset.jsonl" if injected else source
    metadata["dataset_file"] = str(destination)
    try:
        metadata["source_sha256"] = file_digest(source)
        requested = int(option(arguments, "--data_num", "8192"))
        if requested < 1:
            raise ValueError("accuracy data_num must be positive")
        selected = []
        with source.open("rb") as handle:
            for line_number, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw.decode("utf-8-sig"))
                    if not isinstance(record, dict) or not isinstance(record.get("question"), str) or not record["question"].strip():
                        raise ValueError("question must be a non-empty string")
                    answer = record.get("answer")
                    if not isinstance(answer, str) or "#### " not in answer or not answer.split("#### ", 1)[1].strip():
                        raise ValueError("answer must contain a non-empty original '#### ' gold answer")
                except (UnicodeError, ValueError) as error:
                    if not injected:
                        raise ValueError("accuracy dataset line " + str(line_number) + ": " + str(error)) from error
                    metadata["skipped_invalid_lines"].append(line_number)
                    continue
                selected.append(raw.rstrip(b"\r\n") + b"\n")
                metadata["source_line_numbers"].append(line_number)
                if injected and len(selected) == requested:
                    break
        if not selected:
            raise ValueError("accuracy dataset contains no valid GSM8K question/gold records")
        if injected and len(selected) != requested:
            raise ValueError("accuracy requested " + str(requested) + " samples but source has only "
                             + str(len(selected)) + " valid records")
        if injected:
            with destination.open("wb") as handle:
                for raw in selected:
                    handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
        metadata.update(state="ready", sample_count=len(selected), dataset_sha256=file_digest(destination),
                        data_num_applied=injected, synthetic_labels=False)
        atomic_json(evidence_dir / "accuracy_dataset.json", metadata)
        # Last option wins, preserving custom-dataset full-row semantics.
        return [*arguments, "--dataset", str(destination)], metadata
    except (OSError, ValueError) as error:
        metadata.update(state="invalid", reason=str(error), requests_started=False)
        atomic_json(evidence_dir / "accuracy_dataset.json", metadata)
        raise


def configure_dataset_profile(native_root, evidence_dir, arguments, source_root, *, fresh=False):
    """Namespace native caches by effective input-generation parameters.

    Match reusable datasets to their full generation profile. A peak trial can
    instead use an empty directory reserved for that trial.
    """
    try:
        config = importlib.import_module("config")
    except ModuleNotFoundError as error:
        if error.name != "config":
            raise
        config = None
    if config is None or not hasattr(config, "DATASET_PATH"):
        profile = dict(schema_version=1, mode="not_configured", fingerprint=None)
        atomic_json(evidence_dir / "dataset_profile.json", profile)
        return profile
    external = option(arguments, "--dataset", "none")
    if external != "none":
        profile = dict(schema_version=1, mode="external_dataset", fingerprint=None,
                       dataset=str(Path(external).resolve()), cache_applied=False)
        if "--reverse_dataset" in arguments:
            # The native reverse option creates a derived file even when the
            # input itself is external. Keep that new output in this trial.
            directory = (evidence_dir / "reordered_dataset").resolve()
            if (directory == source_root or source_root in directory.parents
                    or directory == native_root or native_root in directory.parents):
                raise ValueError("reordered dataset output must stay outside native source")
            directory.mkdir()
            with (native_root / "config.py").open("a", encoding="utf-8", newline="\n") as handle:
                handle.write("\n# Runtime-only derived dataset directory.\nDATASET_PATH = "
                             + json.dumps(str(directory), ensure_ascii=False) + "\n")
            config.DATASET_PATH = str(directory)
            profile["reordered_output_directory"] = str(directory)
        atomic_json(evidence_dir / "dataset_profile.json", profile)
        return profile
    integers = {"input_len": 3500, "data_num": 8192, "seed": 1, "dp": 1, "prefix_num": 1}
    parameters = {key: int(option(arguments, "--" + key, default)) for key, default in integers.items()}
    parameters["dataset_type"] = option(arguments, "--dataset_type", "normal")
    if "--strict_cold_cache" in arguments:
        parameters["strict_cold_cache"] = True
        # A strict-cold trial must not reuse a previous trial's prompt file.
        # Per-round request salts below separately isolate repeated rounds.
        parameters["strict_cold_namespace"] = uuid.uuid4().hex
    ratio = str(option(arguments, "--repeat_rate", "0")).strip()
    parameters["repeat_rate"] = float(ratio[:-1]) / 100 if ratio.endswith("%") else float(ratio)
    for key in ("length_mean", "length_min", "length_max"):
        value = option(arguments, "--" + key)
        parameters[key] = int(value) if value is not None else None
    std = option(arguments, "--length_std")
    parameters["length_std"] = float(std) if std is not None else None
    # These two bounds are swapped by the pinned native sampler.
    if parameters["length_min"] is not None and parameters["length_max"] is not None:
        parameters["length_min"], parameters["length_max"] = sorted((parameters["length_min"], parameters["length_max"]))
    model_path = Path(getattr(config, "MODEL_PATH", ""))
    if not model_path.is_absolute():
        model_path = source_root / model_path
    model_path = model_path.resolve()
    tokenizer_files = {}
    for name in ("tokenizer_config.json", "tokenizer.json", "special_tokens_map.json", "added_tokens.json",
                 "tokenizer.model", "vocab.json", "vocab.txt", "merges.txt", "config.json"):
        path = model_path / name
        if path.is_file():
            tokenizer_files[name] = file_digest(path)
    parameters["tokenizer"] = dict(path=str(model_path), files=tokenizer_files)
    parameters["native_generation"] = {
        name: file_digest(native_root / name) for name in
        # Length sampling lives in the entry module, so upstream sampler
        # changes must invalidate datasets just like generator changes.
        ("aisbench_test.py", "generate_dataset.py", "data_picker.py", "GSM8K.jsonl")
        if (native_root / name).is_file()}
    canonical = json.dumps(parameters, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    cache_root = Path(config.DATASET_PATH)
    if not cache_root.is_absolute():
        cache_root = source_root / cache_root
    cache_root = cache_root.resolve()
    if cache_root == source_root or source_root in cache_root.parents or cache_root == native_root or native_root in cache_root.parents:
        cache_root = evidence_dir.parent / "dataset_cache"
    directory = (evidence_dir / "generated_dataset" if fresh else
                 cache_root / "profiles" / fingerprint).resolve()
    if directory == source_root or source_root in directory.parents or directory == native_root or native_root in directory.parents:
        raise ValueError("input cache profile must stay outside native source")
    preexisting = directory.is_dir()
    directory.mkdir(parents=True, exist_ok=not fresh)
    profile = dict(schema_version=1, mode="generated", fingerprint=fingerprint, parameters=parameters,
                   directory=str(directory), profile_directory_preexisted=preexisting,
                   cache_applied=not fresh,
                   native_cache_reuse=PEAK_PRIVATE_DATASET if fresh else "unchanged_within_profile")
    atomic_json(evidence_dir / "dataset_profile.json", profile)
    atomic_json(directory / "dataset_profile.json", dict(schema_version=1, fingerprint=fingerprint, parameters=parameters))
    # This file is already a per-trial copy.  Keep the imported module and its
    # on-disk config consistent for native code and later forensic inspection.
    with (native_root / "config.py").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n# Runtime-only input-cache namespace; original source is untouched.\nDATASET_PATH = "
                     + json.dumps(str(directory), ensure_ascii=False) + "\n")
    config.DATASET_PATH = str(directory)
    return profile


def stop_process(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    else:
        if process.poll() is not None:
            return
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.wait(timeout=10)
    if os.name == "posix":
        # A shell leader may have exited while descendants still own its pipes.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def stream_process(command, cwd, stdout_path, stderr_path, *, timeout=None, echo=False,
                   group=True, tee_paths=(), chunk_index=None, **kwargs):
    """Keep raw streams mandatory; a disconnected console is only a mirror."""
    errors = []
    from contextlib import ExitStack
    with ExitStack() as stack:
        out = stack.enter_context(Path(stdout_path).open("wb"))
        err = stack.enter_context(Path(stderr_path).open("wb"))
        tees = [stack.enter_context(Path(path).open("ab")) for path in tee_paths]
        journal = stack.enter_context(Path(chunk_index).open("w", encoding="utf-8")) if chunk_index else None
        write_lock = threading.Lock()
        sequence = [0]
        options = dict(cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if group and os.name == "posix":
            options["start_new_session"] = True
        options.update(kwargs)
        process = subprocess.Popen(command, **options)
        _ACTIVE_PROCESSES.append(process)
        mirror = RawConsoleMirror(stdout_path, stderr_path, echo)
        stack.callback(mirror.finish)

        def drain(pipe, target, descriptor):
            try:
                while True:
                    block = pipe.read1(65536) if hasattr(pipe, "read1") else pipe.read(65536)
                    if not block:
                        break
                    with write_lock:
                        offset = target.tell()
                        target.write(block)
                        target.flush()
                        for tee in tees:
                            tee.write(block)
                            tee.flush()
                        if journal:
                            sequence[0] += 1
                            journal.write(json.dumps(dict(sequence=sequence[0], stream="stdout" if descriptor == 1 else "stderr",
                                                          offset=offset, size=len(block))) + "\n")
                            journal.flush()
                    mirror.notice.set()
            except BaseException as error:
                errors.append(str(error))
                stop_process(process)
            finally:
                pipe.close()

        readers = [threading.Thread(target=drain, args=(process.stdout, out, 1), daemon=True),
                   threading.Thread(target=drain, args=(process.stderr, err, 2), daemon=True)]
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            process.wait(timeout=timeout if timeout and timeout > 0 else None)
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_process(process)
        except BaseException:
            stop_process(process)
            raise
        for reader in readers:
            reader.join(timeout=10)
        if any(reader.is_alive() for reader in readers):
            errors.append("output reader did not finish")
            stop_process(process)
            for reader in readers:
                reader.join(timeout=3)
        out.flush()
        err.flush()
        os.fsync(out.fileno())
        os.fsync(err.fileno())
        for tee in tees:
            tee.flush()
            os.fsync(tee.fileno())
        _ACTIVE_PROCESSES.remove(process)
    if errors:
        raise OSError("; ".join(errors))
    return process.returncode, timed_out


def artifact_manifest(root):
    files = []
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink():
            raise ValueError("artifact symlinks are not accepted")
        if path.is_file() and path.name != "artifact_manifest.json":
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
            files.append(dict(path=str(path.relative_to(root)), size=path.stat().st_size, sha256=digest.hexdigest()))
    atomic_json(Path(root) / "artifact_manifest.json", {"files": files})
    return files


def collect_subtask_diagnostics(scope, parser_log):
    """Recognize the image's explicit failed runner task, even with exit 0."""
    paths = [Path(parser_log)]
    paths.extend(sorted(Path(scope["artifact_dir"]).rglob("*.out")))
    failures, exceptions = [], []
    runner_failure = re.compile(r"\[RUNNER-TASK(?:-\d+)?\].*\btask failed with code\s+([1-9]\d*)\b", re.I)
    exception_line = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception):\s*.+")
    for path in paths:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, 1):
                plain = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line).strip()
                failed = runner_failure.search(plain)
                evidence = dict(file=str(path), line=line_number, message=plain[:2048])
                if failed and len(failures) < 32:
                    failures.append(dict(evidence, return_code=int(failed.group(1))))
                if exception_line.match(plain) and len(exceptions) < 32:
                    exceptions.append(evidence)
    scope.update(runner_errors=failures, exception_evidence=exceptions,
                 diagnostic_logs=[str(path) for path in paths])


def classify_scope(scope, failed_limit, test_type):
    if scope.get("state") == "ERROR":
        return scope
    if scope["return_code"] != 0:
        scope.update(state="ERROR", reason="benchmark process exited " + str(scope["return_code"]))
        return scope
    if scope.get("runner_errors"):
        failed = scope["runner_errors"][0]
        detail = scope.get("exception_evidence", [failed])[0] if scope.get("exception_evidence") else failed
        scope.update(state="ERROR", reason="AISBench runner subtask failed with code "
                     + str(failed["return_code"]) + "; " + detail["message"]
                     + "; evidence=" + detail["file"] + ":" + str(detail["line"]))
        return scope
    if scope.get("parse_error"):
        scope.update(state="INVALID", reason="original measurement parsing failed: " + str(scope["parse_error"]))
        return scope
    if scope.get("accuracy"):
        try:
            scope["accuracy_evaluation"] = read_accuracy_scope(scope)
            scope["raw_row"] = read_last_result(Path(scope["result_csv"]), test_type=test_type, test_accuracy=True)
            scope.update(state="PASS", reason="original accuracy metrics and artifacts captured; independent scoring remains separate")
        except (OSError, ValueError, csv.Error) as error:
            scope.update(state="INVALID", reason=str(error))
        return scope
    try:
        row = read_last_result(Path(scope["result_csv"]), test_type=test_type)
        scope["raw_row"] = row
    except (OSError, ValueError, csv.Error) as error:
        scope.update(state="INVALID", reason=str(error))
        return scope
    stage = scope.get("measurement_stage", "total")
    if stage == "stable":
        try:
            # Re-read the official stage artifacts and full request details.
            # A stable subset is never evidence that the complete run finished.
            validate_stable_scope(scope)
            full = scope["full_counts"]
            if full["success"] == 0:
                scope.update(state="REQUEST_ERROR", reason="full run Success Requests=0")
            elif full["failed"] > failed_limit:
                scope.update(state="REQUEST_ERROR", reason="full run Failed Requests exceeds allowed count")
            elif not scope.get("planned_verified"):
                scope.update(state="INVALID", reason="stable measurement requires a verified complete input dataset")
            elif full["total"] != int(scope["planned_requests"]):
                scope.update(state="INVALID", reason="full run completed requests differ from the actual input dataset row count")
            else:
                scope.update(state="PASS", reason="valid stable subset and independently verified complete-run request counts")
        except (OSError, ValueError, TypeError, KeyError, csv.Error) as error:
            scope.update(state="INVALID", reason="stable measurement evidence invalid: " + str(error))
        return scope
    if stage != "total":
        scope.update(state="INVALID", reason="unknown measurement stage: " + str(stage))
        return scope
    success, failed = scope.get("success_requests"), scope.get("failed_requests")
    if success is None or failed is None:
        scope.update(state="INVALID", reason="missing or invalid Success/Failed Requests counters")
    elif success == 0:
        scope.update(state="REQUEST_ERROR", reason="Success Requests=0")
    elif failed > failed_limit:
        scope.update(state="REQUEST_ERROR", reason="Failed Requests exceeds allowed count")
    else:
        try:
            total = float(row["total_req"])
            if total != success + failed:
                scope.update(state="INVALID", reason="Total Requests does not reconcile with completed logical requests")
            elif scope.get("planned_verified") and total != int(scope["planned_requests"]):
                scope.update(state="INVALID", reason="Total Requests differs from the actual input dataset row count")
            else:
                scope.update(state="PASS", reason="complete scope with valid request counters")
        except (KeyError, ValueError):
            scope.update(state="INVALID", reason="invalid Total Requests")
    return scope


class _CacheMetricsCapture:
    """Observe optional cache counters without changing native source or streams.

    Complete means complete counter evidence, not a cache/SLA pass. These
    counters do not provide the separate global prefill throughput CSV field.
    """

    counter_names = ('normal_queries', 'external_queries', 'normal_hits', 'external_hits')
    metric_names = frozenset('vllm:' + prefix + 'prefix_cache_' + kind + '_total'
                             for prefix in ('', 'external_') for kind in ('queries', 'hits'))
    metric_line = re.compile(r'^([^{}\s]+)\s*\{(.*)\}\s+(\S+)(?:\s+[+-]?[0-9]+)?\s*$')
    metric_label = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\[\\n"])*)"\s*(?:,|$)')

    def __init__(self, namespace, evidence_dir, scopes=None):
        self.path = Path(evidence_dir) / 'cache_metrics.json'
        self.original_snapshot = namespace['get_pod_metrics_info']
        self.original_calculate = namespace['cal_prefix_hit_info']
        self.model_name = namespace.get('MODEL_NAME', '')
        self.scopes = scopes if scopes is not None else []
        pods = namespace.get('POD_INFO') or []
        valid = isinstance(pods, (list, tuple)) and all(isinstance(pod, str) and pod.strip() for pod in pods)
        self.endpoints = list(pods) if valid else []
        self.configuration_error = '' if valid and len(set(self.endpoints)) == len(self.endpoints) else 'invalid or duplicate POD_INFO endpoints'
        self.raw_snapshots = []
        self.probe_module = None
        self.original_fetch = None
        self.probe_lock = threading.Lock()
        self.snapshot_fetches = None
        self.report = dict(schema_version=1, configured=bool(pods), endpoints=self.endpoints,
                           model_name=self.model_name,
                           state='configured' if pods else 'not_configured',
                           reason='awaiting cache counter snapshots' if pods else 'POD_INFO is empty; optional cache metrics are disabled',
                           snapshots=[], measurements=[], probes=[], undefined_rates=[],
                           global_prefill_throughput='not_provided_by_cache_counters')
        self.save()

    def save(self):
        atomic_json(self.path, self.report)

    @staticmethod
    def evidence(value):
        """Keep invalid counter evidence valid JSON; never turn NaN into a rate."""
        if isinstance(value, dict):
            return {str(key): _CacheMetricsCapture.evidence(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [_CacheMetricsCapture.evidence(item) for item in value]
        if isinstance(value, float) and not math.isfinite(value):
            return repr(value)
        return value

    @classmethod
    def counter_lines(cls, text):
        """Keep original cache samples, including other models, for diagnosis."""
        lines = []
        for line in text.splitlines():
            name = line.lstrip().split('{', 1)[0].split(None, 1)
            if name and name[0] in cls.metric_names:
                lines.append(line)
        return lines

    @classmethod
    def model_counter_text(cls, text, model_name):
        """Select one model before native engine-only dictionaries can collide.

        Native counter parsing is retained. Its input contains only unambiguous
        target-model samples, without optional timestamps which the native
        last-token parser otherwise mistakes for counter values.
        """
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError('cache metrics require an explicit target MODEL_NAME')
        selected, series = [], set()
        for line in cls.counter_lines(text):
            match = cls.metric_line.fullmatch(line.strip())
            if not match:
                raise ValueError('cache metrics contain a malformed counter sample')
            name, raw_labels, raw_value = match.groups()
            labels, offset = {}, 0
            while raw_labels[offset:].strip():
                label = cls.metric_label.match(raw_labels, offset)
                if not label:
                    raise ValueError('cache metrics contain malformed labels')
                key, value = label.groups()
                if key in labels:
                    raise ValueError('cache metrics contain duplicate labels')
                labels[key] = re.sub(r'\\([\\n"])', lambda item: '\n' if item[1] == 'n' else item[1], value)
                offset = label.end()
            if 'model_name' not in labels:
                raise ValueError('cache counter sample lacks model identity')
            if labels['model_name'] != model_name:
                continue
            if not re.fullmatch(r'[0-9]+', labels.get('engine', '')):
                raise ValueError('target-model cache counter lacks a valid engine rank')
            identity = (name, int(labels['engine']))
            if identity in series:
                raise ValueError('cache metrics repeat a target-model/rank counter')
            try:
                exact = Decimal(raw_value)
                number = float(exact)
            except (InvalidOperation, ValueError, OverflowError):
                raise ValueError('target-model cache counter is not numeric') from None
            if (not exact.is_finite() or not math.isfinite(number) or exact < 0
                    or exact != exact.to_integral_value()):
                raise ValueError('target-model cache counters must be finite nonnegative integers')
            if Decimal.from_float(number) != exact:
                raise ValueError('target-model cache counter loses precision in the native float parser')
            series.add(identity)
            # Native searches engine="..." as a substring. Project only the
            # validated identity labels so other_engine cannot replace engine.
            selected.append(name + '{engine="' + str(identity[1]) + '",model_name='
                            + json.dumps(model_name, ensure_ascii=False) + '} ' + raw_value)
        if {name for name, _ in series} != cls.metric_names:
            raise ValueError('cache metrics lack all four target-model counter families')
        return '\n'.join(selected) + '\n', len(series)

    def observe_probes(self):
        # The native collector swallows HTTP errors after logging them. Observe
        # its fetch boundary so the optional evidence also retains the cause.
        module = sys.modules.get('cal_prefix_hit_rate')
        original = getattr(module, '_fetch_metrics', None)
        if not self.report['configured'] or not callable(original):
            return
        self.probe_module, self.original_fetch = module, original

        def fetch(ip, port):
            endpoint = str(ip) + ':' + str(port)
            probe = dict(snapshot_id='snapshot_%03d' % (len(self.raw_snapshots) + 1),
                         endpoint=endpoint, state='complete', reason='',
                         model_name=self.model_name, selection_state='unavailable')
            owner, response = True, None
            with self.probe_lock:
                # Native calls queries and hits separately. Bind both to one
                # response inside this snapshot, never across measurement ends.
                if self.snapshot_fetches is not None:
                    owner = endpoint not in self.snapshot_fetches
                    if owner:
                        self.snapshot_fetches[endpoint] = Future()
                    response = self.snapshot_fetches[endpoint]
                    probe.update(response_id=probe['snapshot_id'] + '/' + endpoint,
                                 response_reused=not owner)
            try:
                if not owner:
                    selected = response.result()
                    probe.update(selection_state='verified')
                    return selected
                text = original(ip, port)
                if not isinstance(text, str):
                    raise ValueError('native cache metrics response is not text')
                raw = text.encode('utf-8')
                probe.update(raw_body_bytes=len(raw), raw_body_sha256=hashlib.sha256(raw).hexdigest(),
                             raw_body_basis='native response text encoded as UTF-8',
                             raw_counter_lines=self.counter_lines(text))
                selected, count = self.model_counter_text(text, self.model_name)
                probe.update(selection_state='verified', selected_series=count,
                             selected_body_sha256=hashlib.sha256(selected.encode('utf-8')).hexdigest())
                if response is not None:
                    response.set_result(selected)
                return selected
            except Exception as error:
                if owner and response is not None:
                    response.set_exception(error)
                probe.update(state='unavailable', reason=type(error).__name__ + ': ' + str(error),
                             http_status=getattr(getattr(error, 'response', None), 'status_code', None))
                raise  # Preserve the native collector's real error log.
            finally:
                with self.probe_lock:
                    self.report['probes'].append(probe)
        module._fetch_metrics = fetch

    def snapshot(self, pods):
        if not self.report['configured']:
            return {}, {}, {}, {}  # Do not let native fallback probe the proxy.
        record = dict(snapshot_id='snapshot_%03d' % (len(self.raw_snapshots) + 1),
                      state='complete', reason='', started_at=time.time())
        counters = ({}, {}, {}, {})
        try:
            if self.configuration_error or list(pods) != self.endpoints:
                raise ValueError(self.configuration_error or 'native metrics endpoints differ from POD_INFO')
            with self.probe_lock:
                if self.snapshot_fetches is not None:
                    raise ValueError('overlapping native cache snapshots are not supported')
                self.snapshot_fetches = {}
            try:
                counters = self.original_snapshot(pods)
            finally:
                with self.probe_lock:
                    self.snapshot_fetches = None
            if not isinstance(counters, (tuple, list)) or len(counters) != 4:
                raise ValueError('native cache snapshot must contain four counter dictionaries')
            if any(not isinstance(item, dict) or set(item) != set(self.endpoints) for item in counters):
                raise ValueError('cache snapshot is missing configured endpoint counters')
            for pod in self.endpoints:
                maps = [item[pod] for item in counters]
                if any(not isinstance(item, dict) or not item for item in maps):
                    raise ValueError('missing cache metric fields or engines for ' + pod)
                if any(set(item) != set(maps[0]) for item in maps[1:]):
                    raise ValueError('cache metric engine sets differ within a snapshot')
                for engine in maps[0]:
                    values = [item[engine] for item in maps]
                    if any(isinstance(value, bool) or not isinstance(value, (int, float))
                           or not math.isfinite(value) or value < 0 for value in values):
                        raise ValueError('cache counters must be finite nonnegative numbers')
                    if values[2] > values[0] or values[3] > values[1]:
                        raise ValueError('cache hit counters exceed query counters')
        except Exception as error:
            record.update(state='unavailable', reason=type(error).__name__ + ': ' + str(error))
            if not isinstance(counters, (tuple, list)) or len(counters) != 4:
                record['invalid_counters'] = self.evidence(counters)
                counters = ({}, {}, {}, {})
        failed = [probe for probe in self.report['probes']
                  if probe['snapshot_id'] == record['snapshot_id'] and probe['state'] == 'unavailable']
        if failed:
            record.update(state='unavailable', reason='; '.join(probe['reason'] for probe in failed))
        record.update(ended_at=time.time(), counters=self.evidence(dict(zip(self.counter_names, counters))))
        self.raw_snapshots.append(counters)
        self.report['snapshots'].append(record)
        self.save()
        return counters

    @staticmethod
    def ratio(queries, hits):
        if not math.isfinite(queries) or not math.isfinite(hits) or queries < 0 or hits < 0 or hits > queries:
            raise ValueError('invalid aggregate cache query/hit increments')
        return dict(queries=queries, hits=hits, rate=hits / queries if queries else None,
                    reason='' if queries else 'zero_queries')

    def calculate(self, *counters):
        if not self.report['configured']:
            return
        index = len(self.report['measurements'])
        scope = self.scopes[-1] if self.scopes else {}
        row = dict(phase=scope.get('phase', 'prefix' if index == 0 else 'main'),
                   scope_id=scope.get('scope_id', ''), state='complete', reason='',
                   pods={}, summary={}, undefined_rates=[])
        try:
            if len(self.raw_snapshots) != 2 * (index + 1):
                raise ValueError('cache calculation has no exclusive before/after snapshot pair')
            before, after = self.raw_snapshots[-2:]
            pair = self.report['snapshots'][-2:]
            row.update(before_snapshot_id=pair[0]['snapshot_id'], after_snapshot_id=pair[1]['snapshot_id'])
            if any(item['state'] != 'complete' for item in pair):
                raise ValueError('; '.join(item['reason'] for item in pair if item['reason']))
            if len(counters) != 8 or tuple(counters) != tuple(before) + tuple(after):
                raise ValueError('cache calculation counters do not match the captured snapshots')
            totals = dict(normal=[0, 0], external=[0, 0])
            for pod in self.endpoints:
                maps = [item[pod] for item in (*before, *after)]
                if any(not isinstance(item, dict) or not item for item in maps):
                    raise ValueError('missing cache metric fields or engines for ' + pod)
                engines = set(maps[0])
                if any(set(item) != engines for item in maps[1:]):
                    raise ValueError('cache metric engine sets changed or differ for ' + pod)
                pod_row = dict(engines={}, summary={})
                pod_totals = dict(normal=[0, 0], external=[0, 0])
                for engine in sorted(engines, key=str):
                    values = [item[engine] for item in maps]
                    if any(isinstance(value, bool) or not isinstance(value, (int, float))
                           or not math.isfinite(value) or value < 0 for value in values):
                        raise ValueError('cache counters must be finite nonnegative numbers')
                    delta = [values[i + 4] - values[i] for i in range(4)]
                    if any(not math.isfinite(value) or value < 0 for value in delta):
                        raise ValueError('cache counter increments are nonfinite, decreased or reset')
                    if delta[2] > delta[0] or delta[3] > delta[1]:
                        raise ValueError('cache hit increments exceed query increments')
                    engine_row = {}
                    for name, q, h in (('normal', delta[0], delta[2]), ('external', delta[1], delta[3])):
                        engine_row[name] = self.ratio(q, h)
                        pod_totals[name][0] += q
                        pod_totals[name][1] += h
                        if not q:
                            row['undefined_rates'].append(pod + '/engine' + str(engine) + '/' + name)
                    pod_row['engines'][str(engine)] = engine_row
                for name, (queries, hits) in pod_totals.items():
                    pod_row['summary'][name] = self.ratio(queries, hits)
                    totals[name][0] += queries
                    totals[name][1] += hits
                row['pods'][pod] = pod_row
            row['summary'] = {name: self.ratio(*values) for name, values in totals.items()}
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            row.update(state='unavailable', reason=str(error), pods={}, summary={}, undefined_rates=[])
        self.report['measurements'].append(row)
        self.report['undefined_rates'].extend(dict(phase=row['phase'], scope_id=row['scope_id'], scope=name,
                                                   reason='zero_queries') for name in row['undefined_rates'])
        self.save()
        # Native formatting turns 0/0 into 0.00%. Keep the real counters but
        # leave those rates undefined instead of emitting a fabricated ratio.
        if row['state'] == 'complete' and not row['undefined_rates']:
            self.original_calculate(*counters)

    def finish(self, native_completed=True):
        if self.original_fetch is not None:
            self.probe_module._fetch_metrics = self.original_fetch
        if self.report['configured']:
            failures = [row['reason'] for row in self.report['measurements'] if row['state'] != 'complete']
            complete = native_completed and bool(self.report['measurements']) and len(self.raw_snapshots) == 2 * len(self.report['measurements'])
            self.report.update(state='complete' if complete and not failures else 'unavailable',
                               reason='cache counters captured; this is not an SLA verdict' if complete and not failures
                               else '; '.join(failures) or 'native execution ended without complete cache counter pairs')
        self.report['native_execution_completed'] = native_completed
        self.save()


def validate_strict_cold_arguments(arguments):
    ratio = str(option(arguments, "--repeat_rate", "0")).strip()
    repeat_rate = float(ratio[:-1]) / 100 if ratio.endswith("%") else float(ratio)
    if (option(arguments, "--dataset_type", "normal") != "normal" or repeat_rate != 0
            or "--prefix_test" in arguments or "--test_accuracy" in arguments
            or option(arguments, "--dataset", "none") != "none"):
        raise ValueError("strict cold cache requires generated normal performance data with a zero prefix ratio")


class _CacheSalt:
    """Assign a new salt to each managed benchmark call's private API config."""

    def __init__(self):
        self.last_salt = None

    def set_for_round(self):
        path = Path('temp_api.py')
        if path.is_symlink() or not path.is_file():
            raise ValueError("cache isolation needs a generated, private API config")
        source = path.read_text(encoding='utf-8')
        tree = ast.parse(source)
        candidates = [node.value for node in ast.walk(tree)
                      if isinstance(node, ast.keyword) and node.arg == 'generation_kwargs']
        if (len(candidates) != 1 or not isinstance(candidates[0], ast.Call)
                or not isinstance(candidates[0].func, ast.Name) or candidates[0].func.id != 'dict'
                or candidates[0].args or source.count('generation_kwargs=dict(') != 1):
            raise ValueError("cache isolation cannot identify the generation_kwargs dictionary")
        keywords = [node for node in candidates[0].keywords if node.arg == 'cache_salt']
        salt = uuid.uuid4().hex
        before = file_digest(path)
        if keywords:
            if (len(keywords) != 1 or self.last_salt is None
                    or ast.literal_eval(keywords[0].value) != self.last_salt):
                raise ValueError("cache isolation found an unowned cache_salt")
            old = 'cache_salt=' + repr(self.last_salt)
            if source.count(old) != 1:
                raise ValueError("cache isolation found unexpected cache_salt formatting")
            source = source.replace(old, 'cache_salt=' + repr(salt), 1)
        else:
            source = source.replace('generation_kwargs=dict(', 'generation_kwargs=dict(cache_salt=' + repr(salt) + ', ', 1)
        path.write_text(source, encoding='utf-8')
        self.last_salt = salt
        return dict(cache_salt=salt, generated_api_file=str(path.resolve()),
                    original_sha256=before, sha256=file_digest(path))


class _StrictColdCacheHooks:
    """Retain managed cold-cache behavior outside the unmodified native tree.

    Only newly generated private datasets and generated API configuration are
    changed. Source modules stay untouched. A fresh salt is written before each
    benchmark call, and actual Prefill counters still decide cold-cache status.
    """

    def __init__(self, namespace, controller):
        self.namespace, self.controller = namespace, controller
        self.original_create = namespace['create_gsm8k_dataset']
        self.cache_salt = _CacheSalt()
        self.before = None
        self.dataset = None

    @staticmethod
    def unique_prompt(tokenizer, text, index):
        original = tokenizer.encode(text, add_special_tokens=False)
        marker = "#%08x\n" % index
        prefix = tokenizer.encode(marker, add_special_tokens=False)
        target = len(original)
        if not prefix or len(prefix) >= target:
            raise ValueError("strict cold cache input is too short for a unique prompt prefix")
        tokens = prefix + original[:target - len(prefix)]
        for _ in range(4):
            result = tokenizer.decode(tokens, skip_special_tokens=True)
            encoded = tokenizer.encode(result, add_special_tokens=False)
            if len(encoded) == target and result.startswith(marker):
                return result
            if not result.startswith(marker) or not encoded:
                break
            tokens = (encoded + original * ((target // len(original)) + 1))[:target]
        raise ValueError("strict cold cache dataset did not preserve its unique prefix and token budget")

    def create_dataset(self, *args, **kwargs):
        parameters = inspect.signature(self.original_create).bind(*args, **kwargs).arguments
        prefix_path, dataset_path = self.original_create(*args, **kwargs)
        source = Path(dataset_path)
        directory = Path(self.namespace['DATASET_PATH']).resolve()
        if (source.is_symlink() or source.resolve().parent != directory or not source.is_file()
                or prefix_path or parameters.get('dataset_type') != 'normal'):
            raise ValueError("strict cold cache needs a newly generated normal dataset in its private profile")
        tokenizer = self.namespace['AutoTokenizer'].from_pretrained(parameters['model_path'])
        before = file_digest(source)
        temporary = source.with_name(source.name + '.cold-' + uuid.uuid4().hex + '.tmp')
        count = 0
        with source.open('r', encoding='utf-8') as original, temporary.open('x', encoding='utf-8', newline='\n') as output:
            for raw in original:
                if not raw.strip():
                    continue
                row = json.loads(raw)
                if not isinstance(row, dict) or not isinstance(row.get('question'), str):
                    raise ValueError("strict cold cache dataset row lacks a question")
                row['question'] = self.unique_prompt(tokenizer, row['question'], count)
                output.write(json.dumps(row, ensure_ascii=False) + '\n')
                count += 1
            output.flush()
            os.fsync(output.fileno())
        if count != int(parameters['data_num']) or count < 1:
            raise ValueError("strict cold cache dataset is incomplete")
        os.replace(temporary, source)
        self.dataset = dict(state='ready', path=str(source), rows=count,
                            original_sha256=before, sha256=file_digest(source),
                            unique_prefix='per-row hexadecimal identity before sampled text',
                            token_budget='preserved from each native-generated row')
        self.controller.report['strict_cold_dataset'] = self.dataset
        self.controller.save()
        return prefix_path, dataset_path

    def start_round(self, scope):
        if not self.dataset or self.dataset.get('state') != 'ready':
            raise ValueError("strict cold cache dataset was not independently prepared")
        scope['strict_cold_request'] = dict(self.cache_salt.set_for_round(),
                                           dataset_sha256=self.dataset['sha256'])
        self.before = self.controller.snapshot(self.controller.endpoints)

    def finish_round(self):
        after = self.controller.snapshot(self.controller.endpoints)
        self.controller.calculate(*self.before, *after)
        self.before = None


def _run_native_with_cache_metrics(native_script, evidence_dir, scopes=None):
    """Bind optional-metrics hooks before the known native main guard runs.

    Only this in-memory namespace is adapted. Native files and output streams
    are untouched. Custom wrappers without the native hook functions retain
    the original runpy path; unexpected layouts fail before model requests.
    """
    path = Path(native_script)
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    required = {'get_pod_metrics_info', 'cal_prefix_hit_info'}
    if not required.intersection(names):
        return False
    if not required.issubset(names):
        raise ValueError('incomplete native optional cache metrics hook interface')
    guards = [node for node in tree.body if isinstance(node, ast.If)
              and ast.dump(node.test) == ast.dump(ast.parse("__name__ == '__main__'", mode='eval').body)]
    if len(guards) != 1 or tree.body[-1] is not guards[0] or guards[0].orelse:
        raise ValueError('unsupported native main layout for optional cache metrics hooks')
    guard = guards[0]
    tree.body = tree.body[:-1]
    module = types.ModuleType('__main__')
    namespace = module.__dict__
    namespace.update(__file__=str(path), __package__='', __cached__=None, __spec__=None)
    previous_main = sys.modules.get('__main__')
    original_argv = list(sys.argv)
    strict_cold = "--strict_cold_cache" in original_argv
    controller = None
    native_completed = False
    sys.modules['__main__'] = module
    try:
        exec(compile(tree, str(path), 'exec'), namespace)
        controller = _CacheMetricsCapture(namespace, evidence_dir, scopes)
        if strict_cold:
            validate_strict_cold_arguments(original_argv[1:])
            prefill_url = namespace.get("PREFILL_RANK_WARMUP_URL", "").strip()
            endpoints = controller.endpoints
            prefill = urlsplit(prefill_url).netloc if prefill_url else (endpoints[0] if len(endpoints) == 1 else "")
            if prefill not in endpoints:
                raise ValueError("strict cold cache needs a Prefill metrics endpoint in POD_INFO")
            controller.report["strict_cold_prefill_endpoint"] = prefill
            namespace["_STRICT_COLD_CACHE_MANAGED"] = True
            hooks = _StrictColdCacheHooks(namespace, controller)
            namespace['create_gsm8k_dataset'] = hooks.create_dataset
            namespace['_AUTOMATION_STRICT_COLD_HOOKS'] = hooks
            # This option belongs to automation, not to the upstream parser.
            sys.argv = [token for token in original_argv if token != '--strict_cold_cache']
        namespace['get_pod_metrics_info'] = controller.snapshot
        namespace['cal_prefix_hit_info'] = controller.calculate
        warmup_url = namespace.get('PREFILL_RANK_WARMUP_URL', '')
        if warmup_url and "--prefix_test" in sys.argv:
            from aisbench_prefill_warmup import warm_prefill_ranks

            native_prepare = namespace['generate_test_dataset']

            def prepare_dataset(src_file, dst_dir, *args, **kwargs):
                prepared = native_prepare(src_file, dst_dir, *args, **kwargs)
                if 'prefill_rank_warmup' in controller.report or namespace.get('test_accuracy'):
                    return prepared
                try:
                    warmup = warm_prefill_ranks(
                        warmup_url, src_file, namespace['MODEL_NAME'], namespace['dp'],
                        api_key=namespace.get('API_KEY', ''),
                        enable_thinking=namespace.get('enable_think', False),
                    )
                except Exception as error:
                    evidence = getattr(error, 'warmup_evidence', {})
                    controller.report['prefill_rank_warmup'] = (
                        dict(evidence) if isinstance(evidence, dict) and evidence
                        else {'state': 'failed', 'reason': str(error)})
                    controller.save()
                    raise
                controller.report['prefill_rank_warmup'] = warmup
                controller.save()
                if warmup['state'] == 'pass':
                    console_message(f"Prefill warmup verified routing to {len(warmup['ranks'])}/{namespace['dp']} DP ranks")
                else:
                    console_message("Prefill directed warmup skipped: generated shared prefixes are empty; extra requests=0")
                return prepared

            namespace['generate_test_dataset'] = prepare_dataset
        controller.observe_probes()
        tree.body = [guard]
        exec(compile(tree, str(path), 'exec'), namespace)
        native_completed = True
    finally:
        try:
            if controller is not None:
                controller.finish(native_completed)
        finally:
            sys.argv = original_argv
            if previous_main is None:
                sys.modules.pop('__main__', None)
            else:
                sys.modules['__main__'] = previous_main
    return True


def generated_zero_prefix(arguments):
    return (option(arguments, "--dataset_type", "normal") == "prefix_cache"
            and option(arguments, "--dataset", "none") == "none"
            and "--test_accuracy" not in arguments
            and float(str(option(arguments, "--repeat_rate", "0")).strip().rstrip("%")) == 0)


def _child(native_root, evidence_dir, arguments, native_script, source_root=None, *,
           isolate_generated_normal=False, isolate_zero_prefix=False):
    native_root, evidence_dir = Path(native_root).resolve(), Path(evidence_dir).resolve()
    if "--strict_cold_cache" in arguments:
        validate_strict_cold_arguments(arguments)
    os.chdir(native_root)
    sys.path.insert(0, str(native_root))
    sys.dont_write_bytecode = True
    if os.name == "posix":
        def terminate_child(signum, frame):
            for process in list(_ACTIVE_PROCESSES):
                stop_process(process)
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, terminate_child)
    scopes = []
    source_root = Path(source_root or native_root).resolve()
    generation_template = restore_generation_template(native_root, evidence_dir, source_root, arguments)
    arguments, accuracy_dataset = prepare_accuracy_dataset(native_root, evidence_dir, arguments, source_root)
    accuracy = "--test_accuracy" in arguments
    strict_cold = "--strict_cold_cache" in arguments
    isolate_peak_inputs = (isolate_generated_normal and not accuracy and not strict_cold
                           and (option(arguments, "--dataset_type", "normal") == "normal"
                                or (isolate_zero_prefix and generated_zero_prefix(arguments)))
                           and option(arguments, "--dataset", "none") == "none")
    dataset_profile = configure_dataset_profile(native_root, evidence_dir, arguments,
                                               source_root, fresh=isolate_peak_inputs)
    peak_salt = _CacheSalt() if dataset_profile.get("native_cache_reuse") == PEAK_PRIVATE_DATASET else None
    original_run = subprocess.run
    is_prefix = option(arguments, "--dataset_type", "normal") == "prefix_cache" and "--prefix_test" in arguments

    def observed_run(command, *positional, **keywords):
        is_benchmark = isinstance(command, str) and re.search(r"(^|[\s;&])ais_bench\b", command)
        if not is_benchmark:
            return original_run(command, *positional, **keywords)
        index = len(scopes) + 1
        scope_id = "scope_%03d" % index
        root = evidence_dir / scope_id
        root.mkdir(exist_ok=False)
        artifacts = root / "artifacts"
        artifacts.mkdir()
        phase = "prefix" if is_prefix and index == 1 else "main"
        original_command = command
        command, measurement_profile = measurement_command(command, phase, accuracy)
        scope = dict(scope_id=scope_id, phase=phase, state="running", reason="", return_code=None,
                     raw_row={}, result_csv=str(root / "aisbench_result.csv"),
                     stdout_log=str(root / "stdout.raw.log"), stderr_log=str(root / "stderr.raw.log"),
                     artifact_dir=str(root / "artifacts"), accuracy=accuracy,
                     test_type=option(arguments, "--test_type", "stream"), test_accuracy=accuracy,
                     started_at=time.time())
        scope.update(measurement_profile)
        scope["dataset_profile"] = {key: dataset_profile.get(key) for key in ("mode", "fingerprint", "directory")}
        scope["generation_template"] = {key: generation_template.get(key) for key in
                                        ("state", "action", "original_sha256", "patched_sha256", "evidence_file")}
        if accuracy_dataset:
            scope["accuracy_dataset"] = accuracy_dataset
        scope["planned_requests"] = (
            int(option(arguments, "--dp", "1")) * int(option(arguments, "--prefix_num", "1"))
            if phase == "prefix" else option(arguments, "--data_num"))
        scope.update(planned_source="cli_unverified", planned_verified=False)
        try:
            config = importlib.import_module("config")
            dataset = Path(config.WORK_PATH) / "ais_bench/datasets/gsm8k/test.jsonl"
            if dataset.is_file():
                with dataset.open("rb") as data:
                    scope["planned_requests"] = sum(bool(line.strip()) for line in data)
                scope.update(planned_source="dataset_rows", planned_verified=True)
                dataset_copy = artifacts / "dataset.jsonl"
                shutil.copyfile(dataset, dataset_copy)
                scope.update(dataset_file=str(dataset_copy), dataset_rows=scope["planned_requests"])
                scope.update(dataset_source_file=str(dataset.resolve()),
                             dataset_source_size=dataset.stat().st_size,
                             dataset_source_mtime_ns=dataset.stat().st_mtime_ns)
        except (AttributeError, OSError, ImportError):
            pass
        scopes.append(scope)
        console_message("AISBENCH_SCOPE_START " + json.dumps({"scope_id": scope_id, "phase": phase}))
        atomic_json(evidence_dir / "scopes.json", scopes)
        # Bash pipefail repairs shell pipeline status at runtime; no native file changes.
        command, split_streams = split_native_pipeline(command)
        scope.update(instrumentation_version="native-scope-v1",
                     stream_profile="upstream-tee-split-v1" if split_streams else "original-command-v1",
                     original_command=original_command, effective_command=command)
        if os.name == "posix" and keywords.get("shell"):
            command = "set -o pipefail; " + command
            executable = "/bin/bash"
        else:
            executable = keywords.get("executable")
        cold_hooks = None
        if strict_cold:
            native_namespace = vars(sys.modules['__main__'])
            cold_hooks = native_namespace.get('_AUTOMATION_STRICT_COLD_HOOKS')
            if not isinstance(cold_hooks, _StrictColdCacheHooks):
                raise ValueError("strict cold cache round requires managed request-isolation hooks")
            cold_hooks.start_round(scope)
        try:
            if peak_salt is not None and phase == "main":
                source_file = scope.get("dataset_source_file")
                if (not source_file or Path(source_file).parent != Path(dataset_profile["directory"])
                        or scope["planned_requests"] != int(option(arguments, "--data_num", "8192"))):
                    raise ValueError("generated peak dataset is missing, incomplete, or outside its trial directory")
                scope["peak_cache_isolation"] = dict(peak_salt.set_for_round(),
                                                     dataset_sha256=file_digest(scope["dataset_file"]))
                atomic_json(evidence_dir / "scopes.json", scopes)
            rc, _ = stream_process(command, native_root, scope["stdout_log"], scope["stderr_log"],
                                   echo=True, group=True, shell=keywords.get("shell", False),
                                   tee_paths=[native_root / name for name in ("aisbench.log", "aisbench_all.log")] if split_streams else (),
                                   chunk_index=root / "stream_chunks.jsonl",
                                   **({"executable": executable} if executable else {}))
            if cold_hooks is not None:
                cold_hooks.finish_round()
        except BaseException as error:
            scope.update(state="ERROR", reason="scope output/execution failure: " + str(error), return_code=1)
            atomic_json(evidence_dir / "scopes.json", scopes)
            raise
        scope.update(return_code=rc, ended_at=time.time())
        parser_log = root / "parser.log"
        with parser_log.open("w", encoding="utf-8") as parsed:
            for stream in ("stdout_log", "stderr_log"):
                with Path(scope[stream]).open("r", encoding="utf-8", errors="replace") as raw:
                    shutil.copyfileobj(raw, parsed, length=65536)
                parsed.write("\n")
        stage = scope["measurement_stage"]
        scope.update(success_requests=request_count_file(parser_log, "Success Requests", stage),
                     failed_requests=request_count_file(parser_log, "Failed Requests", stage))
        artifacts = root / "artifacts"
        artifacts.mkdir(exist_ok=True)
        experiment = []
        with parser_log.open("r", encoding="utf-8") as parsed:
            for line in parsed:
                match = re.search(r"Current exp folder:\s*(.+)", re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line))
                if match:
                    experiment = [match.group(1)]
        if experiment:
            source = Path(experiment[-1].strip()).resolve()
            config = importlib.import_module("config")
            output_root = Path(config.OUTPUT_DIR).resolve()
            if source != output_root and output_root in source.parents and source.is_dir():
                # Reject links before traversing any artifact tree.
                if any(path.is_symlink() for path in source.rglob("*")):
                    raise ValueError("scope artifact contains a symlink")
                shutil.copytree(source, artifacts / "experiment")
                scope["experiment_dir"] = str(source)
        if accuracy:
            scope["accuracy_results"] = [str(path) for path in artifacts.rglob("*")
                                         if path.is_file() and path.suffix.lower() in {".json", ".jsonl", ".csv"}]
        try:
            npu = int(option(arguments, "--npu_num", "1"))
            rr = "0" if phase == "prefix" else option(arguments, "--request_rate", "0")
            if stage == "stable" and not accuracy:
                capture = read_stage_result(root, stage, npu, rr, option(arguments, "--repeat_rate", "0"),
                                            test_type=option(arguments, "--test_type", "stream"))
                row = capture["row"]
                scope.update(full_counts=capture["full_counts"], measurement=capture["measurement"],
                             stage_counts=capture["counts"], parser_profile="official-stage-artifacts-v1")
                scope["counts"] = dict(capture["counts"], planned=scope["planned_requests"],
                                       planned_verified=scope["planned_verified"],
                                       planned_source=scope["planned_source"])
                # Terminal counters remain independent evidence, not substitutes
                # for missing official stage counters or full request details.
                if (scope["success_requests"] != capture["counts"]["success"]
                        or scope["failed_requests"] != capture["counts"]["failed"]):
                    raise ValueError("stable terminal request counters differ from official stage statistics")
            else:
                save_file = importlib.import_module("save_file")
                save_file.open = streaming_native_open
                scope["parser_profile"] = "upstream-get-data-iterator-v1"
                row, _ = save_file.get_data(str(parser_log), rr, npu, option(arguments, "--repeat_rate", "0"))
            with Path(scope["result_csv"]).open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(row))
                writer.writeheader()
                writer.writerow(row)
            scope["raw_row"] = row
        except Exception as error:
            scope["parse_error"] = str(error)
        collect_subtask_diagnostics(scope, parser_log)
        artifact_manifest(root)
        atomic_json(root / "scope.json", scope)
        atomic_json(evidence_dir / "scopes.json", scopes)
        console_message("AISBENCH_SCOPE_END " + json.dumps({"scope_id": scope_id, "phase": phase, "return_code": rc}))
        if rc and keywords.get("check"):
            raise subprocess.CalledProcessError(rc, command)
        return subprocess.CompletedProcess(command, rc)

    subprocess.run = observed_run
    sys.argv = [str(native_script)] + list(arguments)
    try:
        instrumented = (is_prefix or strict_cold) and _run_native_with_cache_metrics(native_script, evidence_dir, scopes)
        if not instrumented:
            if strict_cold:
                raise ValueError("strict cold cache requires the native cache metrics hooks")
            runpy.run_path(str(native_script), run_name="__main__")
    finally:
        subprocess.run = original_run
        atomic_json(evidence_dir / "scopes.json", scopes)


def verify_cold_cache(scope, cache_metrics):
    prefill = cache_metrics.get("strict_cold_prefill_endpoint", "")
    row = next((item for item in cache_metrics.get("measurements", [])
                if item.get("scope_id") == scope["scope_id"] and item.get("phase") == "main"), {})
    counters = row.get("pods", {}).get(prefill, {}).get("summary", {})
    normal, external = counters.get("normal", {}), counters.get("external", {})
    evidence = dict(prefill_endpoint=prefill, normal=normal, external=external)
    if row.get("state") != "complete" or not normal or not external or not normal.get("queries"):
        evidence.update(state="unavailable", reason=row.get("reason") or "missing Prefill cache query deltas")
    elif normal["hits"] or external["hits"]:
        evidence.update(state="hit", reason="Prefill recorded cache hits during the strict cold scope")
    else:
        evidence.update(state="verified", reason="")
    scope["strict_cold_cache"] = evidence
    if evidence["state"] != "verified" and scope["state"] == "PASS":
        scope.update(state="INVALID", reason=evidence["reason"])


def execute_native(native_root, evidence_dir, arguments, *, timeout=1800, failed_req_limit=0,
                   python_bin=None, native_script=None, echo=True, isolate_generated_normal=False, isolate_zero_prefix=False):
    started_monotonic = time.monotonic()
    if not math.isfinite(float(timeout)) or float(timeout) <= 0:
        raise ValueError("trial timeout must be a finite positive number")
    if not isinstance(failed_req_limit, int) or isinstance(failed_req_limit, bool) or failed_req_limit < 0:
        raise ValueError("failed request limit must be a nonnegative integer")
    native_root = Path(native_root).resolve()
    evidence_dir = Path(evidence_dir).resolve()
    native_script = Path(native_script or native_root / "aisbench_test.py").resolve()
    # Creating evidence in native would violate the upstream boundary.
    if evidence_dir == native_root or native_root in evidence_dir.parents:
        raise ValueError("evidence directory must be outside native source")
    evidence_dir.mkdir(parents=True, exist_ok=False)
    working_root = evidence_dir / "native_runtime"
    working_script = working_root / native_script.name
    trial_id = evidence_dir.name
    report = dict(schema_version=1, trial_id=trial_id, state="running", reason="", return_code=None,
                  timed_out=False, scopes=[], main_scopes=[], raw_row={}, selected_scope_id="",
                  stdout_log=str(evidence_dir / "stdout.raw.log"),
                  stderr_log=str(evidence_dir / "stderr.raw.log"), started_at=time.time())
    report["requested"] = {name: option(arguments, "--" + name) for name in (
        "input_len", "output_len", "concurrency", "data_num", "request_rate", "repeat", "npu_num",
        "dataset_type", "prefix_num", "repeat_rate", "seed", "dp", "dataset")}
    atomic_json(evidence_dir / "evaluation.json", report)
    command = [python_bin or sys.executable, str(Path(__file__).resolve()), "--_child",
               "--native-root", str(working_root), "--evidence-dir", str(evidence_dir),
               "--source-root", str(native_root),
               "--native-script", str(working_script)]
    if isolate_generated_normal:
        command.append("--_isolate-generated-normal")
    if isolate_zero_prefix:
        command.append("--_isolate-zero-prefix")
    command.extend(["--", *map(str, arguments)])
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    try:
        working_root.mkdir()
        # Run only a private source copy, even for the independent host CLI.
        for source in native_root.iterdir():
            if source.is_file() and not source.is_symlink() and source.suffix in {".py", ".jsonl"}:
                shutil.copy2(source, working_root / source.name)
        if not working_script.exists():
            shutil.copy2(native_script, working_script)
        remaining = float(timeout) - (time.monotonic() - started_monotonic)
        if remaining <= 0:
            raise TimeoutError("trial preparation exhausted its time budget")
        rc, timed_out = stream_process(command, working_root, report["stdout_log"], report["stderr_log"],
                                       timeout=remaining, echo=echo, env=environment)
        report.update(return_code=rc, timed_out=timed_out)
        cache_file = evidence_dir / 'cache_metrics.json'
        if cache_file.is_file():
            report['cache_metrics'] = json.loads(cache_file.read_text(encoding='utf-8'))
            report['cache_metrics']['evidence_file'] = str(cache_file)
            if report['cache_metrics'].get('state') == 'configured':
                report['cache_metrics'].update(state='unavailable',
                    reason='native execution ended without completed cache counter evidence')
        generation_file = evidence_dir / "generation_template.json"
        if generation_file.is_file():
            report["generation_template"] = json.loads(generation_file.read_text(encoding="utf-8"))
        profile_file = evidence_dir / "dataset_profile.json"
        if profile_file.is_file():
            report["dataset_profile"] = json.loads(profile_file.read_text(encoding="utf-8"))
        accuracy_file = evidence_dir / "accuracy_dataset.json"
        if accuracy_file.is_file():
            report["accuracy_dataset"] = json.loads(accuracy_file.read_text(encoding="utf-8"))
        scopes_path = evidence_dir / "scopes.json"
        scopes = json.loads(scopes_path.read_text(encoding="utf-8")) if scopes_path.exists() else []
        # Compatibility for standalone native-like wrappers that do not launch ais_bench.
        peak_isolation_expected = report.get("dataset_profile", {}).get("native_cache_reuse") == PEAK_PRIVATE_DATASET
        if not scopes and rc == 0 and not peak_isolation_expected and (working_root / "aisbench_result.csv").is_file():
            csv_path = evidence_dir / "aisbench_result.csv"
            shutil.copy2(working_root / "aisbench_result.csv", csv_path)
            scopes = [dict(scope_id="scope_001", phase="main", return_code=rc, result_csv=str(csv_path),
                           stdout_log=report["stdout_log"], stderr_log=report["stderr_log"], raw_row={},
                           artifact_dir="", accuracy="--test_accuracy" in arguments,
                           success_requests=request_count_file(report["stdout_log"], "Success Requests"),
                           failed_requests=request_count_file(report["stdout_log"], "Failed Requests"))]
        test_type = option(arguments, "--test_type", "stream")
        scopes = [classify_scope(scope, failed_req_limit, test_type) for scope in scopes]
        for scope in scopes:
            scope.update(source_csv=scope.get("result_csv", ""), test_type=test_type,
                         test_accuracy=bool(scope.get("accuracy")))
            scope["counts"] = dict(planned=scope.get("planned_requests", option(arguments, "--data_num")),
                                  total=scope.get("raw_row", {}).get("total_req"),
                                  success=scope.get("success_requests"), failed=scope.get("failed_requests"),
                                  cancelled=(scope.get("stage_counts", {}).get("cancelled")
                                             if scope.get("measurement_stage") == "stable" else None),
                                  attempts=None)
            scope["counts"].update(planned_source=scope.get("planned_source", "cli_unverified"),
                                   planned_verified=scope.get("planned_verified", False))
        main = [scope for scope in scopes if scope["phase"] == "main"]
        if "--strict_cold_cache" in arguments:
            for scope in main:
                verify_cold_cache(scope, report.get("cache_metrics", {}))
        report.update(scopes=scopes, main_scopes=main)
        if rc or timed_out:
            report.update(state="ERROR", reason="trial timed out" if timed_out else "native process exited " + str(rc))
            if not timed_out and report.get("generation_template", {}).get("state") == "invalid":
                report["reason"] = "generation template compatibility rejected: " + report["generation_template"]["reason"]
            if report.get("accuracy_dataset", {}).get("state") == "invalid":
                report["reason"] = report["accuracy_dataset"]["reason"]
            if not timed_out and peak_isolation_expected:
                failure = next((scope for scope in scopes
                                if scope["state"] == "ERROR" and not scope.get("peak_cache_isolation")), None)
                if failure is not None:
                    report["reason"] = failure["reason"]
        elif not main:
            report.update(state="INVALID", reason="no main measurement scope")
        else:
            # Prefix preparation errors also invalidate this invocation.
            priorities = {"ERROR": 4, "INVALID": 3, "REQUEST_ERROR": 2, "PASS": 0}
            worst = max(scopes, key=lambda item: priorities.get(item["state"], 5))
            report.update(state=worst["state"], reason=worst["reason"])
            report["raw_row"] = main[-1].get("raw_row", {})
            report["selected_scope_id"] = main[-1]["scope_id"]
            report["measurement_stage"] = main[-1].get("measurement_stage", "total")
            report["summarizer"] = main[-1].get("summarizer", "default_perf")
        for scope in scopes:
            scope_file = evidence_dir / scope["scope_id"] / "scope.json"
            if scope_file.parent.is_dir():
                atomic_json(scope_file, scope)
    except BaseException as error:
        report.update(state="ERROR", reason=type(error).__name__ + ": " + str(error))
        if isinstance(error, TimeoutError):
            report["timed_out"] = True
        if report["return_code"] is None:
            report["return_code"] = 1
        atomic_json(evidence_dir / "evaluation.json", report)
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
    report.update(ended_at=time.time())
    atomic_json(evidence_dir / "evaluation.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--native-root", required=True)
    parser.add_argument("--evidence-dir", required=True)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("--failed-req-limit", type=int, default=0)
    parser.add_argument("--native-script")
    parser.add_argument("--source-root", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="print full machine-readable report; default prints a concise summary")
    parser.add_argument("--_child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_isolate-generated-normal", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_isolate-zero-prefix", action="store_true", help=argparse.SUPPRESS)
    args, arguments = parser.parse_known_args()
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    if args._child:
        _child(args.native_root, args.evidence_dir, arguments,
               Path(args.native_script or Path(args.native_root) / "aisbench_test.py"), args.source_root,
               isolate_generated_normal=args._isolate_generated_normal, isolate_zero_prefix=args._isolate_zero_prefix)
        return 0
    if not args.timeout > 0 or args.failed_req_limit < 0:
        parser.error("timeout must be positive and failed-req-limit nonnegative")
    console_message("AISBench trial starting; raw streams are saved under " + str(args.evidence_dir))
    result = execute_native(args.native_root, args.evidence_dir, arguments,
                            timeout=args.timeout, failed_req_limit=args.failed_req_limit,
                            native_script=args.native_script, echo=True)
    console_message("AISBench trial finished: state=" + result['state'] + ", main_scopes="
          + str(len(result.get('main_scopes', []))) + "; evidence="
          + str(Path(args.evidence_dir) / 'evaluation.json'))
    if args.json:
        console_message(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] == "PASS" else (1 if result["state"] == "ERROR" else 2)


if __name__ == "__main__":
    sys.exit(main())
