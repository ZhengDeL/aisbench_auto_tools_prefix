import argparse
import csv
import importlib.util
import json
import logging
import math
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from aisbench_artifact_archive import write_archive_manifest
from aisbench_configuration import DEFAULT_PEAK_CONFIRM_RUNS, effective_limit, tolerance_setting
from aisbench_result_adapter import (
    _full_request_counts,
    NATIVE_SLA_COLUMNS, invalid_result_reason, normalize_scope_row, read_last_result, read_sla_percentiles,
    selected_measurement, validate_stable_scope,
)
from aisbench_execution import execute_native, atomic_json, request_count_file, option, generated_zero_prefix
sys.dont_write_bytecode = True


ADD_DIR = Path(__file__).resolve().parent
AUTOMATION_ROOT = ADD_DIR.parent if ADD_DIR.name == "core" else ADD_DIR
RELEASE_ROOT = AUTOMATION_ROOT.parent
_native_default = RELEASE_ROOT / "aisbench_auto_tools_prefix"
BASE_DIR = Path(os.environ.get("AISBENCH_NATIVE_ROOT", str(_native_default if _native_default.is_dir() else RELEASE_ROOT / "native"))).resolve()
DEFAULT_CONFIG_FILE = str(ADD_DIR / "aisbench_perf_matrix_config.py")
RUNTIME_CONFIG_FILE = "config.py"
AISBENCH_TEST_SCRIPT = BASE_DIR / "aisbench_test.py"
ARTIFACT_FILES = ["aisbench.log", "aisbench_all.log", "aisbench_result.csv", "temp_api.py"]
AISBENCH_VALUE_OPTIONS = {
    "--input_len",
    "--output_len",
    "--data_num",
    "--concurrency",
    "--request_rate",
    "--test_type",
    "--dataset",
    "--repeat",
    "--npu_num",
    "--dataset_type",
    "--prefix_num",
    "--repeat_rate",
    "--seed",
    "--dp",
}
AISBENCH_FLAG_OPTIONS = {
    "--enable_think",
    "--test_accuracy",
    "--prefix_test",
    "--strict_cold_cache",
}
PEAK_SETTINGS = {
    "precision": (1, "peak_precision"),
    "confirm_runs": (DEFAULT_PEAK_CONFIRM_RUNS, "peak_confirm_runs"),
    "confirm_min_requests": (100, "peak_confirm_min_requests"),
    "max_trials": (40, "peak_max_trials"),
    "trial_timeout": (1800, "peak_trial_timeout"),
    "total_timeout": (14400, "peak_total_timeout"),
    "invalid_retries": (1, "peak_invalid_retries"),
    "floor_concurrency": (1, "peak_floor_cc"),
}

NEAR_SLA_UTILIZATION = 0.95
SOFT_FLOOR_MIN_UTILIZATION = 1.15


@dataclass
class SearchCase:
    name: str
    input_len: int
    output_len: int
    min_concurrency: int
    max_concurrency: int
    request_rate: str
    request_multiplier: int
    ttft_limit: float
    tpot_limit: float
    wait_seconds: int
    args: Dict[str, Any] = field(default_factory=dict)
    forward_args: List[str] = field(default_factory=list)
    precision: int = 1
    confirm_runs: int = DEFAULT_PEAK_CONFIRM_RUNS
    confirm_min_requests: int = 100
    max_trials: int = 40
    trial_timeout: float = 1800
    total_timeout: float = 14400
    invalid_retries: int = 1
    floor_concurrency: int = 1
    slo_tolerance: float = 0.0
    ttft_tolerance: Optional[float] = None
    tpot_tolerance: Optional[float] = None

    def tolerances(self):
        shared = tolerance_setting(self.slo_tolerance)
        return dict(slo_tolerance=shared,
                    ttft_tolerance=shared if self.ttft_tolerance is None else tolerance_setting(
                        self.ttft_tolerance, "ttft_tolerance"),
                    tpot_tolerance=shared if self.tpot_tolerance is None else tolerance_setting(
                        self.tpot_tolerance, "tpot_tolerance"))

    def strict(self):
        return SearchCase(**dict(asdict(self), slo_tolerance=0.0, ttft_tolerance=0.0, tpot_tolerance=0.0))

    @property
    def slug(self) -> str:
        safe = []
        for char in self.name.strip() or "peak_case":
            if char.isalnum() or char in {"-", "_"}:
                safe.append(char)
            else:
                safe.append("_")
        return "".join(safe).strip("_") or "peak_case"


@dataclass
class RunnerConfig:
    config_file: str
    python_bin: str
    run_tag: str
    ttft_column: str
    tpot_column: str
    auto_expand_max_concurrency: int
    global_args: Dict[str, Any]
    global_forward_args: List[str]
    output_dir: str
    cases: List[SearchCase]
    failed_req_limit: int = 0


@dataclass
class EvaluationResult:
    sequence_id: int
    concurrency: int
    num_prompts: int
    passed: bool
    reason: str
    return_code: int
    metrics: Dict[str, Any]
    csv_row: Dict[str, Any]
    command: List[str]
    run_dir: str
    process_log: str
    aisbench_log: str
    aisbench_all_log: str
    result_csv: str
    captured_outputs_dir: str
    state: str = ""
    profile: str = "explore"
    trial_id: str = ""
    selected_scope_id: str = ""
    scopes: List[Dict[str, Any]] = field(default_factory=list)
    evaluation_file: str = ""
    timed_out: bool = False
    execution_timeout: Optional[float] = None
    timeout_source: str = "trial"


def parse_args() -> Tuple[argparse.Namespace, List[str]]:
    parser = argparse.ArgumentParser(description="Run standalone aisbench peak search with window bisection and fresh confirmation.")
    parser.add_argument("--config-file", type=str, default=DEFAULT_CONFIG_FILE, help="python config file for peak search")
    parser.add_argument("--python-bin", type=str, default=sys.executable, help="python interpreter used to invoke aisbench_test.py")
    parser.add_argument("--run-tag", type=str, default="", help="optional suffix appended to the output directory")
    parser.add_argument("--cases-json", type=str, default="", help="JSON encoded case list; each case can override input/output and TTFT/TPOT")
    parser.add_argument("--case-name", type=str, default="", help="override case name and run a single case")
    parser.add_argument("--input-len", type=int, default=None, help="override input length")
    parser.add_argument("--output-len", type=int, default=None, help="override output length")
    parser.add_argument("--min-concurrency", type=int, default=None, help="override lower concurrency bound")
    parser.add_argument("--max-concurrency", type=int, default=None, help="override upper concurrency bound")
    parser.add_argument("--request-rate", type=str, default=None, help="override request rate")
    parser.add_argument("--request-multiplier", type=int, default=None, help="request count multiplier, data_num = concurrency * multiplier")
    parser.add_argument("--ttft-limit", type=float, default=None, help="override TTFT threshold, 0 disables the threshold")
    parser.add_argument("--tpot-limit", type=float, default=None, help="override TPOT threshold, 0 disables the threshold")
    parser.add_argument("--slo-tolerance", type=float, default=None,
                        help="relative SLO threshold tolerance in [0,1]; 0 keeps strict limits")
    parser.add_argument("--ttft-tolerance", type=float, default=None, help="relative TTFT tolerance in [0,1]")
    parser.add_argument("--tpot-tolerance", type=float, default=None, help="relative TPOT tolerance in [0,1]")
    parser.add_argument("--wait-seconds", type=int, default=None, help="wait time after each run")
    parser.add_argument("--ttft-column", type=str, default=None, help="CSV column used for TTFT threshold evaluation")
    parser.add_argument("--tpot-column", type=str, default=None, help="CSV column used for TPOT threshold evaluation")
    parser.add_argument(
        "--auto-expand-max-concurrency",
        type=int,
        default=None,
        help="hard cap for upward probing; 0 means no cap",
    )
    parser.add_argument(
        "--failed-req-limit",
        type=int,
        default=None,
        help="Failed Requests 超过该值即视为该并发不满足；默认 0（出现任何失败请求即不满足）",
    )
    parser.add_argument("--live-results-csv", type=str, default="", help="append completed peak rounds to a shared CSV")
    parser.add_argument("--repeat-rate", type=str, default="0", help="repeat rate written to live peak-round rows")
    for name in ("precision", "confirm-runs", "confirm-min-requests", "max-trials", "invalid-retries", "floor-concurrency"):
        parser.add_argument("--" + name, type=int, default=None)
    for name in ("trial-timeout", "total-timeout"):
        parser.add_argument("--" + name, type=float, default=None)
    args, forwarded = parser.parse_known_args()
    return args, forwarded


