"""Read upstream result CSVs by name and preserve the add-on summary schema."""
from __future__ import annotations

import argparse
import csv
import io
import math
import json
import re
import hashlib
import sys
from datetime import datetime
from decimal import Decimal, DecimalException, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import Any, Mapping, Sequence
from aisbench_artifact_archive import path_is_relative_to
from aisbench_configuration import PEAK_SLA_COLUMNS


CANONICAL_COLUMNS = (
    "current_time", "input_len", "output_len", "total_req", "max_cc", "cc", "rr",
    "TTFT avg", "TTFT P90", "TPOT avg", "TPOT SLO_P90", "E2E_time",
    "output_throughput", "single_output_throughput", "E2E_throughput",
    "single_E2E_throughput", "qps", "qpm", "input_token_throughput",
    "prefill_token_throughput",
)
TOKEN_LATENCY_COLUMNS = ("TTFT avg", "TTFT P90", "TPOT avg", "TPOT SLO_P90")
NATIVE_SLA_COLUMNS = {
    column: (column.split()[0], statistic)
    for mode, statistic in (("p50", "Median"), ("p75", "P75"), ("p99", "P99"))
    for column in PEAK_SLA_COLUMNS[mode]
}
NATIVE_DISTRIBUTION_UNITS = {
    "E2EL": "ms",
    "TTFT": "ms",
    "TPOT": "ms",
    "ITL": "ms",
    "InputTokens": "",
    "OutputTokens": "",
    "OutputTokenThroughput": "token/s",
    "PrefillTokenThroughput": "token/s",
}
NATIVE_DISTRIBUTION_STATISTICS = ("Min", "Max", "Median", "P75", "P90", "P99")
SUMMARY_COLUMNS = ["scenario", *CANONICAL_COLUMNS, "repeat_rate", "status"]
PEAK_FINAL_STATES = {"peak", "peak_estimated", "peak_confirmed", "peak_capped", "peak_budget", "peak_unstable",
                     "peak_error", "peak_request_error", "peak_no_pass", "peak_cancelled"}
ROW_STATES = {"passed", "failed", "no_result", "peak_round", *PEAK_FINAL_STATES}
SUCCESS_STATES = {"passed", "peak", "peak_estimated", "peak_confirmed", "peak_capped"}
PERFORMANCE_COLUMNS = ("cc", *TOKEN_LATENCY_COLUMNS, "E2E_time", "output_throughput",
                       "single_output_throughput", "E2E_throughput", "single_E2E_throughput",
                       "qps", "qpm", "input_token_throughput", "prefill_token_throughput")

# Match the upstream parser's defaults per field. A partially parsed row must
# not become a passing result merely because its two average latencies exist.
FAILURE_SENTINELS = {
    **dict.fromkeys((
        "input_len", "output_len", "total_req", "max_cc", "cc", "TTFT avg",
        "TTFT P90", "TPOT avg", "TPOT SLO_P90", "E2E_time",
        "output_throughput", "single_output_throughput",
    ), 99999),
    **dict.fromkeys((
        "E2E_throughput", "single_E2E_throughput", "qps", "qpm",
        "input_token_throughput",
    ), 9999),
}


def project_result(row: Mapping[str, Any]) -> list[str]:
    missing = [name for name in CANONICAL_COLUMNS if name not in row or row[name] is None]
    if missing:
        raise ValueError("result CSV missing columns: " + ", ".join(missing))
    return [str(row[name]) for name in CANONICAL_COLUMNS]


def read_last_result(path: Path, test_type: str = "stream", test_accuracy: bool = False) -> dict[str, str]:
    if test_type not in ("stream", "text"):
        raise ValueError("test_type must be stream or text")
    last = None
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)):
            raise ValueError("result CSV contains duplicate column names")
        if not set(CANONICAL_COLUMNS).issubset(headers):
            missing = [name for name in CANONICAL_COLUMNS if name not in headers]
            raise ValueError("result CSV missing columns: " + ", ".join(missing))
        for row in reader:
            last = row
    if last is None:
        raise ValueError("result CSV has no data rows")
    if None in last:
        raise ValueError("result CSV has more data fields than header columns")
    project_result(last)
    return normalize_result(last, test_type=test_type, test_accuracy=test_accuracy)


def normalize_result(row: Mapping[str, Any], test_type: str = "stream", test_accuracy: bool = False) -> dict[str, str]:
    """Normalize one actual scope; never pool measurements from different runs."""
    if test_type not in ("stream", "text"):
        raise ValueError("test_type must be stream or text")
    project_result(row)
    last = {str(key): str(value) for key, value in row.items()}
    if not last["current_time"].strip():
        raise ValueError("result CSV missing current_time")
    if test_accuracy:
        # Native accuracy summaries can contain every performance sentinel.
        # The independent accuracy artifact is the evidence, not those values.
        return {**last, **dict.fromkeys(CANONICAL_COLUMNS[1:], "")}
    # Upstream uses 9999 when its global prefill throughput parser found no
    # value. The image's per-request PrefillTokenThroughput average has a
    # different denominator and cannot fill this global field.
    try:
        if float(last["prefill_token_throughput"]) == 9999:
            last["prefill_token_throughput"] = ""
    except (TypeError, ValueError):
        pass
    if not last["current_time"].strip():
        raise ValueError("result CSV missing current_time")
    text_latencies = set(TOKEN_LATENCY_COLUMNS) if test_type == "text" else set()
    optional_latencies = set(text_latencies)
    try:
        if float(last["output_len"]) <= 1:
            optional_latencies.update(TOKEN_LATENCY_COLUMNS[2:])
    except (TypeError, ValueError):
        pass  # The regular numeric checks below reject an invalid output_len.
    for name in CANONICAL_COLUMNS[1:]:
        if (name == "prefill_token_throughput" or name in optional_latencies) and not last[name].strip():
            last[name] = ""
            continue
        try:
            value = float(last[name])
        except (TypeError, ValueError) as error:
            raise ValueError(f"invalid or missing numeric result: {name}") from error
        if name in text_latencies:
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"invalid numeric result: {name}")
            last[name] = ""
            continue
        # An average output count <= 1 can mix zero-token and multi-token
        # requests. Preserve a real TPOT from those requests; only the native
        # missing-value sentinel is inapplicable at this average length.
        if name in optional_latencies and value == FAILURE_SENTINELS.get(name):
            last[name] = ""
            continue
        if not math.isfinite(value) or value < 0 or value == FAILURE_SENTINELS.get(name):
            raise ValueError(f"invalid numeric result or failure sentinel: {name}")
    return last


def validate_summary_row(row: Mapping[str, Any], *, accuracy: bool = False) -> None:
    """Validate the summary contract without inventing absent measurements."""
    if list(row) != SUMMARY_COLUMNS or row.get("status") not in ROW_STATES or not str(row.get("scenario", "")).strip():
        raise ValueError("invalid summary identity or schema")
    required = row["status"] in SUCCESS_STATES and not accuracy
    for name in CANONICAL_COLUMNS[1:] + ("repeat_rate",):
        text = str(row.get(name, "")).strip()
        if not text:
            if required and name not in (*TOKEN_LATENCY_COLUMNS, "prefill_token_throughput"):
                raise ValueError("missing summary measurement: " + name)
            continue
        try:
            value = float(text)
        except (ValueError, TypeError) as error:
            raise ValueError("invalid summary measurement: " + name) from error
        if not math.isfinite(value) or value < 0 or value == FAILURE_SENTINELS.get(name):
            raise ValueError("invalid summary measurement: " + name)
        if name in ("total_req", "max_cc") and value != int(value):
            raise ValueError("nonintegral summary count: " + name)
        if name == "repeat_rate" and value > 1:
            raise ValueError("invalid repeat rate")
        if accuracy and name in PERFORMANCE_COLUMNS:
            raise ValueError("accuracy cannot report performance measurements")


def scope_counts(scope: Mapping[str, Any]) -> dict[str, int | None]:
    counts = dict(scope.get("counts") or {})
    aliases = {"success": "success_requests", "failed": "failed_requests", "total": "total_requests",
               "planned": "planned_requests", "cancelled": "cancelled_requests", "attempts": "attempts"}
    result = {}
    for name, alias in aliases.items():
        raw = counts.get(name, scope.get(alias))
        if raw is None:
            result[name] = None
            continue
        if isinstance(raw, bool):
            raise ValueError("invalid scope request count")
        try:
            value = float(raw)
        except (ValueError, TypeError) as error:
            raise ValueError("invalid scope request count") from error
        if not math.isfinite(value) or value < 0 or value != int(value):
            raise ValueError("invalid scope request count")
        result[name] = int(value)
    return result


def _stage_number(value, unit="", *, integral=False):
    """Read an original AISBench value without discarding or guessing its unit."""
    if isinstance(value, bool):
        raise ValueError("boolean performance value")
    match = re.fullmatch(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)\s*", str(value))
    if not match:
        raise ValueError("invalid performance value: " + str(value))
    try:
        number = Decimal(match.group(1))
    except InvalidOperation as error:
        raise ValueError("invalid performance number") from error
    actual_unit = match.group(2)
    if unit == "ms" and actual_unit in {"ms", "s", "us", "µs", "μs"}:
        number *= {"ms": Decimal(1), "s": Decimal(1000), "us": Decimal(".001"),
                   "µs": Decimal(".001"), "μs": Decimal(".001")}[actual_unit]
    elif actual_unit != unit:
        raise ValueError("unexpected performance unit: expected " + repr(unit) + ", got " + repr(actual_unit))
    if not number.is_finite() or number < 0 or (integral and number != number.to_integral_value()):
        raise ValueError("nonfinite, negative or nonintegral performance value")
    return number