def load_python_config(config_path: str):
    spec = importlib.util.spec_from_file_location(Path(config_path).stem, config_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载配置文件: {config_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def sanitize_output_name(value: str, fallback: str = "peak_search") -> str:
    safe: List[str] = []
    for char in str(value or "").strip():
        if char.isalnum() or char in {"-", "_"}:
            safe.append(char)
        else:
            safe.append("_")
    return "".join(safe).strip("_") or fallback


class SearchDecisionHandler(logging.Handler):
    """Persist explicit search decisions without parsing human/native output.

    This journal belongs to one newly created peak session.  It contains only
    records tagged by the searcher; ordinary diagnostics and round metrics stay
    in their existing logs/results.  A failed durable write is a logging error,
    never a reason to invent or silently skip a search decision.
    """

    def __init__(self, path: Path):
        super().__init__()
        self.stream = None
        descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(descriptor, "wb")
        self.sequence = 0

    def emit(self, record):
        event = getattr(record, "search_event", None)
        if not event:
            return
        payload = dict(
            schema_version=1, seq=self.sequence + 1,
            time=datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds"),
            level=record.levelname, event=event,
            scenario=record.scenario, message=getattr(record, "search_message", record.getMessage()),
            fields=record.search_fields,
        )
        self.stream.write((json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.sequence += 1

    def close(self):
        try:
            if self.stream is not None and not self.stream.closed:
                self.stream.flush()
                self.stream.close()
        finally:
            super().close()


def setup_logger(log_path: Path) -> logging.Logger:
    logger = logging.getLogger(f"aisbench_peak_search.{log_path}")
    logger.setLevel(logging.INFO)
    logger.handlers = []
    # This logger belongs to our search controller, not the native AISBench
    # process. Mark it at the source so the console never has to guess origin
    # from an INFO line's text. Structured decisions keep their original data.
    formatter = logging.Formatter("[AUTOMATION] %(asctime)s | %(levelname)s | %(message)s")
    class PersistentHandler(logging.FileHandler):
        def handleError(self, record):
            raise OSError("persistent peak log write failed")
    file_handler = PersistentHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    # The worker already forwards explicit decisions from the durable journal.
    # Keep unbridged warnings/errors live, but never echo a bridged decision a
    # second time. Standalone use retains the normal full console output.
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    if os.environ.get("AISBENCH_MANAGED_PEAK_EVENTS") == "1":
        stream_handler.setLevel(logging.WARNING)
        stream_handler.addFilter(lambda record: not getattr(record, "search_event", None))
    logger.addHandler(stream_handler)
    logger.addHandler(SearchDecisionHandler(log_path.with_name("peak_search_events.jsonl")))
    logger.propagate = False
    return logger


def args_dict_to_cli(values: Dict[str, Any]) -> List[str]:
    cli: List[str] = []
    for key, value in values.items():
        if value is None or value is False:
            continue
        option = f"--{key}"
        if option in AISBENCH_FLAG_OPTIONS and value is not True:
            raise ValueError(f"{option} must use a boolean value in args")
        if value is True:
            cli.append(option)
            continue
        if isinstance(value, (list, tuple)):
            for item in value:
                cli.extend([option, str(item)])
            continue
        cli.extend([option, str(value)])
    return cli


def integer_setting(value: Any, name: str, minimum: Optional[int] = None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"{name} must be an integer") from error
    if isinstance(value, bool) or (isinstance(value, float) and value != result):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return result


def finite_setting(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError(f"{name} must be a finite number") from error
    if isinstance(value, bool) or not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def case_tolerances(raw, defaults):
    """Resolve one configuration layer at a time, with separate values taking precedence."""
    values = dict(slo_tolerance=0.0, ttft_tolerance=None, tpot_tolerance=None)
    for source in (defaults, raw):
        for name in values:
            key = "peak_" + name if "peak_" + name in source else name
            if key not in source:
                continue
            if name == "slo_tolerance":
                values.update(ttft_tolerance=None, tpot_tolerance=None)
            values[name] = tolerance_setting(source[key], key)
    return values


def build_case(raw_case: Dict[str, Any], default_case: Dict[str, Any], index: int) -> SearchCase:
    merged = dict(default_case)
    merged.update(dict(raw_case or {}))
    try:
        name = str(merged.get("name") or f"case_{index}")
        input_len = integer_setting(merged["input_len"], "input_len", 1)
        output_len = integer_setting(merged["output_len"], "output_len", 2)
        min_concurrency = integer_setting(merged["min_concurrency"], "min_concurrency", 1)
        max_concurrency = integer_setting(merged["max_concurrency"], "max_concurrency", 1)
    except KeyError as exc:
        raise ValueError(f"SEARCH_CASES 第 {index} 项缺少必填字段: {exc}") from exc
    if min_concurrency > max_concurrency:
        raise ValueError(f"SEARCH_CASES 第 {index} 项并发下界不能大于上界")
    request_multiplier = integer_setting(merged.get("request_multiplier", default_case.get("request_multiplier", 4)), "request_multiplier", 1)
    wait_seconds = integer_setting(merged.get("wait_seconds", default_case.get("wait_seconds", 10)), "wait_seconds", 0)
    # 单组合(本 case)覆盖：dataset_type/prefix_num/repeat_rate 若本行填写，则追加到 forward_args。
    # forward_args 在执行时位于 global_forward_args 之后，argparse 后者生效 → 本行覆盖全局；
    # 留空(不带该键)则不追加 → 继承全局。向后兼容旧 cases-json。
    forward_args = list(merged.get("forward_args", []) or [])
    case_args = dict(merged.get("args", {}) or {})
    for per_case_key in ("dataset_type", "prefix_num", "repeat_rate", "seed", "dp"):
        per_case_value = raw_case.get(per_case_key)
        if per_case_value is not None and str(per_case_value).strip() != "":
            forward_args.extend([f"--{per_case_key}", str(per_case_value).strip()])
    # prefix_test 为开关：本 case 显式给出布尔/真值时按值控制（DeployX.Ops 侧已解析有效值并逐 case 下发）
    if "prefix_test" in raw_case:
        prefix_test_value = raw_case.get("prefix_test")
        prefix_test_text = str(prefix_test_value).strip().lower()
        if prefix_test_text not in ("1", "true", "on", "yes", "是", "0", "false", "off", "no", "否"):
            raise ValueError("prefix_test must be a boolean value")
        truthy = prefix_test_text in ("1", "true", "on", "yes", "是")
        if truthy:
            forward_args.append("--prefix_test")
        else:
            forward_args = [token for token in forward_args if token != "--prefix_test"]
        case_args["prefix_test"] = truthy
    request_rate = str(merged.get("request_rate", default_case.get("request_rate", "0")))
    if finite_setting(request_rate, "request_rate") < 0:
        raise ValueError("request_rate must be >= 0")
    settings = {}
    for key, (default, scene_key) in PEAK_SETTINGS.items():
        value = merged.get(scene_key, merged.get(key, default))
        if key.endswith("timeout"):
            settings[key] = finite_setting(value, key)
            if settings[key] <= 0:
                raise ValueError(key + " must be positive")
        else:
            settings[key] = integer_setting(value, key, 0 if key in {"invalid_retries", "confirm_min_requests", "confirm_runs"} else 1)
    if settings["floor_concurrency"] > min_concurrency:
        raise ValueError("floor_concurrency must not exceed initial min_concurrency")
    return SearchCase(
        name=name,
        input_len=input_len,
        output_len=output_len,
        min_concurrency=min_concurrency,
        max_concurrency=max_concurrency,
        request_rate=request_rate,
        request_multiplier=request_multiplier,
        ttft_limit=finite_setting(merged.get("ttft_limit", default_case.get("ttft_limit", 0)), "ttft_limit"),
        tpot_limit=finite_setting(merged.get("tpot_limit", default_case.get("tpot_limit", 0)), "tpot_limit"),
        wait_seconds=wait_seconds,
        args=case_args,
        forward_args=forward_args,
        **case_tolerances(raw_case, default_case),
        **settings,
    )


def cli_case_override_requested(args: argparse.Namespace) -> bool:
    return any(
        getattr(args, name) is not None and getattr(args, name) != ""
        for name in [
            "case_name",
            "input_len",
            "output_len",
            "min_concurrency",
            "max_concurrency",
            "request_rate",
            "request_multiplier",
            "ttft_limit",
            "tpot_limit",
            "wait_seconds",
        ]
    )


def resolve_runtime_output_dir() -> str:
    runtime_path = BASE_DIR / RUNTIME_CONFIG_FILE
    if not runtime_path.exists():
        return str((RELEASE_ROOT / "outputs/default").resolve())
    module = load_python_config(str(runtime_path))
    raw_output_dir = str(getattr(module, "OUTPUT_DIR", "./outputs/default") or "./outputs/default")
    output_path = Path(raw_output_dir)
    if not output_path.is_absolute():
        output_path = (RELEASE_ROOT / output_path).resolve()
    if output_path == BASE_DIR or BASE_DIR in output_path.parents:
        raise ValueError("output directory must not be inside native source")
    return str(output_path)


def load_runner_config(args: argparse.Namespace, forwarded: Sequence[str]) -> RunnerConfig:
    config_path = Path(args.config_file)
    if not config_path.is_absolute():
        config_path = (BASE_DIR / config_path).resolve()
    module = load_python_config(str(config_path))

    global_args = dict(getattr(module, "GLOBAL_ARGS", {}) or {})
    global_forward_args = list(getattr(module, "GLOBAL_FORWARD_ARGS", []) or [])
    default_case = dict(getattr(module, "DEFAULT_CASE", {}) or {})
    default_case.setdefault("slo_tolerance", getattr(module, "DEFAULT_SLO_TOLERANCE", 0.0))
    for key in ("ttft_tolerance", "tpot_tolerance"):
        if hasattr(module, "DEFAULT_" + key.upper()):
            default_case.setdefault(key, getattr(module, "DEFAULT_" + key.upper()))
    search_cases = list(getattr(module, "SEARCH_CASES", []) or [])
    if not search_cases:
        if not default_case:
            raise ValueError("SEARCH_CASES 为空时，DEFAULT_CASE 不能为空")
        search_cases = [dict(default_case)]

    python_bin = str(getattr(module, "PYTHON_BIN", "") or args.python_bin)
    run_tag = str(getattr(module, "RUN_TAG", "") or args.run_tag)
    ttft_column = str(args.ttft_column or getattr(module, "TTFT_COLUMN", "TTFT avg"))
    tpot_column = str(args.tpot_column or getattr(module, "TPOT_COLUMN", "TPOT avg"))
    auto_expand_max_concurrency = integer_setting(
        args.auto_expand_max_concurrency
        if args.auto_expand_max_concurrency is not None
        else getattr(module, "AUTO_EXPAND_MAX_CONCURRENCY", 0),
        "AUTO_EXPAND_MAX_CONCURRENCY", 0,
    )

    cases: List[SearchCase] = []
    if str(args.cases_json or "").strip():
        try:
            cli_cases = json.loads(str(args.cases_json))
        except json.JSONDecodeError as exc:
            raise ValueError(f"--cases-json 不是合法 JSON: {exc}") from exc
        if not isinstance(cli_cases, list) or not cli_cases:
            raise ValueError("--cases-json 必须是非空数组")
        for index, raw_case in enumerate(cli_cases, start=1):
            if not isinstance(raw_case, dict):
                raise ValueError(f"--cases-json 第 {index} 项必须是对象")
            cases.append(build_case(dict(raw_case), default_case, index))
    elif cli_case_override_requested(args):
        # Keep missing options absent so build_case can resolve defaults by layer.
        overrides = dict(search_cases[0] or {})
        overrides["name"] = args.case_name or overrides.get("name", default_case.get("name", "cli_case"))
        for field_name in ("input_len", "output_len", "min_concurrency", "max_concurrency",
                           "request_rate", "request_multiplier", "ttft_limit", "tpot_limit", "wait_seconds"):
            value = getattr(args, field_name, None)
            if value is not None:
                overrides[field_name] = value
        cases.append(build_case(overrides, default_case, 1))
    else:
        for index, raw_case in enumerate(search_cases, start=1):
            cases.append(build_case(dict(raw_case or {}), default_case, index))

    failed_req_limit = integer_setting(
        args.failed_req_limit
        if args.failed_req_limit is not None
        else getattr(module, "FAILED_REQ_LIMIT", 0),
        "FAILED_REQ_LIMIT", 0,
    )

    global_forward_args.extend(str(item) for item in forwarded)
    for case in cases:
        tolerance = getattr(args, "slo_tolerance", None)
        if tolerance is not None:
            case.slo_tolerance = tolerance_setting(tolerance)
            case.ttft_tolerance = case.tpot_tolerance = None
        for key in ("ttft_tolerance", "tpot_tolerance"):
            value = getattr(args, key, None)
            if value is not None:
                setattr(case, key, tolerance_setting(value, key))
        for key in PEAK_SETTINGS:
            value = getattr(args, key, None)
            if value is not None:
                setattr(case, key, value)
        for key in PEAK_SETTINGS:
            value = getattr(case, key)
            if key.endswith("timeout"):
                if finite_setting(value, key) <= 0:
                    raise ValueError(key + " must be positive")
            else:
                integer_setting(value, key, 0 if key in {"invalid_retries", "confirm_min_requests", "confirm_runs"} else 1)
        if case.floor_concurrency > case.min_concurrency:
            raise ValueError("floor_concurrency exceeds initial minimum")
        if auto_expand_max_concurrency and auto_expand_max_concurrency < case.floor_concurrency:
            raise ValueError("hard cap is below concurrency floor")
    names = [case.name for case in cases]
    slugs = [case.slug for case in cases]
    if len(set(names)) != len(names) or len(set(slugs)) != len(slugs):
        raise ValueError("case names and sanitized output names must be unique")
    config = RunnerConfig(
        config_file=str(config_path),
        python_bin=python_bin,
        run_tag=run_tag,
        ttft_column=ttft_column,
        tpot_column=tpot_column,
        auto_expand_max_concurrency=auto_expand_max_concurrency,
        global_args=global_args,
        global_forward_args=global_forward_args,
        output_dir=resolve_runtime_output_dir(),
        cases=cases,
        failed_req_limit=failed_req_limit,
    )
    validate_aisbench_arguments(["--repeat_rate", str(args.repeat_rate)])
    # Validate every final command before the first case can issue a request.
    for case in cases:
        build_run_command(config, case, case.min_concurrency, calculate_num_prompts(case.min_concurrency, case.request_multiplier))
    return config


def calculate_num_prompts(concurrency: int, multiplier: int) -> int:
    return max(concurrency * multiplier, concurrency)


def read_last_csv_row(csv_path: Path) -> Dict[str, Any]:
    if not csv_path.exists():
        return {}
    try:
        return read_last_result(csv_path)
    except (OSError, ValueError, csv.Error) as error:
        logging.warning("Invalid result CSV: %s", error)
        return {}


def format_command(command: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(item)) for item in command)


def dedupe_aisbench_cli_args(tokens: Sequence[str]) -> List[str]:
    items = [str(token) for token in tokens]
    last_option_index: Dict[str, int] = {}
    index = 0
    while index < len(items):
        token = items[index]
        if token in AISBENCH_FLAG_OPTIONS:
            last_option_index[token] = index
            index += 1
            continue
        if token in AISBENCH_VALUE_OPTIONS:
            last_option_index[token] = index
            index += 2 if index + 1 < len(items) else 1
            continue
        index += 1

    deduped: List[str] = []
    index = 0
    while index < len(items):
        token = items[index]
        if token in AISBENCH_FLAG_OPTIONS:
            if last_option_index.get(token) == index:
                deduped.append(token)
            index += 1
            continue
        if token in AISBENCH_VALUE_OPTIONS:
            if last_option_index.get(token) == index:
                deduped.append(token)
                if index + 1 < len(items):
                    deduped.append(items[index + 1])
            index += 2 if index + 1 < len(items) else 1
            continue
        deduped.append(token)
        index += 1
    return deduped


def parse_metric_float(value: Any) -> Optional[float]:
    text = str(value).strip()
    if not text or text == "/":
        return None
    try:
        value = float(text)
        return value if math.isfinite(value) else None
    except ValueError:
        return None


def convert_ttft_ms_to_seconds(value_ms: float) -> float:
    return value_ms / 1000.0


def ttft_limit_ms(limit_seconds: float) -> float:
    """Compare in the native unit. Float division can push an exact tie over the limit."""
    return float(Decimal(str(limit_seconds)).scaleb(3))


def parse_request_count(log_path: Path, label: str) -> Optional[int]:
    """Compatibility API using the execution layer's shared counter grammar."""
    if not log_path or not Path(log_path).is_file():
        return None
    try:
        return request_count_file(log_path, label)
    except OSError:
        return None


def parse_failed_requests(log_path: Path) -> Optional[int]:
    return parse_request_count(log_path, "Failed Requests")


def parse_success_requests(log_path: Path) -> Optional[int]:
    return parse_request_count(log_path, "Success Requests")


def resolve_threshold_reason(case: SearchCase, csv_row: Dict[str, Any], ttft_column: str, tpot_column: str) -> Tuple[bool, str, Dict[str, Any]]:
    metrics = dict(csv_row)
    try:
        finite_setting(case.ttft_limit, "ttft_limit")
        finite_setting(case.tpot_limit, "tpot_limit")
        tolerances = case.tolerances()
        ttft_tolerance = tolerances["ttft_tolerance"]
        tpot_tolerance = tolerances["tpot_tolerance"]
        effective_ttft = effective_limit(case.ttft_limit, ttft_tolerance)
        effective_tpot = effective_limit(case.tpot_limit, tpot_tolerance)
    except ValueError as error:
        return False, str(error), metrics
    if not metrics:
        return False, "未生成 aisbench_result.csv 或结果为空", metrics
    invalid_reason = invalid_result_reason(metrics, (ttft_column, tpot_column))
    if invalid_reason:
        return False, invalid_reason, metrics
    tolerated = []
    if case.ttft_limit > 0:
        ttft_value_ms = parse_metric_float(metrics.get(ttft_column, ""))
        if ttft_value_ms is None:
            return False, f"结果缺少 {ttft_column}", metrics
        ttft_value_seconds = convert_ttft_ms_to_seconds(ttft_value_ms)
        effective = effective_ttft
        if ttft_value_ms > ttft_limit_ms(effective):
            return False, f"{ttft_column}={ttft_value_ms}ms（{ttft_value_seconds:.3f}s）超过有效限制 {effective}s（原限制 {case.ttft_limit}s，容差 {ttft_tolerance:g}）", metrics
        if ttft_value_ms > ttft_limit_ms(case.ttft_limit):
            tolerated.append(f"{ttft_column}={ttft_value_seconds:g}s，原限制 {case.ttft_limit:g}s，有效限制 {effective:g}s")
    if case.tpot_limit > 0:
        tpot_value = parse_metric_float(metrics.get(tpot_column, ""))
        if tpot_value is None:
            return False, f"结果缺少 {tpot_column}", metrics
        effective = effective_tpot
        if tpot_value > effective:
            return False, f"{tpot_column}={tpot_value}ms 超过有效限制 {effective}ms（原限制 {case.tpot_limit}ms，容差 {tpot_tolerance:g}）", metrics
        if tpot_value > case.tpot_limit:
            tolerated.append(f"{tpot_column}={tpot_value:g}ms，原限制 {case.tpot_limit:g}ms，有效限制 {effective:g}ms")
    if tolerated:
        return True, (f"容差通过（TTFT {ttft_tolerance:g}，TPOT {tpot_tolerance:g}）：" + "; ".join(tolerated)), metrics
    return True, "满足阈值", metrics


def combine_strict_results(values):
    """Keep missing SLO evidence unknown instead of inventing tolerance usage."""
    if any(value is False for value in values):
        return False
    return True if values and all(value is True for value in values) else None


def slo_metadata(case, result, config):
    """Policy metadata accompanies raw metrics; it never changes their values."""
    tolerances = case.tolerances()
    strict = None
    if result is not None and result.state in {"PASS", "SLO_FAIL", "UNSTABLE"} and result.metrics:
        strict_case = case.strict()
        if not invalid_result_reason(result.metrics, (config.ttft_column, config.tpot_column)):
            strict = resolve_threshold_reason(strict_case, result.metrics, config.ttft_column, config.tpot_column)[0]
        main_scopes = [scope for scope in result.scopes if scope.get("phase") == "main"]
        if main_scopes:
            values = []
            for scope in main_scopes:
                value = scope.get("strict_slo_passed")
                if value is not True and value is not False:
                    raw = scope.get("raw_row", {})
                    value = (resolve_threshold_reason(strict_case, raw, config.ttft_column, config.tpot_column)[0]
                             if raw and not invalid_result_reason(raw, (config.ttft_column, config.tpot_column))
                             else None)
                values.append(value)
            strict = combine_strict_results(values)
    return dict(**tolerances,
                effective_limits=dict(ttft_limit=effective_limit(case.ttft_limit, tolerances["ttft_tolerance"]),
                                      tpot_limit=effective_limit(case.tpot_limit, tolerances["tpot_tolerance"])),
                strict_slo_passed=strict)


def validate_aisbench_arguments(tokens: Sequence[str]) -> None:
    policy_options = {"--slo-tolerance", "--ttft-tolerance", "--tpot-tolerance",
                      "--peak-slo-tolerance", "--peak-ttft-tolerance", "--peak-tpot-tolerance"}
    if any(str(token).split("=", 1)[0].replace("_", "-") in policy_options for token in tokens):
        raise ValueError("slo_tolerance is a matrix policy; do not forward it to native AISBench")
    if "--test_accuracy" in tokens:
        raise ValueError("peak search cannot use test_accuracy; fixed-concurrency accuracy remains supported")
    numeric_options = {
        "--input_len", "--output_len", "--data_num", "--concurrency", "--npu_num", "--dp",
        "--prefix_num", "--repeat", "--seed", "--request_rate", "--repeat_rate",
        "--length_mean", "--length_std", "--length_min", "--length_max", "--test_type", "--dataset_type",
    }
    values: Dict[str, str] = {}
    index = 0
    while index < len(tokens):
        option, separator, inline = str(tokens[index]).partition("=")
        if option in AISBENCH_FLAG_OPTIONS and separator:
            raise ValueError(f"{option} is a flag and does not accept a value")
        if option in AISBENCH_VALUE_OPTIONS or option in numeric_options:
            if separator:
                value = inline
            else:
                index += 1
                if index >= len(tokens):
                    raise ValueError(f"missing value for {option}")
                value = str(tokens[index])
            if option in numeric_options:
                values[option] = value
        index += 1
    for option in ("--input_len", "--output_len", "--data_num", "--concurrency", "--npu_num", "--dp", "--prefix_num", "--repeat", "--length_mean", "--length_min", "--length_max"):
        if option in values:
            integer_setting(values[option], option, 1)
    if "--seed" in values:
        integer_setting(values["--seed"], "--seed")
    for option in ("--request_rate", "--length_std"):
        if option in values and finite_setting(values[option], option) < 0:
            raise ValueError(f"{option} must be >= 0")
    if "--repeat_rate" in values:
        raw = values["--repeat_rate"].strip()
        ratio = finite_setting(raw[:-1] if raw.endswith("%") else raw, "--repeat_rate")
        ratio = ratio / 100 if raw.endswith("%") else ratio
        if not 0 <= ratio <= 1:
            raise ValueError("--repeat_rate must be in [0,1] or [0%,100%]")
    for first, second in (("--length_mean", "--length_std"), ("--length_min", "--length_max")):
        if (first in values) != (second in values):
            raise ValueError(f"{first} and {second} must be supplied together")
    # Native sampling deliberately swaps reversed length bounds.
    for option, choices in (("--test_type", {"stream", "text"}), ("--dataset_type", {"normal", "prefix_cache"})):
        if option in values and values[option] not in choices:
            raise ValueError(f"invalid {option}")
    if values.get("--test_type", "stream") != "stream":
        raise ValueError("peak search requires test_type=stream for token latency metrics")
    if "--output_len" in values and int(values["--output_len"]) < 2:
        raise ValueError("peak search requires output_len >= 2 for TPOT")


def build_run_command(config: RunnerConfig, case: SearchCase, concurrency: int, num_prompts: int) -> List[str]:
    finite_setting(case.ttft_limit, "ttft_limit")
    finite_setting(case.tpot_limit, "tpot_limit")
    tolerance_setting(case.slo_tolerance)
    slo_metadata(case, None, config)
    command = [config.python_bin, str(AISBENCH_TEST_SCRIPT)]
    command.extend(args_dict_to_cli(config.global_args))
    command.extend(config.global_forward_args)
    disabled_flags = {f"--{name}" for name, value in case.args.items() if value is False and f"--{name}" in AISBENCH_FLAG_OPTIONS}
    command = [token for token in command if token not in disabled_flags]
    command.extend(args_dict_to_cli(case.args))
    command.extend(case.forward_args)
    command.extend(
        [
            "--input_len",
            str(case.input_len),
            "--output_len",
            str(case.output_len),
            "--data_num",
            str(num_prompts),
            "--concurrency",
            str(concurrency),
            "--request_rate",
            str(case.request_rate),
        ]
    )
    command = command[:2] + dedupe_aisbench_cli_args(command[2:])
    validate_aisbench_arguments(command[2:])
    return command


def generated_variable_length(arguments):
    """The native variable-length sampler is driven by the same seed as the content."""
    return any(option(arguments, name) is not None
               for name in ("--length_mean", "--length_std", "--length_min", "--length_max"))


def confirmation_request_counts(scope, row):
    """Count completed requests separately from the selected SLO sample."""
    if scope.get("measurement_stage", "total") == "stable":
        # Re-read the original full-run details; a stable sample or unchecked
        # report metadata must never stand in for completed logical requests.
        counts = validate_stable_scope(scope)
        values = [counts.get(name) for name in ("success", "failed", "total")]
    else:
        counts = scope.get("counts", {})
        values = [counts.get("success", scope.get("success_requests", "")),
                  counts.get("failed", scope.get("failed_requests", "")), row.get("total_req", "")]
    if any(isinstance(value, bool) for value in values):
        raise ValueError("confirmation request counters must be integers")
    success, failed, total = [parse_metric_float(value) for value in values]
    if (any(value is None or value < 0 or value != int(value) for value in (success, failed, total))
            or success + failed != total):
        raise ValueError("confirmation scope lacks reconciled actual completed request counters")
    return int(success), int(failed), int(total)


def failed_stable_counts(scope):
    """Only recover the full logical request counts, never a latency or a passing verdict."""
    if (scope.get("phase") != "main" or scope.get("measurement_stage") != "stable"
            or scope.get("return_code") != 0 or scope.get("runner_errors")
            or scope.get("planned_verified") is not True or type(scope.get("planned_requests")) is not int
            or not scope.get("artifact_dir") or scope.get("strict_cold_cache")
            or not str(scope.get("parse_error", "")).startswith("original stable metric has an invalid sample count: ")):
        return None
    base = Path(scope["artifact_dir"])
    try:
        paths = list((base / "experiment" / "performances").glob("*/*_details.jsonl"))
        if len(paths) != 1 or base.resolve() not in paths[0].resolve().parents:
            return None
        full = _full_request_counts(paths[0])
        if full["failed"] > 0 and full["total"] == scope["planned_requests"]:
            return full
    except (OSError, TypeError, ValueError):
        pass
    return None


def run_single_evaluation(
    case: SearchCase, config: RunnerConfig, case_dir: Path, sequence_id: int,
    concurrency: int, logger: logging.Logger, profile: str = "explore", timeout=None,
    timeout_source: str = "trial",
) -> EvaluationResult:
    num_prompts = calculate_num_prompts(concurrency, case.request_multiplier)
    if profile == "confirm" or case.confirm_runs == 0:
        num_prompts = max(num_prompts, case.confirm_min_requests)
    run_dir = case_dir / f"run_{sequence_id:03d}_cc_{concurrency}_{profile}"
    command = build_run_command(config, case, concurrency, num_prompts)
    logger.info("开始执行 case=%s cc=%s requests/scope=%s profile=%s", case.name, concurrency, num_prompts, profile)
    execution_timeout = case.trial_timeout if timeout is None else timeout
    seed_info = None
    if generated_zero_prefix(command[2:]) and (case.confirm_runs == 0 or not generated_variable_length(command[2:])):
        # Exploration, confirmation and retry each get their own seed, so a
        # retest never regenerates the dataset an earlier round already sent.
        # A variable-length confirmation keeps one seed: it also drives the
        # length sampling, which must not change between a probe and its retest.
        seed = uuid.uuid4().int & 0x7fffffff
        seed_info = dict(configured=option(command[2:], "--seed", "1"), effective=seed)
        command = command[:2] + dedupe_aisbench_cli_args(command[2:] + ["--seed", str(seed)])
    report = execute_native(BASE_DIR, run_dir, command[2:],
                            timeout=execution_timeout,
                            failed_req_limit=config.failed_req_limit,
                            python_bin=config.python_bin, native_script=AISBENCH_TEST_SCRIPT,
                            isolate_generated_normal=True,
                            **({"isolate_zero_prefix": True} if seed_info else {}))
    state, reason = report["state"], report["reason"]
    main_scopes = report["main_scopes"]
    # An HTTP failure can make the native stable TPOT sample count unusable.
    # Diagnose that failure from the full request stream, never from the stable subset.
    if (case.confirm_runs == 0 and state == "INVALID" and report.get("return_code") == 0
            and not report.get("timed_out") and len(main_scopes) == 1
            and all(s.get("state") == "PASS" for s in report["scopes"] if s.get("phase") != "main")):
        scope = main_scopes[0]
        full = failed_stable_counts(scope)
        if full is not None and full["failed"] > config.failed_req_limit:
            scope.update(native_state=scope["state"], state="REQUEST_ERROR", failure_counts=full)
            state = "REQUEST_ERROR"
            reason = "full request failures verified; original data excluded: " + reason
    if state == "PASS":
        columns = (config.ttft_column, config.tpot_column)
        uses_native_percentile = any(column in NATIVE_SLA_COLUMNS for column in columns)
        outcomes = []
        for scope in main_scopes:
            try:
                raw = normalize_scope_row(scope, run_dir)
                percentiles = read_sla_percentiles(scope, run_dir, columns)
                if percentiles:
                    scope["sla_percentiles"] = percentiles
                    raw.update(percentiles["values"])
                invalid = invalid_result_reason(raw, columns)
            except (OSError, ValueError, TypeError, KeyError, csv.Error) as error:
                raw, invalid = {}, 'original scope CSV unavailable: ' + str(error)
            if ((profile == "confirm" or case.confirm_runs == 0) and case.confirm_min_requests > 0
                    and (not invalid or not uses_native_percentile)):
                try:
                    _, _, total = confirmation_request_counts(scope, raw)
                    if total < case.confirm_min_requests:
                        invalid = ("confirmation scope " + scope.get("scope_id", "unknown")
                                   + " completed " + str(total) + " requests, below confirm_min_requests="
                                   + str(case.confirm_min_requests)
                                   + "; provide a larger explicit dataset or lower the configured confirmation minimum")
                except (OSError, ValueError, TypeError, KeyError, csv.Error) as error:
                    invalid = "confirmation request evidence invalid: " + str(error)
            if invalid:
                scope.update(metric_state="INVALID", metric_reason=invalid)
            else:
                passed, why, _ = resolve_threshold_reason(case, raw, config.ttft_column, config.tpot_column)
                scope.update(metric_state="PASS" if passed else "SLO_FAIL", metric_reason=why)
                strict_case = case.strict()
                scope.update(**case.tolerances(),
                             strict_slo_passed=resolve_threshold_reason(strict_case, raw, config.ttft_column, config.tpot_column)[0])
            outcomes.append(scope["metric_state"])
        if not outcomes:
            state, reason = "INVALID", "no main measurement scope for peak evaluation"
        elif "INVALID" in outcomes:
            state = "INVALID"
            reason = "; ".join(scope["metric_reason"] for scope in main_scopes if scope["metric_state"] == "INVALID")
        elif all(value == "PASS" for value in outcomes):
            tolerated = [scope["metric_reason"] for scope in main_scopes if scope.get("strict_slo_passed") is False]
            state, reason = "PASS", ("; ".join(tolerated) if tolerated else "all main scopes satisfy configured constraints")
        elif all(value == "SLO_FAIL" for value in outcomes):
            state, reason = "SLO_FAIL", "; ".join(scope["metric_reason"] for scope in main_scopes)
        else:
            state, reason = "UNSTABLE", "repeat scopes disagree under the same trial"
    selection_report = dict(report, state=state)
    selected, row, selection_reason = selected_measurement(selection_report, run_dir)
    if not selected and state in {"PASS", "SLO_FAIL", "UNSTABLE"}:
        state, reason = "INVALID", "selected measurement unavailable: " + selection_reason
    selected_scope_id = selected.get("scope_id", "")
    if report.get("selected_scope_id") and not selected:
        report["reported_selected_scope_id"] = report["selected_scope_id"]
    result = EvaluationResult(
        sequence_id=sequence_id, concurrency=concurrency, num_prompts=num_prompts,
        passed=state == "PASS", reason=reason, return_code=report.get("return_code") or 0,
        metrics=row, csv_row=row, command=command, run_dir=str(run_dir),
        process_log=report["stdout_log"], aisbench_log=selected.get("stdout_log", ""),
        aisbench_all_log=report["stderr_log"], result_csv=selected.get("source_csv") or selected.get("result_csv", ""),
        captured_outputs_dir=selected.get("artifact_dir", ""), state=state, profile=profile,
        trial_id=report["trial_id"], selected_scope_id=selected_scope_id,
        scopes=report["scopes"], evaluation_file=str(run_dir / "evaluation.json"),
        timed_out=report.get("timed_out") is True,
        execution_timeout=execution_timeout, timeout_source=timeout_source,
    )
    if seed_info is not None:
        report["generated_zero_prefix_seed"] = seed_info
    # Keep execution details and searchable peak policy together in one document.
    report.update(peak_evaluation=asdict(result), state=state, reason=reason, profile=profile,
                  selected_scope_id=selected_scope_id, raw_row=row, selection_reason=selection_reason,
                  slo_policy=slo_metadata(case, result, config))
    atomic_json(run_dir / "evaluation.json", report)
    atomic_json(run_dir / "request_meta.json", dict(case=asdict(case), sequence_id=sequence_id,
                                                   concurrency=concurrency, num_prompts=num_prompts,
                                                   profile=profile, ttft_column=config.ttft_column,
                                                   tpot_column=config.tpot_column,
                                                   execution_timeout=execution_timeout,
                                                   timeout_source=timeout_source))
    (run_dir / "command.txt").write_text(format_command(command) + "\n", encoding="utf-8")
    logger.info("单轮完成 case=%s cc=%s state=%s reason=%s", case.name, concurrency, state, reason)
    return result


def trace_row(case: SearchCase, result: EvaluationResult, config: RunnerConfig) -> Dict[str, Any]:
    row = dict(result.metrics)
    row.update(slo_metadata(case, result, config))
    row.update(
        {
            "case_name": case.name,
            "input_len": row.get("input_len", ""),
            "output_len": row.get("output_len", ""),
            "configured_input_len": case.input_len,
            "configured_output_len": case.output_len,
            "sequence_id": result.sequence_id,
            "concurrency": result.concurrency,
            "num_prompts": result.num_prompts,
            "request_rate": case.request_rate,
            "request_multiplier": case.request_multiplier,
            "ttft_limit": case.ttft_limit,
            "tpot_limit": case.tpot_limit,
            "ttft_column": config.ttft_column,
            "tpot_column": config.tpot_column,
            "passed": "yes" if result.passed else "no",
            "reason": result.reason,
            "return_code": result.return_code,
            "run_dir": result.run_dir,
            "process_log": result.process_log,
            "aisbench_log": result.aisbench_log,
            "aisbench_all_log": result.aisbench_all_log,
            "result_csv": result.result_csv,
            "captured_outputs_dir": result.captured_outputs_dir,
            "state": result.state,
            "profile": result.profile,
            "trial_id": result.trial_id,
            "selected_scope_id": result.selected_scope_id,
            "evaluation_file": result.evaluation_file,
        }
    )
    return row


class SearchStop(Exception):
    def __init__(self, termination, reason):
        super().__init__(reason)
        self.termination, self.reason = termination, reason


class PeakSearcher:
    """Search unknown integer windows, then confirm both measured boundaries.

    Initial min/max are probe bounds, never invented passing/failing samples.
    An uncapped passing endpoint opens a doubled window whose midpoint is
    measured first. Only independent, complete confirmation measurements may
    produce a selected stable result; a noisy upper point cannot certify it as
    the highest passing boundary.
    """
    def __init__(self, case, config, case_dir, logger, on_evaluation=None):
        self.case, self.config, self.case_dir, self.logger = case, config, case_dir, logger
        self.on_evaluation = on_evaluation
        self.cache = {}
        self.history = []
        self.profile = "explore"
        self.started = time.monotonic()
        self.next_eval_at = self.started
        self.request_retries = []
        self.estimate = None
        self.observed_failure = None
        self.confirmed_pass = {}
        self.confirmed_fail = {}
        self.confirmation_trials = {}
        self.confirmation_attempts = []
        self.confirmation_candidate = None
        self.unstable_points = set()
        self.recovery_reason = ""
        self.termination = ""
        self.reason = ""

    @property
    def remaining(self):
        return self.case.total_timeout - (time.monotonic() - self.started)

    def _check_budget(self):
        if len(self.history) >= self.case.max_trials or self.remaining <= 0:
            raise SearchStop("budget_limit", "trial count or total elapsed time budget exhausted")

    def decision_fields(self, event, message=None, **fields):
        """Attach typed, currently known decisions to an existing log record."""
        extra = dict(search_event=event, scenario=self.case.name,
                     search_fields=dict(profile=self.profile, **fields))
        if message is not None:
            extra["search_message"] = message
        return extra

    def wait_before_evaluation(self):
        """Spend recovery time only when another real measurement is needed.

        Cached observations and completed searches must not pay a final sleep.
        The next deadline starts after evaluation/publication callbacks, matching
        the previous inter-round recovery guarantee. Waiting remains part of the
        total budget and may never authorize a request after that budget expires.
        """
        self._check_budget()
        while True:
            delay = self.next_eval_at - time.monotonic()
            if delay <= 0:
                return
            delay = min(delay, max(0, self.remaining))
            if delay <= 0:
                self._check_budget()
            self.logger.info("下一轮真实评测前等待 %.3fs 恢复间隔（计入总时间预算）", delay)
            time.sleep(delay)
            self._check_budget()

    def measurement_text(self, result):
        """Render measured units and configured policy together for decisions."""
        ttft = result.metrics.get(self.config.ttft_column)
        tpot = result.metrics.get(self.config.tpot_column)
        ttft_seconds = parse_metric_float(ttft) if ttft is not None else None
        ttft_text = (str(ttft) + "ms（" + format(ttft_seconds / 1000, ".6g") + "s）"
                     if ttft_seconds is not None else "未取得可信值")
        policy = slo_metadata(self.case, result, self.config)
        limits = policy["effective_limits"]
        return ("scope=" + (result.selected_scope_id or "无")
                + "；TTFT[" + self.config.ttft_column + "]=" + ttft_text
                + "，原阈值=" + str(self.case.ttft_limit) + "s，有效阈值=" + str(limits["ttft_limit"]) + "s"
                + "；TPOT[" + self.config.tpot_column + "]=" + (str(tpot) + "ms" if tpot is not None else "未取得可信值")
                + "，原阈值=" + str(self.case.tpot_limit) + "ms，有效阈值=" + str(limits["tpot_limit"]) + "ms"
                + "；TTFT容差=" + str(policy["ttft_tolerance"]) + "，TPOT容差=" + str(policy["tpot_tolerance"])
                + "；严格阈值判定=" + ({True: "通过", False: "未通过", None: "未知"}[policy["strict_slo_passed"]]))

    def complete_repeat_disagreement(self, result):
        """Accept only a sourced, complete repeat mix as recoverable noise.

        This is still UNSTABLE, never a failing SLO boundary. Reuse the existing
        original-CSV/selection checks for every main scope before allowing a
        confirmation caller to retain its identity and seek a lower point.
        """
        main = [scope for scope in result.scopes if scope.get("phase") == "main"]
        if (result.state != "UNSTABLE" or type(result.return_code) is not int or result.return_code != 0
                or len(main) < 2 or not result.selected_scope_id or not result.metrics
                or {scope.get("metric_state") for scope in main} != {"PASS", "SLO_FAIL"}):
            return False
        selected_row = None
        for scope in main:
            if scope.get("state") != "PASS":
                return False
            selected, row, _ = selected_measurement(dict(state="UNSTABLE", return_code=0,
                selected_scope_id=scope.get("scope_id"), scopes=result.scopes), Path(result.run_dir))
            if not selected or invalid_result_reason(row, (self.config.ttft_column, self.config.tpot_column)):
                return False
            try:
                success, failed, total = confirmation_request_counts(scope, row)
            except (OSError, ValueError, TypeError, KeyError, csv.Error):
                return False
            counts = scope.get("counts", {})
            # A cancelled/interrupted request is not ordinary repeat noise.
            # Missing cancellation counters are inferable as zero only from a
            # complete success+failure total; every explicit alias must be a
            # valid zero instead of being hidden by another counter field.
            cancelled = ([counts["cancelled"]] if "cancelled" in counts else [])
            if "cancelled_requests" in scope:
                cancelled.append(scope["cancelled_requests"])
            if (success is None or success <= 0 or success != int(success)
                    or failed is None or failed < 0 or failed != int(failed)
                    or failed > self.config.failed_req_limit or total is None or total <= 0 or total != int(total)
                    or success + failed != total or any(parse_metric_float(value) != 0 for value in cancelled)
                    or total < self.case.confirm_min_requests):
                return False
            passed, _, _ = resolve_threshold_reason(self.case, row, self.config.ttft_column, self.config.tpot_column)
            if scope["metric_state"] != ("PASS" if passed else "SLO_FAIL"):
                return False
            if scope.get("scope_id") == result.selected_scope_id:
                selected_row = row
        return selected_row == result.metrics

    def observation_key(self, concurrency):
        # A zero confirmation request floor preserves the exploration workload.
        # Independent confirmation always requests a fresh evaluation.
        profile = "explore" if self.case.confirm_min_requests == 0 else self.profile
        return profile, concurrency

    @staticmethod
    def _transient_failure(result):
        # Never retry a failed prefill warmup, permanent HTTP errors or known overload.
        failures = [s for s in result.scopes if s.get("state") == "REQUEST_ERROR"]
        if not failures or any(s.get("phase") != "main" for s in failures):
            return False
        for scope in failures:
            full = (scope.get("failure_counts") or scope.get("full_counts")) if scope.get("measurement_stage") == "stable" else None
            failed = full.get("failed") if full else scope.get("failed_requests")
            if type(failed) is not int or failed < 1 or not scope.get("artifact_dir"):
                return False
            files = list((Path(scope["artifact_dir"])/"experiment"/"performances").glob("*/*_details.jsonl"))
            if len(files) != 1:
                return False
            count = 0
            try:
                with files[0].open(encoding="utf-8-sig") as handle:
                    for line in handle:
                        row = json.loads(line)
                        if not isinstance(row, dict) or type(row.get("success")) is not bool:
                            return False
                        if row["success"]:
                            continue
                        info = str(row.get("error_info", "")).lower()
                        if re.search(r"after (?:[2-9]|[1-9][0-9]+) retries|\b(?:4\d\d|503)\b|overload|out of memory|too many requests|rate limit", info):
                            return False
                        if not re.search(r"\b(?:502|504)\b|bad gateway|connection reset|connectionreseterror|server disconnected|timed out|timeout|broken pipe", info):
                            return False
                        count += 1
            except (OSError, ValueError, TypeError):
                return False
            if count != failed:
                return False
        return True

    def evaluate(self, concurrency, fresh=False, allow_unstable=False):
        cap = self.config.auto_expand_max_concurrency
        if concurrency < self.case.floor_concurrency or (cap and concurrency > cap):
            raise ValueError("probe outside hard floor/cap")
        key = self.observation_key(concurrency)
        if not fresh and key in self.cache:
            return self.cache[key][-1]
        quick = self.case.confirm_runs == 0
        for attempt in range(2 if quick else self.case.invalid_retries + 1):
            self.wait_before_evaluation()
            remaining = self.remaining
            if remaining <= 0:
                raise SearchStop("budget_limit", "total elapsed time budget exhausted before trial")
            budget_limited = remaining < self.case.trial_timeout
            result = run_single_evaluation(
                case=self.case, config=self.config, case_dir=self.case_dir,
                sequence_id=len(self.history) + 1, concurrency=concurrency, logger=self.logger,
                profile=self.profile, timeout=min(self.case.trial_timeout, remaining),
                timeout_source="total_budget" if budget_limited else "trial",
            )
            # Capture this before publication/waiting can consume the remaining
            # budget. A real process or I/O error must retain its own cause.
            total_budget_timeout = (result.state == "ERROR" and result.timed_out is True
                                    and budget_limited and self.remaining <= 0)
            if not result.state:  # Compatibility for independent injected evaluators.
                result.state = "PASS" if result.passed else "SLO_FAIL"
            result.profile = self.profile
            self.history.append(result)
            if self.on_evaluation:
                self.on_evaluation(result, self.history)
            self.next_eval_at = time.monotonic() + self.case.wait_seconds
            if result.state in {"PASS", "SLO_FAIL"}:
                self.cache.setdefault(key, []).append(result)
            if result.state == "INVALID":
                if quick:
                    raise SearchStop("error", "invalid measurement: " + result.reason)
                if attempt < self.case.invalid_retries:
                    continue
                raise SearchStop("error", "invalid measurement after bounded retry: " + result.reason)
            if result.state == "REQUEST_ERROR":
                if quick and attempt == 0 and self._transient_failure(result):
                    self.logger.warning("临时请求失败，按原并发重测一轮，首轮记录保留",
                                        extra=self.decision_fields("transient_request_retry", concurrency=concurrency,
                                            failed_trial=result.trial_id, next_action="retry_once"))
                    self.request_retries.append(result.trial_id)
                    self.next_eval_at = max(self.next_eval_at, time.monotonic() + 1)
                    continue
                raise SearchStop("request_error", result.reason)
            if result.state == "ERROR":
                if total_budget_timeout:
                    raise SearchStop("budget_limit", "total elapsed time budget exhausted during trial")
                raise SearchStop("error", result.reason)
            if result.state == "UNSTABLE":
                if allow_unstable and fresh and self.profile == "confirm" and self.complete_repeat_disagreement(result):
                    return result
                raise SearchStop("unstable", result.reason)
            if result.state not in {"PASS", "SLO_FAIL"}:
                raise SearchStop("error", "unknown measurement state: " + result.state)
            return result
        raise AssertionError("unreachable retry state")

    def confirm(self, concurrency, expected_state=None):
        """Continue this case's fresh sequence, stopping on its first mismatch.

        A candidate's first failure is enough to reject an all-PASS target;
        recovery runs before spending more requests on that point. The same
        actual fresh trial may subsequently be the first member of an all-FAIL
        boundary sequence. Explore/cache results never enter this collection,
        and each trial/sequence identity is counted at most once. Mixed fresh
        states remain unstable even if later samples would make a majority.
        """
        self.profile = "confirm"
        results = self.confirmation_trials.setdefault(concurrency, [])
        resumed = len(results)
        self.logger.info("独立复测：并发%s，目标%s，已有本次fresh测量%s/%s（不含探索或历史结果）",
                         concurrency, expected_state or "一致判定", resumed, self.case.confirm_runs)

        def record(outcome):
            self.confirmation_attempts.append(dict(
                concurrency=concurrency, expected_state=expected_state,
                states=[item.state for item in results],
                trial_ids=[item.trial_id for item in results],
                sequence_ids=[item.sequence_id for item in results],
                resumed_trial_count=resumed, new_trial_count=len(results) - resumed,
                required_runs=self.case.confirm_runs,
                complete=(len(results) == self.case.confirm_runs
                          and {item.state for item in results} in ({"PASS"}, {"SLO_FAIL"})),
                outcome=outcome,
            ))

        while True:
            states = {item.state for item in results}
            if "UNSTABLE" in states:
                self.unstable_points.add(concurrency)
                self.confirmed_pass.pop(concurrency, None)
                self.confirmed_fail.pop(concurrency, None)
                record("unstable_measurement")
                self.logger.warning("并发%s的单轮repeat出现完整但相互矛盾的SLO结果；保留UNSTABLE，不作全失败边界；下一步%s",
                                    concurrency, "先寻找更低稳定点" if expected_state == "PASS" else "保留已确认稳定下界并结束未确认边界",
                                    extra=self.decision_fields("boundary_unstable", concurrency=concurrency,
                                        expected_state=expected_state, states=[item.state for item in results],
                                        next_action="recover_lower" if expected_state == "PASS" else "stop_unconfirmed_boundary",
                                        confirmed_concurrencies=sorted(self.confirmed_pass)))
                if expected_state == "PASS":
                    return next(item for item in reversed(results) if item.state == "UNSTABLE")
                raise SearchStop("unstable", "complete repeat scopes disagree at concurrency " + str(concurrency))
            if len(states) > 1:
                self.unstable_points.add(concurrency)
                self.confirmed_pass.pop(concurrency, None)
                self.confirmed_fail.pop(concurrency, None)
                record("unstable")
                if expected_state == "PASS":
                    self.logger.warning("并发%s的fresh结果%s不一致；不作通过或全失败，先寻找更低稳定点",
                                        concurrency, [item.state for item in results],
                                        extra=self.decision_fields("boundary_unstable", concurrency=concurrency,
                                            expected_state=expected_state, states=[item.state for item in results],
                                            next_action="recover_lower", confirmed_concurrencies=sorted(self.confirmed_pass)))
                    # Find a lower fully confirmed point before ending with an
                    # unstable upper boundary. Return the actual failing trial,
                    # never relabel the most recent passing measurement.
                    return next(item for item in reversed(results) if item.state == "SLO_FAIL")
                self.logger.warning("并发%s的fresh结果%s不一致；保留已确认稳定点，最高边界尚未确认",
                                    concurrency, [item.state for item in results],
                                    extra=self.decision_fields("boundary_unstable", concurrency=concurrency,
                                        expected_state=expected_state, states=[item.state for item in results],
                                        next_action="stop_unconfirmed_boundary", confirmed_concurrencies=sorted(self.confirmed_pass)))
                raise SearchStop("unstable", "fresh confirmation trials disagree at concurrency " + str(concurrency))
            if results and expected_state and states != {expected_state}:
                record("target_rejected")
                self.logger.warning("并发%s未满足复测目标%s（实际%s）；%s；下一步%s",
                                    concurrency, expected_state, results[-1].state, self.measurement_text(results[-1]),
                                    "先降档寻找稳定点，不机械跑完剩余复测" if expected_state == "PASS" else "重建搜索区间，不能将通过点当失败边界",
                                    extra=self.decision_fields("confirmation_rejected",
                                        message=("并发" + str(concurrency) + "确认未满足目标" + expected_state + "；下一步"
                                                 + ("先寻找更低稳定点" if expected_state == "PASS" else "重建搜索区间")),
                                        concurrency=concurrency,
                                        expected_state=expected_state, measurement_state=results[-1].state,
                                        next_action="recover_lower" if expected_state == "PASS" else "rebuild_search_window",
                                        trial_id=results[-1].trial_id, evaluation_file=results[-1].evaluation_file))
                return results[-1]
            if len(results) == self.case.confirm_runs:
                break
            try:
                self.logger.info("独立复测：并发%s，第%s/%s轮，目标%s",
                                 concurrency, len(results) + 1, self.case.confirm_runs, expected_state or "一致判定",
                                 extra=self.decision_fields("confirmation_probe", next_concurrency=concurrency,
                                     confirmation_index=len(results) + 1, required_runs=self.case.confirm_runs,
                                     expected_state=expected_state, next_action="run_fresh_confirmation",
                                     observation_source="fresh_measurement"))
                result = self.evaluate(concurrency, fresh=True, allow_unstable=True)
            except SearchStop as stop:
                record("interrupted_" + stop.termination)
                raise
            except KeyboardInterrupt:
                record("interrupted_cancelled")
                raise
            if (any(item.sequence_id == result.sequence_id for item in results)
                    or (result.trial_id and any(item.trial_id == result.trial_id for item in results))):
                raise SearchStop("error", "fresh confirmation reused a measurement identity")
            results.append(result)
            self.logger.info("复测测量：并发%s，第%s/%s轮=%s；%s；原因=%s",
                             concurrency, len(results), self.case.confirm_runs, result.state,
                             self.measurement_text(result), result.reason)
        states = {item.state for item in results}
        if states == {"PASS"}:
            if concurrency in self.confirmed_fail or any(cc < concurrency for cc in self.confirmed_fail):
                raise SearchStop("unstable", "confirmed lower failure contradicts higher pass")
            self.confirmed_pass[concurrency] = results[-1]
            self.confirmed_fail.pop(concurrency, None)
        elif states == {"SLO_FAIL"}:
            if concurrency in self.confirmed_pass or any(cc > concurrency for cc in self.confirmed_pass):
                raise SearchStop("unstable", "confirmed higher pass contradicts lower failure")
            self.confirmed_fail[concurrency] = results[-1]
            self.confirmed_pass.pop(concurrency, None)
        record("confirmed")
        self.logger.info("并发%s独立复测完成：%s/%s全部%s；trial=%s",
                         concurrency, len(results), self.case.confirm_runs, results[-1].state,
                         [item.trial_id for item in results])
        return results[-1]

    def sla_pressure(self, result):
        """Return the measured fraction of each enabled SLA limit."""
        if result is None or result.state not in {"PASS", "SLO_FAIL"}:
            return ()
        limits = slo_metadata(self.case, None, self.config)["effective_limits"]
        pressure = []
        for column, limit in (
            (self.config.ttft_column, ttft_limit_ms(limits["ttft_limit"])),
            (self.config.tpot_column, limits["tpot_limit"]),
        ):
            if limit <= 0:
                continue
            value = parse_metric_float(result.metrics.get(column))
            if value is None or value <= 0 or not math.isfinite(limit):
                return ()
            ratio = value / limit
            if not math.isfinite(ratio):
                return ()
            pressure.append(ratio)
        if pressure and (max(pressure) <= 1) == (result.state == "PASS"):
            return tuple(pressure)
        return ()

    def choose_probe(self, lower, upper, success, failure, *, allow_near_pass=False):
        """Use latency as a hint within the integer bisection depth bound."""
        midpoint = (lower + upper) // 2
        if lower == upper or self.profile != "explore" or self.case.precision != 1:
            return midpoint, "midpoint"
        passing = self.sla_pressure(success)
        failing = self.sla_pressure(failure)
        if passing and failing:
            span = failure.concurrency - success.concurrency
            crossings = [
                success.concurrency + span * (1 - low) / (high - low)
                for low, high in zip(passing, failing) if low <= 1 < high
            ]
            if not crossings:
                return midpoint, "midpoint"
            predicted = math.floor(min(crossings)) + 1
            source = "interpolated_sla"
        elif allow_near_pass and failure is None and passing and max(passing) >= NEAR_SLA_UTILIZATION:
            predicted = max(success.concurrency + 1, math.ceil(success.concurrency / max(passing)))
            source = "near_sla_pass"
        else:
            return midpoint, "midpoint"
        # An inclusive probe window of n unknown points contains n+1
        # possible boundary positions. Each branch must fit the remaining
        # binary steps, even if the latency forecast is wrong.
        branch_capacity = 1 << ((upper - lower + 1).bit_length() - 1)
        return max(upper - branch_capacity + 1, min(predicted, lower + branch_capacity - 1)), source

    def probe_window(self, lower, upper, *, probe_soft_floor=False):
        """Bisect inclusive unknown bounds without fabricating endpoint states."""
        success = failure = None
        use_near_pass = True
        first_probe = True
        while lower <= upper:
            if success is not None and failure is not None and failure.concurrency - success.concurrency <= self.case.precision:
                break
            middle, source = self.choose_probe(lower, upper, success, failure, allow_near_pass=use_near_pass)
            if source == "near_sla_pass":
                use_near_pass = False
            cached = bool(self.cache.get(self.observation_key(middle)))
            self.logger.info("区间探测：当前[%s,%s]，测点%s（%s），端点不预设通过或失败",
                             lower, upper, middle, source,
                             extra=self.decision_fields("window_probe",
                                 message=("当前区间[" + str(lower) + "," + str(upper) + "]，复用本场景并发"
                                          + str(middle) + "已有观测后更新区间") if cached else None,
                                 window=[lower, upper], next_concurrency=middle,
                                 next_action="reuse_observation" if cached else "probe_" + source,
                                 observation_source="case_cache" if cached else "new_measurement"))
            result = self.evaluate(middle)
            if first_probe and probe_soft_floor and not result.passed and middle > lower:
                pressure = self.sla_pressure(result)
                if pressure and max(pressure) >= max(SOFT_FLOOR_MIN_UTILIZATION, middle / lower):
                    self.logger.info("区间起测并发%s明显超限，直接探测软下界%s", middle, lower,
                                     extra=self.decision_fields("window_probe", window=[lower, middle],
                                         next_concurrency=lower, next_action="probe_soft_floor",
                                         observation_source="new_measurement"))
                    floor_result = self.evaluate(lower)
                    if not floor_result.passed:
                        return None, floor_result
                    return self.binary_between(floor_result, result)
            first_probe = False
            if result.passed:
                success, lower = result, result.concurrency + 1
            else:
                failure, upper = result, result.concurrency - 1
            window_complete = (lower > upper or (success is not None and failure is not None
                               and failure.concurrency - success.concurrency <= self.case.precision))
            action = ("当前区间探测结束" if window_complete else
                      "搜索" + ("上" if result.passed else "下") + "半区间[" + str(lower) + "," + str(upper) + "]")
            self.logger.info("二分判定：并发%s=%s；%s；下一步%s", middle, result.state, self.measurement_text(result), action,
                             extra=self.decision_fields("window_result", message="区间测量完成；下一步" + action,
                                 concurrency=middle,
                                 measurement_state=result.state, window=None if window_complete else [lower, upper],
                                 next_action="finish_window" if window_complete else
                                     ("probe_upper_half" if result.passed else "probe_lower_half"),
                                 trial_id=result.trial_id, evaluation_file=result.evaluation_file))
        return success, failure

    def binary_between(self, success_result, fail_result):
        left, right = success_result.concurrency, fail_result.concurrency
        best = success_result
        while right - left > self.case.precision:
            middle, source = self.choose_probe(left + 1, right - 1, best, fail_result)
            cached = bool(self.cache.get(self.observation_key(middle)))
            self.logger.info("边界探测：已观测通过%s、失败%s，测点%s（%s）", left, right, middle, source,
                             extra=self.decision_fields("boundary_probe",
                                 message=("当前边界[" + str(left) + "," + str(right) + "]，复用本场景并发"
                                          + str(middle) + "已有观测后更新边界") if cached else None,
                                 window=[left, right],
                                 known_pass=left, known_fail=right, next_concurrency=middle,
                                 next_action="reuse_observation" if cached else (
                                     "bisect_observed_boundary" if source == "midpoint" else "probe_" + source),
                                 observation_source="case_cache" if cached else "new_measurement"))
            result = self.evaluate(middle)
            if result.passed:
                best, left = result, result.concurrency
            else:
                fail_result, right = result, result.concurrency
            self.logger.info("边界更新：并发%s=%s；%s；下一步区间[%s,%s]（精度%s）",
                             middle, result.state, self.measurement_text(result), left, right, self.case.precision,
                             extra=self.decision_fields("boundary_result",
                                 message=("当前边界达到指定精度" if right - left <= self.case.precision else "下一步继续二分边界")
                                         + "[" + str(left) + "," + str(right) + "]",
                                 concurrency=middle,
                                 measurement_state=result.state, window=[left, right], known_pass=left, known_fail=right,
                                 next_action=("finish_window" if self.case.confirm_runs == 0 else "confirm_boundary") if right - left <= self.case.precision else "bisect_observed_boundary",
                                 trial_id=result.trial_id, evaluation_file=result.evaluation_file))
        return best, fail_result

    def find_downward_success(self, failing_result):
        current = failing_result
        floor = self.case.floor_concurrency
        while current.concurrency > floor:
            probe = max(floor, current.concurrency // 2)
            cached = bool(self.cache.get(self.observation_key(probe)))
            self.logger.info("向下找通过点：已观测失败%s，半降到%s（硬下限%s）", current.concurrency, probe, floor,
                             extra=self.decision_fields("downward_probe", known_fail=current.concurrency,
                                 message=("向下找通过点，复用本场景并发" + str(probe) + "已有观测") if cached else None,
                                 floor_concurrency=floor, next_concurrency=probe,
                                 next_action="reuse_observation" if cached else "probe_lower_half",
                                 observation_source="case_cache" if cached else "new_measurement"))
            result = self.evaluate(probe)
            if result.passed:
                return result, current
            current = result
        return None, current

    def find_upward_failure(self, success_result):
        current = success_result
        cap = self.config.auto_expand_max_concurrency
        while not cap or current.concurrency < cap:
            upper = max(current.concurrency + 1, current.concurrency * 2)
            if cap:
                upper = min(upper, cap)
            middle = (current.concurrency + 1 + upper) // 2
            self.logger.info("端点%s已测通过；扩展窗口[%s,%s]，先测中点%s；硬顶=%s",
                             current.concurrency, current.concurrency + 1, upper, middle, cap or "关闭",
                             extra=self.decision_fields("window_expand", known_pass=current.concurrency,
                                 window=[current.concurrency + 1, upper], hard_cap=cap,
                                 next_concurrency=middle,
                                 next_action="expand_and_bisect"))
            result = self.evaluate(middle)
            if not result.passed:
                return current, result
            current = result
            if middle < upper:
                self.logger.info("扩窗中点%s通过，测量窗口上端%s", middle, upper,
                                 extra=self.decision_fields("window_probe", window=[middle + 1, upper],
                                     known_pass=middle, next_concurrency=upper, next_action="probe_window_end"))
                result = self.evaluate(upper)
                if not result.passed:
                    return current, result
                current = result
        return current, None

    def resume_above(self, success):
        """Bracket a moved boundary with one probe per widening step."""
        cap = self.config.auto_expand_max_concurrency
        start = success.concurrency
        if cap and start == cap:
            return success, None
        hint_limit = cap or max(self.case.max_concurrency, start * 2)
        hints = self.compatible_observation_points("SLO_FAIL", start, hint_limit)
        distance = min(hints, default=start + 1) - start
        while not cap or success.concurrency < cap:
            probe = min(start + distance, cap) if cap else start + distance
            self.logger.info("确认结果改变搜索边界：从已测通过%s向上探测%s",
                             success.concurrency, probe,
                             extra=self.decision_fields("boundary_rebuild", known_pass=success.concurrency,
                                 next_concurrency=probe, next_action="probe_above_fresh_pass"))
            result = self.evaluate(probe)
            if not result.passed:
                return self.binary_between(success, result)
            success = result
            distance *= 2
        return success, None

    def compatible_observation_points(self, state, lower, upper):
        """Yield same-case hints without promoting exploratory evidence."""
        states_by_concurrency = {}
        for (profile, concurrency), observations in self.cache.items():
            if not lower < concurrency <= upper or concurrency in self.unstable_points:
                continue
            if (profile, concurrency) != self.observation_key(concurrency):
                # The same case already fixes the model, dataset and SLA.
                # A larger confirmation workload cannot inherit its probe
                # priority from the shorter exploratory execution.
                if (profile != "explore" or self.profile != "confirm"
                        or calculate_num_prompts(concurrency, self.case.request_multiplier)
                        < self.case.confirm_min_requests):
                    continue
            states_by_concurrency.setdefault(concurrency, set()).update(item.state for item in observations)
        return (concurrency for concurrency, states in states_by_concurrency.items() if states == {state})

    def find_recovery_anchor(self, failing_concurrency):
        half = max(self.case.floor_concurrency, failing_concurrency // 2)
        # Leave existing confirmation sequences to the normal boundary path.
        return max((cc for cc in self.compatible_observation_points("PASS", half, failing_concurrency - 1)
                    if not self.confirmation_trials.get(cc)), default=None)

    def recover_stable(self, rejected):
        """Confirm the adjacent lower point, then rebuild the bracket if needed.

        Try one fresh measurement at a nearby observed pass before halving.
        Every returned success has its own complete fresh PASS sequence.
        """
        failure = rejected
        adjacent = True
        tried_anchor = False
        floor = self.case.floor_concurrency
        self.recovery_reason = ("candidate concurrency " + str(rejected.concurrency)
                                + " confirmation failed: " + rejected.reason
                                + "; searching lower independently confirmed concurrency")
        self.logger.warning("并发%s确认未通过；%s；原因=%s；下一步优先验证相邻低点，再尝试近端通过点或半降",
                            rejected.concurrency, self.measurement_text(rejected), rejected.reason,
                            extra=self.decision_fields("recovery_start",
                                message="并发" + str(rejected.concurrency) + "确认未通过；下一步寻找更低稳定点",
                                concurrency=rejected.concurrency,
                                next_action="recover_lower", floor_concurrency=floor,
                                trial_id=rejected.trial_id, evaluation_file=rejected.evaluation_file))
        while failure.concurrency > floor:
            # The adjacent candidate deserves immediate full confirmation.
            # After it fails, rebuild the bracket with single measurements
            # before spending the full fresh set on its candidate.
            if adjacent:
                probe = failure.concurrency - 1
                adjacent = False
                self.confirmation_candidate = probe
                self.logger.info("稳定点恢复：由%s退到%s，对新点独立复测%s轮", failure.concurrency, probe, self.case.confirm_runs,
                                 extra=self.decision_fields("recovery_probe", concurrency=failure.concurrency,
                                     next_concurrency=probe, required_runs=self.case.confirm_runs,
                                     next_action="confirm_adjacent_lower"))
                result = self.confirm(probe, "PASS")
            else:
                success, failed = None, failure
                if not tried_anchor:
                    tried_anchor = True
                    anchor = self.find_recovery_anchor(failure.concurrency)
                    if anchor is not None:
                        if failure.concurrency - anchor <= self.case.precision:
                            self.confirmation_candidate = anchor
                            self.logger.info("稳定点恢复：并发%s已接近失败端%s，直接开始独立确认",
                                             anchor, failure.concurrency,
                                             extra=self.decision_fields("recovery_probe", known_fail=failure.concurrency,
                                                 next_concurrency=anchor, next_action="confirm_recovery_anchor",
                                                 observation_source="fresh_measurement"))
                            result = self.confirm(anchor, "PASS")
                            if result.passed:
                                return result, failure
                            failure = result
                            continue
                        self.logger.info("稳定点恢复：并发%s下方曾通过点%s，先运行一轮新测量",
                                         failure.concurrency, anchor,
                                         extra=self.decision_fields("recovery_probe", known_fail=failure.concurrency,
                                             next_concurrency=anchor, next_action="probe_recovery_anchor",
                                             observation_source="fresh_measurement"))
                        measurement = self.evaluate(anchor, fresh=True, allow_unstable=True)
                        if measurement.state == "PASS":
                            success = measurement
                        elif measurement.state == "UNSTABLE":
                            self.unstable_points.add(anchor)
                            self.cache.pop(self.observation_key(anchor), None)
                if success is None:
                    self.logger.info("恢复边界：并发%s未通过确认，向硬下限%s半降并二分", failure.concurrency, floor,
                                     extra=self.decision_fields("recovery_bisect", concurrency=failure.concurrency,
                                         floor_concurrency=floor, next_action="half_then_bisect"))
                    success, failed = self.find_downward_success(failure)
                if success is None:
                    failure = failed
                    break
                candidate, failed = self.binary_between(success, failed)
                self.confirmation_candidate = candidate.concurrency
                result = self.confirm(candidate.concurrency, "PASS")
                if result.passed:
                    return result, failed
            if result.passed:
                return result, failure
            failure = result
        floor_result = self.confirm(floor, "SLO_FAIL")
        if not floor_result.passed:
            raise SearchStop("no_pass", "no passing point found; hard floor independently reconfirmed")
        return None, floor_result

    def confirm_boundary(self, candidate, failure):
        """Return a certified endpoint, or rebuild if the full profile moves it."""
        original_failure = failure
        recovered = False
        while True:
            self.confirmation_candidate = candidate.concurrency
            candidate_check = self.confirm(candidate.concurrency, "PASS")
            if not candidate_check.passed:
                candidate, failure = self.recover_stable(candidate_check)
                recovered = True
                if candidate is None:
                    candidate, failure = self.resume_above(failure)
                else:
                    candidate, failure = self.binary_between(candidate, failure)
                continue
            if failure is None:
                self.termination, self.reason = "capped", "configured hard cap passed; higher failure not observed"
                return candidate_check
            failure_check = self.confirm(failure.concurrency, "SLO_FAIL")
            if failure_check.passed:
                # Its fresh PASS is the new lower search bound. Never reopen
                # the original window or assume the next failure is confirmed.
                candidate, failure = self.resume_above(failure_check)
                continue
            if failure.concurrency - candidate.concurrency > self.case.precision:
                candidate, failure = self.binary_between(candidate_check, failure_check)
                continue
            higher_pass = min(
                (cc for cc, trials in self.confirmation_trials.items()
                 if cc > failure_check.concurrency and any(trial.passed for trial in trials)),
                default=None,
            )
            if higher_pass is not None:
                self.unstable_points.add(higher_pass)
                raise SearchStop("unstable", "fresh higher pass contradicts confirmed lower failure at "
                                 + str(failure_check.concurrency))
            if recovered and original_failure is not None and original_failure.concurrency > failure.concurrency:
                # A single fresh check guards a previously observed higher
                # failure after recovery moved the boundary. It is not counted
                # as a complete FAIL confirmation or substituted for the nearest
                # boundary's full sequence.
                self.logger.info("相邻边界已确认；下一步对原先更高失败点并发%s作一次新测量，检查边界是否矛盾",
                                 original_failure.concurrency,
                                 extra=self.decision_fields("monotonicity_guard", known_pass=candidate.concurrency,
                                     known_fail=failure.concurrency, next_concurrency=original_failure.concurrency,
                                     next_action="check_original_higher_point", observation_source="fresh_measurement"))
                guard = self.evaluate(original_failure.concurrency, fresh=True)
                self.confirmation_attempts.append(dict(
                    concurrency=guard.concurrency, expected_state="SLO_FAIL",
                    states=[guard.state], trial_ids=[guard.trial_id], sequence_ids=[guard.sequence_id],
                    resumed_trial_count=0, new_trial_count=1, required_runs=self.case.confirm_runs,
                    complete=False, outcome="monotonicity_guard"))
                if guard.passed:
                    self.unstable_points.add(guard.concurrency)
                    self.logger.warning("更高并发%s新测量通过，与较低并发%s的失败边界矛盾；保留已确认稳定下界，最高边界未确认",
                                        guard.concurrency, failure.concurrency,
                                        extra=self.decision_fields("boundary_unstable", concurrency=guard.concurrency,
                                            known_fail=failure.concurrency, confirmed_concurrencies=sorted(self.confirmed_pass),
                                            next_action="stop_unconfirmed_boundary", trial_id=guard.trial_id,
                                            evaluation_file=guard.evaluation_file))
                    raise SearchStop("unstable", "measured higher pass contradicts confirmed lower failure")
            self.termination, self.reason = "boundary_confirmed", "fresh boundary confirmed within configured precision"
            return candidate_check

    def _best_confirmed(self):
        return max(self.confirmed_pass.values(), key=lambda item: item.concurrency, default=None)

    def search(self):
        try:
            cap = self.config.auto_expand_max_concurrency
            upper = min(self.case.max_concurrency, cap) if cap else self.case.max_concurrency
            lower = min(self.case.min_concurrency, upper)
            success, failure = self.probe_window(lower, upper, probe_soft_floor=lower > self.case.floor_concurrency)
            if success is None and lower > self.case.floor_concurrency:
                success, lower_failure = self.probe_window(self.case.floor_concurrency, lower - 1)
                if lower_failure is not None:
                    failure = lower_failure
            if success is None:
                if self.case.confirm_runs == 0:
                    self.termination, self.reason = "no_pass", "no passing concurrency observed in search, no confirmation"
                    self.observed_failure = failure
                    return None, self.history
                floor_result = self.confirm(self.case.floor_concurrency, "SLO_FAIL")
                if not floor_result.passed:
                    self.termination, self.reason = "no_pass", "no passing point found; hard floor independently reconfirmed"
                    return None, self.history
                success, failure = self.resume_above(floor_result)
            elif failure is None:
                success, failure = self.find_upward_failure(success)
            if failure is not None:
                success, failure = self.binary_between(success, failure)
            if self.case.confirm_runs == 0:
                self.estimate, self.observed_failure = success, failure
                if failure is None:
                    self.termination, self.reason = "capped", "observed configured hard cap passing once, higher loads untested"
                else:
                    self.termination, self.reason = "estimated", "observed passing and failing endpoints within precision, no confirmation"
                return success, self.history
            return self.confirm_boundary(success, failure), self.history
        except SearchStop as stop:
            self.termination, self.reason = stop.termination, stop.reason
        except KeyboardInterrupt:
            self.termination, self.reason = "cancelled", "search interrupted"
        return self._best_confirmed(), self.history

    def summary(self):
        observed = max((item for item in self.history if item.passed),
                       key=lambda item: item.concurrency, default=None)
        confirmed = self._best_confirmed()
        selected = self.estimate or confirmed
        strict = (slo_metadata(self.case, self.estimate, self.config)["strict_slo_passed"] if self.estimate else
                  combine_strict_results([slo_metadata(self.case, item, self.config)["strict_slo_passed"]
                                          for item in self.confirmation_trials.get(confirmed.concurrency, [])])
                  if confirmed else None)
        scopes = [scope for item in self.history for scope in item.scopes]
        completed = []
        for scope in scopes:
            stage = scope.get("measurement_stage", "total")
            if stage == "total":
                completed.append(scope)
                continue
            if scope.get("state") == "REQUEST_ERROR" and scope.get("failure_counts"):
                counts = failed_stable_counts(scope)
                if counts and counts == scope["failure_counts"]:
                    completed.append(dict(success_requests=counts["success"], failed_requests=counts["failed"]))
                else:
                    completed.append({})
                continue
            full = scope.get("full_counts")
            if (stage != "stable" or not isinstance(full, dict) or full.get("verified") is not True
                    or any(type(full.get(key)) is not int or full[key] < 0
                           for key in ("success", "failed", "total", "cancelled"))):
                completed.append({})
                continue
            try:
                success, failed, _ = confirmation_request_counts(scope, {})
                completed.append(dict(success_requests=success, failed_requests=failed))
            except (OSError, ValueError, TypeError, KeyError, csv.Error):
                completed.append({})
        def complete_sum(key):
            values = [counts.get(key) for counts in completed]
            return sum(values) if values and all(type(value) is int and value >= 0 for value in values) else None
        return dict(
            algorithm=("sla-guided-bisection-single-pass" if self.case.confirm_runs == 0 else
                       "sla-guided-bisection-fresh-confirmation-v3"),
            request_retries=self.request_retries,
            highest_estimated=self.estimate.concurrency if self.estimate else None,
            observed_failure=self.observed_failure.concurrency if self.observed_failure else None,
            termination=self.termination, reason=self.reason,
            profile=self.profile, trial_count=len(self.history),
            elapsed_seconds=time.monotonic() - self.started,
            highest_observed=observed.concurrency if observed else None,
            highest_confirmed=confirmed.concurrency if confirmed else None,
            failed_boundary=min(self.confirmed_fail) if self.confirmed_fail else None,
            selected_trial_id=selected.trial_id if selected else "",
            selected_scope_id=selected.selected_scope_id if selected else "",
            evaluation_file=selected.evaluation_file if selected else "",
            request_rate=self.case.request_rate,
            mode="rps_limited_cc_search" if float(self.case.request_rate) > 0 else "concurrency_search",
            constraints_enabled=self.case.ttft_limit > 0 or self.case.tpot_limit > 0,
            initial_range=[self.case.min_concurrency, self.case.max_concurrency],
            hard_cap=self.config.auto_expand_max_concurrency,
            **self.case.tolerances(),
            effective_limits=slo_metadata(self.case, confirmed, self.config)["effective_limits"],
            strict_slo_passed=strict,
            confirmation_candidate=self.confirmation_candidate,
            confirmation_attempts=self.confirmation_attempts,
            unstable_points=sorted(self.unstable_points),
            recovery_reason=self.recovery_reason,
            main_scope_count=sum(scope.get("phase") == "main" for scope in scopes),
            prefix_scope_count=sum(scope.get("phase") == "prefix" for scope in scopes),
            success_requests=complete_sum("success_requests"),
            failed_requests=complete_sum("failed_requests"),
            count_basis=("All completed native prefix and main logical requests; stable scopes use verified full_counts, "
                         "total scopes use completed counters; additional directed prefill warmup requests are counted separately."),
            attempts=None,
            settings=dict({name: getattr(self.case, name) for name in PEAK_SETTINGS}, **self.case.tolerances()),
        )


def write_csv_report(csv_path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    headers: List[str] = []
    for row in rows:
        for key in row.keys():
            if key not in headers:
                headers.append(key)
    if not headers:
        headers = ["message"]
        rows = [{"message": "no data"}]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in headers})


def write_markdown_report(markdown_path: Path, rows: Sequence[Dict[str, Any]]) -> None:
    headers: List[str] = []
    for row in rows:
        for key in row.keys():
            if key not in headers:
                headers.append(key)
    if not headers:
        headers = ["message"]
        rows = [{"message": "no data"}]
    with open(markdown_path, "w", encoding="utf-8") as handle:
        handle.write("| " + " | ".join(headers) + " |\n")
        handle.write("|" + "|".join(["---"] * len(headers)) + "|\n")
        for row in rows:
            handle.write("| " + " | ".join(str(row.get(key, "")) for key in headers) + " |\n")


def write_case_summary(
    case: SearchCase,
    config: RunnerConfig,
    case_dir: Path,
    best_result: Optional[EvaluationResult],
    history: Sequence[EvaluationResult],
) -> Dict[str, Any]:
    trace_rows = [trace_row(case, item, config) for item in history]
    best_row = trace_row(case, best_result, config) if best_result is not None else {
        "case_name": case.name,
        "input_len": "",
        "output_len": "",
        "configured_input_len": case.input_len,
        "configured_output_len": case.output_len,
        "passed": "no",
        "reason": "未找到满足阈值的并发",
        "request_rate": case.request_rate,
        "request_multiplier": case.request_multiplier,
        "ttft_limit": case.ttft_limit,
        "tpot_limit": case.tpot_limit,
        "run_dir": str(case_dir),
    }
    if best_result is None:
        best_row.update(slo_metadata(case, None, config))
    write_csv_report(case_dir / "search_trace.csv", trace_rows)
    write_markdown_report(case_dir / "search_trace.md", trace_rows)
    write_csv_report(case_dir / "best_result.csv", [best_row])
    (case_dir / "search_trace.json").write_text(json.dumps(trace_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        "case": asdict(case),
        "best": asdict(best_result) if best_result is not None else None,
        "history": [asdict(item) for item in history],
        "best_row": best_row,
    }
    (case_dir / "case_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return best_row


def append_live_peak_round(csv_path: str, case: SearchCase, result: EvaluationResult, repeat_rate: str) -> None:
    """Persist one completed peak probe immediately, before the next probe starts."""
    if not csv_path:
        return
    path = Path(csv_path)
    ensure_dir(path.parent)
    fields = [
        "scenario", "current_time", "input_len", "output_len", "total_req", "max_cc", "cc", "rr",
        "TTFT avg", "TTFT P90", "TPOT avg", "TPOT SLO_P90", "E2E_time", "output_throughput",
        "single_output_throughput", "E2E_throughput", "single_E2E_throughput", "qps", "qpm",
        "input_token_throughput", "prefill_token_throughput", "repeat_rate", "status",
    ]
    metrics = dict(result.csv_row or result.metrics or {})
    values = [
        case.name,
        metrics.get("current_time", ""), metrics.get("input_len", ""),
        metrics.get("output_len", ""), metrics.get("total_req", ""),
        metrics.get("max_cc", ""), metrics.get("cc", ""), metrics.get("rr", ""),
        metrics.get("TTFT avg", ""), metrics.get("TTFT P90", ""), metrics.get("TPOT avg", ""),
        metrics.get("TPOT SLO_P90", ""), metrics.get("E2E_time", ""), metrics.get("output_throughput", ""),
        metrics.get("single_output_throughput", ""), metrics.get("E2E_throughput", ""),
        metrics.get("single_E2E_throughput", ""), metrics.get("qps", ""), metrics.get("qpm", ""),
        metrics.get("input_token_throughput", ""), metrics.get("prefill_token_throughput", ""),
        metrics.get("repeat_rate", repeat_rate), "peak_round",
    ]
    needs_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        if needs_header:
            writer.writerow(fields)
        writer.writerow(values)
        handle.flush()


def main() -> int:
    args, forwarded = parse_args()
    config = load_runner_config(args, forwarded)

    tag = "_" + sanitize_output_name(config.run_tag) if config.run_tag else ""
    output_root = Path(config.output_dir)
    ensure_dir(output_root)
    session_name = sanitize_output_name(
        str(args.case_name or "").strip() or (config.cases[0].name if config.cases else "peak_search"),
        fallback="peak_search",
    )
    session_dir = output_root / f"peak_{session_name}_{timestamp()}_{uuid.uuid4().hex[:10]}{tag}"
    session_dir.mkdir(parents=True, exist_ok=False)
    logger = setup_logger(session_dir / "peak_search.log")
    shutil.copy2(config.config_file, session_dir / Path(config.config_file).name)

    logger.info("配置文件: %s", config.config_file)
    logger.info("输出目录: %s", session_dir)
    logger.info("执行 case 数量: %s", len(config.cases))
    logger.info("TTFT 列: %s", config.ttft_column)
    logger.info("TPOT 列: %s", config.tpot_column)
    logger.info("向上扩容保护上限: %s", config.auto_expand_max_concurrency or "不限制")

    best_rows: List[Dict[str, Any]] = []
    all_rows: List[Dict[str, Any]] = []
    summaries: List[Dict[str, Any]] = []
    all_passed = True
    for case in config.cases:
        case_dir = session_dir / case.slug
        ensure_dir(case_dir)
        logger.info(
            "开始摸高 case=%s, input=%s, output=%s, range=[%s,%s], request_multiplier=%s, request_rate=%s",
            case.name,
            case.input_len,
            case.output_len,
            case.min_concurrency,
            case.max_concurrency,
            case.request_multiplier,
            case.request_rate,
        )
        def on_evaluation(result: EvaluationResult, history: Sequence[EvaluationResult]) -> None:
            live_row = trace_row(case, result, config)
            all_rows.append(live_row)
            current_best = max(
                (item for item in history if item.passed),
                key=lambda item: item.concurrency,
                default=None,
            )
            if current_best is None:
                current_best = history[-1]
            current_best_row = trace_row(case, current_best, config)
            write_csv_report(case_dir / "search_trace.csv", [trace_row(case, item, config) for item in history])
            write_csv_report(case_dir / "best_result.csv", [current_best_row])
            live_best = [current_best_row]
            live_case_names = {str(item.get("case_name", "")) for item in best_rows}
            if case.name in live_case_names:
                live_best = [item for item in best_rows if item.get("case_name") != case.name] + [current_best_row]
            else:
                live_best = best_rows + [current_best_row]
            write_csv_report(session_dir / "peak_search_report.csv", live_best)
            write_csv_report(session_dir / "peak_search_report_all.csv", all_rows)
            atomic_json(session_dir / "peak_search_report.json",
                {"best": best_rows, "observed": live_best, "all": all_rows, "complete": False})
            append_live_peak_round(args.live_results_csv, case, result, args.repeat_rate)
            logger.info("实时写入摸高轮次结果: case=%s, cc=%s, status=peak_round", case.name, result.concurrency)

        searcher = PeakSearcher(case, config, case_dir, logger, on_evaluation=on_evaluation)
        best_result, history = searcher.search()
        best_row = write_case_summary(case, config, case_dir, best_result, history)
        search_summary = dict(case_name=case.name, **searcher.summary())
        summaries.append(search_summary)
        status = {
            "estimated": "peak_estimated", "boundary_confirmed": "peak_confirmed", "capped": "peak_capped",
            "budget_limit": "peak_budget", "no_pass": "peak_no_pass",
            "unstable": "peak_unstable", "request_error": "peak_request_error",
            "error": "peak_error", "cancelled": "peak_cancelled",
        }[searcher.termination]
        best_row.update(status=status, termination=searcher.termination,
                        selected_trial_id=search_summary["selected_trial_id"],
                        selected_scope_id=search_summary["selected_scope_id"],
                        evaluation_file=search_summary["evaluation_file"])
        best_row["reason"] = searcher.reason
        write_csv_report(case_dir / "best_result.csv", [best_row])
        atomic_json(case_dir / "peak_summary.json", search_summary)
        best_rows.append(best_row)
        # on_evaluation already persisted every probe; retain compatibility for unusual cached paths.
        if not any(item.get("case_name") == case.name for item in all_rows):
            all_rows.extend(trace_row(case, item, config) for item in history)
        if searcher.termination not in {"boundary_confirmed", "capped", "estimated"}:
            all_passed = False

    write_csv_report(session_dir / "peak_search_report.csv", best_rows)
    write_csv_report(session_dir / "peak_search_report_all.csv", all_rows)
    write_markdown_report(session_dir / "peak_search_report.md", best_rows)
    atomic_json(session_dir / "peak_search_report.json",
        {"best": best_rows, "all": all_rows, "summaries": summaries, "complete": True})
    atomic_json(session_dir / "peak_summary.json", {"cases": summaries})
    write_csv_report(session_dir / "peak_summary.csv", summaries)
    logger.info("归档 manifest: %s", session_dir)
    logger.info("摸高执行完成，汇总目录: %s", session_dir)
    manifest = write_archive_manifest(
        session_dir,
        task_kind="peak-search",
        archive_name=session_name,
        run_tag=config.run_tag,
        output_root=output_root,
        source_root=BASE_DIR,
        extra_metadata={
            "case_count": len(config.cases),
            "best_report": str(session_dir / "peak_search_report.csv"),
            "all_report": str(session_dir / "peak_search_report_all.csv"),
            "json_report": str(session_dir / "peak_search_report.json"),
        },
    )
    return 0 if all_passed else 1


def cli_main():
    """Persist startup/report failures even before the search logger exists."""
    try:
        return main()
    except (Exception, KeyboardInterrupt, SystemExit) as error:
        if isinstance(error, SystemExit) and not error.code:
            return 0
        container_output = Path("/workspace/aisbench_outputs")
        root = container_output if container_output.is_dir() else RELEASE_ROOT / "outputs" / "default"
        diagnostic = root / "diagnostics" / ("peak_" + uuid.uuid4().hex + ".json")
        try:
            resolved = diagnostic.resolve()
            if resolved == BASE_DIR or BASE_DIR in resolved.parents:
                raise ValueError("diagnostics cannot be written inside native source")
            atomic_json(diagnostic, dict(state="cancelled" if isinstance(error, KeyboardInterrupt) else "error",
                                         exception=type(error).__name__, reason=str(error),
                                         at=datetime.now().astimezone().isoformat()))
            if os.name == "posix":
                diagnostic.chmod(0o600)
            print("[AUTOMATION] peak execution failed (" + type(error).__name__ + "); private diagnostics=" + str(diagnostic),
                  file=sys.stderr)
        except (OSError, ValueError):
            print("[AUTOMATION] peak execution failed; persistent diagnostics unavailable", file=sys.stderr)
        if isinstance(error, KeyboardInterrupt):
            return 130
        return error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1


if __name__ == "__main__":
    sys.exit(cli_main())