def _unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate original JSON field: " + key)
        result[key] = value
    return result


def _stage_owned(path, scope_dir):
    """Every selected source must be a regular file inside this exact scope."""
    scope_dir, path = Path(scope_dir).absolute(), Path(path).absolute()
    if not path_is_relative_to(path, scope_dir):
        raise ValueError("performance source is outside its scope")
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError("performance source or parent is linked")
        if parent == scope_dir:
            break
    if not path.is_file():
        raise ValueError("original performance source is missing: " + str(path))
    return path


def _full_request_counts(path):
    """Count final logical requests, including failures outside the stable window."""
    digest, identities = hashlib.sha256(), set()
    success = failed = 0
    with path.open("rb") as handle:
        for line in handle:
            digest.update(line)
            if not line.strip():
                continue
            row = json.loads(line, object_pairs_hook=_unique_json)
            if not isinstance(row, dict) or type(row.get("success")) is not bool:
                raise ValueError("original request detail lacks a final boolean success status")
            identity = row.get("id")
            if isinstance(identity, bool) or not isinstance(identity, (int, str)) or str(identity) == "":
                raise ValueError("original request detail lacks a logical request identity")
            if identity in identities:
                raise ValueError("duplicate logical request in original performance details")
            identities.add(identity)
            if row["success"]:
                success += 1
            else:
                failed += 1
    if not identities:
        raise ValueError("original request details contain no completed logical requests")
    return dict(total=success + failed, success=success, failed=failed, cancelled=0,
                verified=True, sha256=digest.hexdigest())


def read_stage_result(scope_dir, stage, npu_num, request_rate, repeat_rate,
                      current_time=None, test_type="stream"):
    """Project one explicit AISBench stage from its original CSV and JSON.

    The stable summarizer measures a subset. Its selected counters therefore
    remain separate from the complete logical-request evidence. No latency or
    throughput is recalculated from request details or a different stage.
    """
    if stage != "stable":
        raise ValueError("the original artifact projection requires stage=stable")
    if test_type not in {"stream", "text"}:
        raise ValueError("invalid performance test type")
    npu = _stage_number(npu_num, integral=True)
    rate, repeat = _stage_number(request_rate), _stage_number(repeat_rate)
    if npu <= 0 or repeat > 1:
        raise ValueError("invalid NPU divisor or prefix fraction")
    root = Path(scope_dir).absolute()
    performances = root / "artifacts" / "experiment" / "performances"
    candidates = []
    for path in performances.glob("*/*.csv"):
        _stage_owned(path, root)
        with path.open(encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), [])
        if "Performance Parameters" in header and "Stage" in header:
            candidates.append(path)
    if len(candidates) != 1:
        raise ValueError("expected exactly one original model/dataset performance result in this scope")
    performance = candidates[0]
    common_path = _stage_owned(performance.with_suffix(".json"), root)
    details_path = _stage_owned(performance.with_name(performance.stem + "_details.jsonl"), root)
    common = json.loads(common_path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_json)
    if not isinstance(common, dict):
        raise ValueError("invalid original common-metric document")

    def common_value(name, unit="", *, integral=False):
        stages = common.get(name)
        if not isinstance(stages, dict) or stage not in stages:
            raise ValueError("original common metric is missing selected stage: " + name)
        return _stage_number(stages[stage], unit, integral=integral)

    metrics, seen = {}, set()
    with performance.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or not {"Performance Parameters", "Stage", "Average", "P90", "N"}.issubset(fields):
            raise ValueError("invalid or ambiguous original performance CSV header")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("malformed original performance CSV row")
            key = (row["Performance Parameters"].strip(), row["Stage"].strip())
            if key in seen:
                raise ValueError("duplicate original performance metric and stage")
            seen.add(key)
            if key[1] == stage:
                metrics[key[0]] = row
    if not metrics:
        raise ValueError("no stable stage was formed; increase the number of requests or inspect the concurrency plot")
    counts = dict(total=int(common_value("Total Requests", integral=True)),
                  success=int(common_value("Success Requests", integral=True)),
                  failed=int(common_value("Failed Requests", integral=True)), cancelled=0)
    if counts["total"] <= 0 or counts["success"] <= 0 or counts["total"] != counts["success"] + counts["failed"]:
        raise ValueError("stable-stage request counters do not describe a usable measurement")
    full_counts = _full_request_counts(details_path)
    if any(counts[key] > full_counts[key] for key in ("total", "success", "failed")):
        raise ValueError("stable-stage counters exceed complete logical-request counters")

    def metric(name, column="Average", unit=""):
        if name not in metrics:
            raise ValueError("original stable performance metric is missing: " + name)
        count = _stage_number(metrics[name]["N"], integral=True)
        if count <= 0 or count > counts["success"]:
            raise ValueError("original stable metric has an invalid sample count: " + name)
        if name in {"E2EL", "InputTokens", "OutputTokens", "TTFT"} and count != counts["success"]:
            raise ValueError("original stable metric sample count differs from successful stable requests")
        return _stage_number(metrics[name][column], unit)

    duration = common_value("Benchmark Duration", "ms") / 1000
    if duration <= 0:
        raise ValueError("stable-stage duration must be positive")
    qps = common_value("Request Throughput", "req/s")
    output_tp = common_value("Output Token Throughput", "token/s")
    total_tp = common_value("Total Token Throughput", "token/s")
    output_len = metric("OutputTokens")
    row = dict(current_time=current_time or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               input_len=str(metric("InputTokens")), output_len=str(output_len),
               total_req=str(counts["total"]), max_cc=str(common_value("Max Concurrency", integral=True)),
               cc=str(common_value("Concurrency")), rr=str(rate),
               **{"TTFT avg": str(metric("TTFT", unit="ms")) if test_type == "stream" else "",
                  "TTFT P90": str(metric("TTFT", "P90", "ms")) if test_type == "stream" else "",
                  "TPOT avg": str(metric("TPOT", unit="ms")) if "TPOT" in metrics and test_type == "stream" else "",
                  "TPOT SLO_P90": str(metric("TPOT", "P90", "ms")) if "TPOT" in metrics and test_type == "stream" else ""},
               E2E_time=str(duration), output_throughput=str(output_tp), single_output_throughput=str(output_tp / npu),
               E2E_throughput=str(total_tp), single_E2E_throughput=str(total_tp / npu),
               qps=str(qps), qpm=str(qps * 60), input_token_throughput=str(common_value("Input Token Throughput", "token/s")),
               prefill_token_throughput=(str(common_value("Prefill Token Throughput", "token/s"))
                                         if isinstance(common.get("Prefill Token Throughput"), dict)
                                         and stage in common["Prefill Token Throughput"] else ""),
               repeat_rate=str(repeat), **{"E2EL avg": str(metric("E2EL", unit="ms")),
                                          "E2EL P90": str(metric("E2EL", "P90", "ms"))})
    if test_type == "stream" and output_len > 1 and "TPOT" not in metrics:
        raise ValueError("missing stable TPOT for a multi-token streaming measurement")
    row = normalize_result(row, test_type=test_type)
    sources = {}
    for name, path in (("performance", performance), ("common", common_path), ("details", details_path)):
        source_hash = full_counts["sha256"] if name == "details" else hashlib.sha256(path.read_bytes()).hexdigest()
        sources[name] = dict(path=path.relative_to(root).as_posix(), sha256=source_hash)
    full_counts["source"] = sources["details"]["path"]
    measurement = dict(schema_version=1, stage=stage, summarizer="stable_stage", sources=sources,
                       npu_num=int(npu), request_rate=str(rate), repeat_rate=str(repeat), test_type=test_type)
    return dict(row=row, counts=counts, full_counts=full_counts, measurement=measurement)


def validate_stable_scope(scope, base_dir=None):
    """Re-read original stage sources; metadata alone cannot certify a result."""
    if scope.get("measurement_stage") != "stable" or scope.get("summarizer") != "stable_stage":
        raise ValueError("stable measurement stage and summarizer identity differ")
    source = scope.get("source_csv") or scope.get("result_csv")
    if not source:
        raise ValueError("stable scope has no result CSV")
    path = Path(source)
    if not path.is_absolute():
        path = Path(base_dir or ".") / path
    if base_dir is not None and not path_is_relative_to(path.resolve(), Path(base_dir).resolve()):
        raise ValueError("stable scope is outside its output directory")
    root = path.absolute().parent
    _stage_owned(path, root)
    measurement = scope.get("measurement")
    if not isinstance(measurement, dict) or measurement.get("schema_version") != 1:
        raise ValueError("stable scope lacks original source metadata")
    row = read_last_result(path, str(scope.get("test_type", "stream")))
    actual = read_stage_result(root, "stable", measurement.get("npu_num"), measurement.get("request_rate"),
                               measurement.get("repeat_rate"), current_time=row["current_time"],
                               test_type=str(scope.get("test_type", "stream")))
    if measurement != actual["measurement"] or scope.get("full_counts") != actual["full_counts"]:
        raise ValueError("stable scope original sources or full request counters differ")
    counts = scope_counts(scope)
    if counts["total"] is None and isinstance(scope.get("stage_counts"), dict):
        counts = scope_counts(dict(counts=scope["stage_counts"]))
    for name in ("total", "success", "failed", "cancelled"):
        if counts[name] != actual["counts"][name]:
            raise ValueError("stable scope measured request counters differ: " + name)
    for name in (*CANONICAL_COLUMNS, "repeat_rate", "E2EL avg", "E2EL P90"):
        left, right = str(row.get(name, "")), str(actual["row"].get(name, ""))
        if left == right:
            continue
        try:
            equal = Decimal(left).is_finite() and Decimal(left) == Decimal(right)
        except InvalidOperation:
            equal = False
        if not equal:
            raise ValueError("stable scope projection differs from original stage: " + name)
    return actual["full_counts"]


def read_sla_percentiles(scope, base_dir, columns):
    """Read selected tail metrics from this main scope's original AISBench CSV."""
    requested = sorted(set(columns).intersection(NATIVE_SLA_COLUMNS))
    if not requested:
        return {}
    selected, header, evidence = _read_native_distribution(scope, base_dir, {"TTFT", "TPOT"}, streaming=True)
    if any(NATIVE_SLA_COLUMNS[column][1] not in header for column in requested):
        raise ValueError("missing or duplicate native SLA percentile columns")
    success = scope_counts(scope)["success"]
    values, samples = {}, {}
    for column in requested:
        metric, percentile = NATIVE_SLA_COLUMNS[column]
        if metric not in selected:
            raise ValueError("missing native SLA metric in the selected stage: " + metric)
        row = selected[metric]
        count = int(_stage_number(row["N"], integral=True))
        if not success or not 0 < count <= success or (metric == "TTFT" and count != success):
            raise ValueError("invalid native SLA sample count: " + metric)
        try:
            values[column] = str(_stage_number(row[percentile], "ms"))
        except DecimalException as error:
            raise ValueError("invalid native SLA value: " + metric) from error
        samples[column] = count
    return {"source": evidence, "stage": scope["measurement_stage"], "unit": "ms", "values": values, "samples": samples}


def read_merged_distribution(scope, base_dir):
    """Read available statistics for the measured stage of the original result."""
    selected, _, _ = _read_native_distribution(scope, base_dir)
    success = scope_counts(scope)["success"]
    values = {}
    for metric, row in selected.items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_ -]*", metric):
            continue
        try:
            count = _stage_number(row["N"], integral=True)
        except (ValueError, DecimalException):
            continue
        if not success or not 0 < count <= success:
            continue
        if metric in {"E2EL", "TTFT", "InputTokens", "OutputTokens"} and count != success:
            continue
        for statistic in NATIVE_DISTRIBUTION_STATISTICS:
            raw = row.get(statistic, "").strip()
            if not raw:
                continue
            # Standardize known metrics and preserve the units of custom metrics.
            unit = NATIVE_DISTRIBUTION_UNITS.get(metric)
            if unit is not None:
                try:
                    raw = str(_stage_number(raw, unit))
                except (ValueError, DecimalException):
                    continue
            elif not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?: [A-Za-zµμ/%]+)?", raw):
                continue
            values[f"{metric} {statistic}"] = raw
    return values


def _read_native_distribution(scope, base_dir, metrics=None, *, streaming=False):
    stage = scope.get("measurement_stage")
    if (scope.get("phase") != "main" or (streaming and scope.get("test_type", "stream") != "stream")
            or scope.get("test_accuracy", scope.get("accuracy", False))
            or {"default_perf": "total", "stable_stage": "stable"}.get(scope.get("summarizer")) != stage
            or stage not in {"total", "stable"}):
        label = "SLA percentiles require an identified main streaming measurement" if streaming else (
            "distribution statistics require an identified main measurement")
        raise ValueError(label)
    source = scope.get("source_csv") or scope.get("result_csv")
    if not source:
        raise ValueError("SLA scope is missing its result CSV")
    path = Path(source)
    if not path.is_absolute():
        path = Path(base_dir or ".") / path
    output_root = Path(base_dir or path.parent).absolute()
    if ".." in path.parts or not path_is_relative_to(path.resolve(), output_root.resolve()):
        raise ValueError("SLA percentile scope is outside its output directory")
    root = _stage_owned(path, output_root).parent
    tables = []
    for candidate in (root / "artifacts/experiment/performances").glob("*/*.csv"):
        raw = _stage_owned(candidate, root).read_bytes()
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        if "Performance Parameters" in (reader.fieldnames or []):
            tables.append((candidate, raw, reader.fieldnames, list(reader)))
    if len(tables) != 1:
        raise ValueError("expected one original performance CSV for SLA percentile selection")
    candidate, raw, header, rows = tables[0]
    digest = hashlib.sha256(raw).hexdigest()
    relative = candidate.relative_to(root).as_posix()
    evidence = {"path": relative, "sha256": digest}
    if stage == "stable":
        if evidence != ((scope.get("measurement") or {}).get("sources") or {}).get("performance"):
            raise ValueError("SLA percentile source differs from the stable measurement")
    else:
        manifest = _stage_owned(root / "artifact_manifest.json", root)
        files = json.loads(manifest.read_text(encoding="utf-8"))["files"]
        entries = [entry for entry in files if Path(entry["path"]).as_posix() == relative]
        if len(entries) != 1 or entries[0]["sha256"] != digest or entries[0]["size"] != len(raw):
            raise ValueError("SLA percentile source differs from the captured performance CSV")
    required = {"Performance Parameters", "Stage", "N"}
    if len(set(header)) != len(header) or not required.issubset(header):
        raise ValueError("missing or duplicate native SLA percentile columns")
    selected = {}
    for row in rows:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("malformed original performance CSV row")
        metric = row["Performance Parameters"].strip()
        if row["Stage"].strip() == stage and (metrics is None or metric in metrics):
            if metric in selected:
                raise ValueError("duplicate native SLA metric for the selected stage")
            selected[metric] = row
    return selected, header, evidence


def normalize_scope_row(scope: Mapping[str, Any], base_dir: Path | None = None) -> dict[str, str]:
    raw = scope.get("raw_row")
    test_type = str(scope.get("test_type", "stream"))
    accuracy = bool(scope.get("test_accuracy", scope.get("accuracy", False)))
    source = scope.get("source_csv") or scope.get("result_csv")
    if source:
        path = Path(str(source))
        if base_dir is not None and not path.is_absolute():
            path = base_dir / path
        if not path.is_file() or path.is_symlink():
            raise ValueError('scope original result is missing or linked')
        row = read_last_result(path, test_type, accuracy)
        if "sla_percentiles" in scope:
            saved = scope["sla_percentiles"]
            if not isinstance(saved, dict) or not isinstance(saved.get("values"), dict):
                raise ValueError("invalid SLA percentile evidence")
            actual = read_sla_percentiles(scope, base_dir, saved["values"])
            if not actual or actual != saved:
                raise ValueError("SLA percentile evidence differs from original performance CSV")
            row.update(actual["values"])
        return row
    if "sla_percentiles" in scope or not isinstance(raw, dict):
        raise ValueError("scope has no original result")
    return normalize_result(raw, test_type, accuracy)


def validate_peak_percentile_selection(best, scope, row, columns=None):
    """Bind a successful peak verdict to its selected native percentile evidence."""
    reported = (best.get("ttft_column"), best.get("tpot_column"))
    columns = reported if columns is None else columns
    native = set(columns).intersection(NATIVE_SLA_COLUMNS)
    if not native and not set(reported).intersection(NATIVE_SLA_COLUMNS) and "sla_percentiles" not in scope:
        return
    proof = scope.get("sla_percentiles", {}).get("values", {})
    if (columns != reported or not native or set(proof) != native
            or scope.get("metric_state") != "PASS"
            or not scope.get("scope_id") or scope["scope_id"] != best.get("selected_scope_id")
            or any(str(best.get(col, "")) != row.get(col) or row.get(col) != proof[col] for col in native)):
        raise ValueError("final peak SLA selection differs from the original percentile evidence")


def read_accuracy_scope(scope: Mapping[str, Any], base_dir: Path | None = None) -> dict[str, Any]:
    """Read accuracy artifacts independently from the unavailable perf columns.

    Keep dataset/metric identities. A percentage alone does not establish its
    numerator or denominator; never reconstruct those from a rounded score.
    """
    files = scope.get('accuracy_results')
    if not isinstance(files, list) or not files:
        raise ValueError('accuracy result artifacts are missing')
    metrics, predictions, artifacts, scored = {}, [], [], []
    numerator = denominator = None
    for raw_path in files:
        path = Path(str(raw_path))
        if base_dir is not None:
            prefix = '/workspace/aisbench_outputs/'
            if str(raw_path).startswith(prefix):
                path = base_dir / str(raw_path)[len(prefix):]
            elif not path.is_absolute():
                path = base_dir / path
            if not path_is_relative_to(path.resolve(), base_dir.resolve()):
                raise ValueError('accuracy artifact outside task output')
        if path.is_symlink() or not path.is_file():
            raise ValueError('accuracy artifact missing or linked')
        artifacts.append(str(path))
        if path.suffix.lower() not in {'.json', '.jsonl'}:
            continue
        text = path.read_text(encoding='utf-8')
        payload = ([json.loads(line) for line in text.splitlines() if line.strip()]
                   if path.suffix.lower() == '.jsonl' else json.loads(text))
        parts = {part.casefold() for part in path.parts}
        if 'predictions' in parts:
            records = list(payload.values()) if isinstance(payload, dict) else payload
            if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
                raise ValueError('invalid accuracy prediction records')
            predictions.extend(records)
        if 'results' in parts or path.stem.casefold() in {'accuracy', 'accuracy_result', 'accuracy_results'}:
            def collect(value, prefix=''):
                nonlocal numerator, denominator
                if not isinstance(value, dict):
                    return
                details = value.get('details')
                if 'gsm8k' in path.stem.casefold() and 'accuracy' in value and isinstance(details, (dict, list)):
                    records = list(details.values()) if isinstance(details, dict) else details
                    if not records or any(not isinstance(item, dict) for item in records):
                        raise ValueError('accuracy details contain no samples or malformed samples')
                    correct = 0
                    for record in records:
                        prediction = record.get('predictions', record.get('pred'))
                        reference = record.get('references', record.get('answer'))
                        verdict = record.get('correct')
                        # BaseEvaluator groups every replica, including n=1,
                        # into aligned lists before OpenICLEval formats details.
                        # A multi-replica aggregate needs its own denominator
                        # contract; never flatten it or silently take item zero.
                        values = (prediction, reference, verdict)
                        if any(isinstance(item, list) for item in values):
                            if not all(isinstance(item, list) and len(item) == 1 for item in values):
                                raise ValueError('accuracy details require aligned single-replica fields')
                            prediction, reference, verdict = (item[0] for item in values)
                        if prediction is None or reference is None or not isinstance(verdict, bool):
                            raise ValueError('accuracy detail lacks prediction/reference/verdict')
                        origin = record.get('origin_prediction')
                        if isinstance(origin, str):
                            numbers = re.findall(r'\-?\d+[\d,]*(?:\.\d+)?', origin.split('Question:')[0])
                            extracted = numbers[-1].replace(' ', '').replace(',', '') if numbers else 'NULL'
                            if extracted != prediction:
                                raise ValueError('accuracy prediction differs from original GSM8K extraction')
                        equal = prediction == reference
                        if not equal:
                            try:
                                equal = abs(float(prediction) - int(reference)) < 1e-6
                            except (ValueError, TypeError, OverflowError):
                                equal = False
                        if equal != verdict:
                            raise ValueError('accuracy verdict differs from original GSM8K definition')
                        correct += int(equal)
                    score = 100 * correct / len(records)
                    if not math.isclose(float(value['accuracy']), score, rel_tol=1e-12, abs_tol=1e-9):
                        raise ValueError('accuracy score differs from per-sample recomputation')
                    scored.append({'artifact': str(path), 'metric': prefix + 'accuracy',
                                   'numerator': correct, 'denominator': len(records), 'score': score})
                for name, item in value.items():
                    key = prefix + str(name)
                    if isinstance(item, dict):
                        collect(item, key + '.')
                    elif isinstance(item, (int, float)) and not isinstance(item, bool):
                        if not math.isfinite(item):
                            raise ValueError('nonfinite accuracy result')
                        if str(name).casefold() in {'accuracy', 'acc', 'exact_match', 'score', 'f1', 'pass@1'}:
                            metrics[key] = item
                        elif str(name).casefold() in {'correct', 'numerator'}:
                            numerator = item
                        elif str(name).casefold() in {'total', 'denominator'}:
                            denominator = item
            collect(payload)
    if not metrics:
        raise ValueError('no supported accuracy metric in original results')
    for value in (numerator, denominator):
        if value is not None and (value < 0 or int(value) != value):
            raise ValueError('invalid accuracy count')
    if numerator is not None and denominator is not None and numerator > denominator:
        raise ValueError('accuracy numerator exceeds denominator')
    if predictions and denominator is None:
        denominator = len(predictions)
    if len(scored) == 1:
        numerator, denominator = scored[0]['numerator'], scored[0]['denominator']
        if predictions and len(predictions) != denominator:
            raise ValueError('accuracy prediction and evaluated sample counts differ')
    return {'metrics': metrics, 'prediction_count': len(predictions) if predictions else None,
            'numerator': numerator, 'denominator': denominator,
            'denominator_source': 'per_sample_details' if scored else ('original_results' if not predictions else 'prediction_records'),
            'artifacts': artifacts, 'independently_scored': bool(scored), 'recomputed': scored}


def selected_measurement(report: Mapping[str, Any], base_dir: Path) -> tuple[dict, dict, str]:
    """Resolve an explicit completed main scope without selecting diagnostics."""
    if report.get('state') not in {'PASS', 'SLO_FAIL', 'UNSTABLE'}:
        return {}, {}, 'execution or measurement is not complete and usable'
    if type(report.get('return_code')) is not int or report['return_code'] != 0:
        return {}, {}, 'execution has no successful process completion'
    identity = report.get('selected_scope_id')
    if not isinstance(identity, str) or not identity:
        return {}, {}, 'selected_scope_id is missing'
    scopes = report.get('scopes', report.get('main_scopes', []))
    if not isinstance(scopes, list) or any(not isinstance(item, dict) for item in scopes):
        return {}, {}, 'invalid original scope list'
    matches = [item for item in scopes if item.get('scope_id') == identity]
    if len(matches) != 1 or matches[0].get('phase') != 'main':
        return {}, {}, 'selected scope is missing, duplicated or not main'
    scope = matches[0]
    if 'main_scopes' in report:
        main = report['main_scopes']
        matches = [item for item in main if isinstance(item, dict) and item.get('scope_id') == identity] if isinstance(main, list) else []
        if len(matches) != 1 or matches[0] != scope:
            return {}, {}, 'selected main differs from original scope'
    if (scope.get('state') not in {'PASS', 'SLO_FAIL'}
            or type(scope.get('return_code')) is not int or scope['return_code'] != 0):
        return {}, {}, 'selected scope did not complete a usable measurement'
    try:
        source = scope.get('source_csv') or scope.get('result_csv')
        if not source:
            raise ValueError('selected scope has no original CSV')
        path = Path(str(source))
        if not path.is_absolute():
            path = base_dir / path
        if not path_is_relative_to(path.resolve(), base_dir.resolve()):
            raise ValueError('selected original CSV is outside this execution output')
        row = normalize_scope_row(scope, base_dir)
        if scope.get('test_accuracy', scope.get('accuracy', False)):
            accuracy = read_accuracy_scope(scope, base_dir)
            if accuracy['denominator'] is None or accuracy['denominator'] <= 0:
                raise ValueError('selected accuracy scope has no original denominator')
        else:
            counts = scope_counts(scope)
            if (counts['success'] is None or counts['success'] <= 0 or counts['failed'] is None
                    or counts['total'] is None
                    or counts['total'] != counts['success'] + counts['failed'] + (counts['cancelled'] or 0)
                    or float(row['total_req']) != counts['total']):
                raise ValueError('selected scope has no reconciled completed request counters')
            if scope.get('measurement_stage') == 'stable':
                full = validate_stable_scope(scope, base_dir)
                if scope.get('planned_verified', (scope.get('counts') or {}).get('planned_verified', False)) and counts['planned'] != full['total']:
                    raise ValueError('stable scope did not complete its full input dataset')
            elif scope.get('planned_verified', (scope.get('counts') or {}).get('planned_verified', False)) and counts['planned'] != counts['total']:
                raise ValueError('selected scope did not complete its actual dataset')
    except (OSError, ValueError, TypeError, KeyError, csv.Error) as error:
        return {}, {}, str(error)
    return scope, row, ''


def load_scope_index(result_dir: Path) -> dict[int, dict[str, Any]] | None:
    return read_scope_index(result_dir)[0]


def read_scope_index(result_dir: Path, content=None, *, recover_prefix=False):
    """Bind the scope index to the CSV bytes the caller will actually read."""
    path = result_dir / "result_scopes.json"
    if not path.exists():
        return None, content  # Legacy artifacts remain readable, explicitly unscoped.
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("rows", payload.get("entries")) if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise ValueError("invalid result scope index")
    result = {}
    for ordinal, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError("invalid result scope entry")
        number = entry.get("row_index", ordinal)
        if isinstance(number, bool) or not isinstance(number, int) or number < 0 or number in result:
            raise ValueError("duplicate or invalid result scope identity")
        result[number] = {**entry, '_origin_output_root': payload.get('output_root', '')}
    digest = payload.get('csv_sha256')
    if digest:
        if content is None:
            content = (result_dir / 'all_results.csv').read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            if recover_prefix and set(result) == set(range(len(result))):
                reader = csv.reader(io.StringIO(content.decode('utf-8-sig'), newline=''), strict=True)
                if sum(1 for _ in islice(reader, len(result) + 1)) == len(result) + 1:
                    prefix = b''.join(content.splitlines(keepends=True)[:reader.line_num])
                    if hashlib.sha256(prefix).hexdigest() == digest:
                        return result, prefix
            raise ValueError('scope index belongs to a different CSV generation')
    return result, content


def invalid_result_reason(
    row: Mapping[str, Any], metric_columns: Sequence[str] = ("TTFT avg", "TPOT avg")
) -> str:
    for name in metric_columns:
        try:
            value = float(row.get(name, ""))
        except (TypeError, ValueError):
            return f"invalid or missing metric: {name}"
        if not math.isfinite(value) or value < 0 or (value == 99999 and name not in NATIVE_SLA_COLUMNS):
            return f"invalid metric or failure sentinel: {name}"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result_csv", type=Path)
    parser.add_argument("--test-type", choices=("stream", "text"), default="stream")
    args = parser.parse_args()
    try:
        row = read_last_result(args.result_csv, test_type=args.test_type)
        csv.writer(sys.stdout, lineterminator="\n").writerow(project_result(row))
    except (OSError, ValueError, csv.Error) as error:
        print(f"invalid aisbench result: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
