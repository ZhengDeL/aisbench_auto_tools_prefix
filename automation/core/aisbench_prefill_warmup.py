"""Prepare native prefix data on the visible ranks of one direct vLLM API."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


_METRIC = re.compile(r'^vllm:(prefix_cache_(?:queries|hits)_total|cache_config_info)\s*\{([^}]*)\}\s+(\S+)(?:\s+[+-]?[0-9]+)?\s*$')
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\[\\n"])*)"\s*(?:,|$)')


class PrefillWarmupError(RuntimeError):
    """Retain extra request attempts when preparation cannot be verified."""

    def __init__(self, message, *, request_attempts=0, evidence=None):
        super().__init__(message)
        self.request_attempts = request_attempts
        self.warmup_evidence = evidence or {}


def _counter(value):
    if isinstance(value, bool):
        raise ValueError("Prefill cache counters must be nonnegative integers")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Prefill cache counter is not numeric") from None
    if (not number.is_finite() or number < 0 or number > Decimal("1.7976931348623157e308")
            or number != number.to_integral_value()):
        raise ValueError("Prefill cache counters must be finite nonnegative integers")
    return int(number)


def _labels(raw):
    labels, offset = {}, 0
    while raw[offset:].strip():
        match = _LABEL.match(raw, offset)
        if not match:
            raise ValueError("Prefill metrics contain malformed labels")
        name, value = match.groups()
        if name in labels:
            raise ValueError("Prefill metrics contain duplicate labels")
        labels[name] = re.sub(r'\\([\\n"])', lambda item: '\n' if item[1] == 'n' else item[1], value)
        offset = match.end()
    return labels


def _request(url, headers, *, data=None, timeout=10):
    return build_opener(ProxyHandler({})).open(Request(url, data=data, headers=headers), timeout=timeout)


def _read_metrics(base_url, headers, model):
    metrics = {"prefix_cache_queries_total": {}, "prefix_cache_hits_total": {}, "cache_config_info": {}}
    with _request(base_url + "/metrics", headers) as response:
        for line in response.read().decode().splitlines():
            match = _METRIC.match(line)
            if not match:
                continue
            name, raw_labels, value = match.groups()
            labels = _labels(raw_labels)
            # cache_config_info is service configuration and may legitimately
            # lack model_name. Request counters must identify the target model.
            if (name != "cache_config_info" and labels.get("model_name") != model
                    or name == "cache_config_info" and labels.get("model_name", model) != model):
                continue
            if not re.fullmatch(r"[0-9]+", labels.get("engine", "")):
                raise ValueError("Prefill metrics lack a valid nonnegative engine rank")
            rank = int(labels["engine"])
            if rank in metrics[name]:
                raise ValueError("Prefill metrics repeat the same model/rank counter")
            count = _counter(value)
            metrics[name][rank] = labels if name == "cache_config_info" else count
    return metrics


def _send_prefix(base_url, auth, body, rank):
    headers = {**auth, "Content-Type": "application/json", "X-data-parallel-rank": str(rank)}
    try:
        request = json.loads(body)
        model = request.get("model") if isinstance(request, dict) else None
        if not isinstance(model, str) or not model:
            raise ValueError("directed prefix request has no model identity")
        with _request(base_url + "/v1/chat/completions", headers, data=body, timeout=300) as response:
            result = json.load(response)
        if not isinstance(result, dict) or "error" in result or result.get("model") != model:
            raise ValueError("response has an error or a different/missing model identity")
        usage = result.get("usage")
        if not isinstance(usage, dict):
            raise ValueError("response has no usage object")
    except Exception as error:
        raise RuntimeError(f"Prefill rank {rank} request failed: {error}") from error
    tokens = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    if (isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 1
            or isinstance(completion, bool) or not isinstance(completion, int) or completion != 1):
        raise RuntimeError(f"Prefill rank {rank} did not report a positive prompt and one completion token")
    return tokens


def _checked_snapshot(metrics, ranks):
    expected = set(ranks)
    for key in ("prefix_cache_queries_total", "prefix_cache_hits_total"):
        values = metrics.get(key)
        if not isinstance(values, dict) or set(values) != expected:
            raise RuntimeError("Prefill counter rank set changed or is incomplete; routing is not independently confirmed")
        for value in values.values():
            _counter(value)
    queries, hits = metrics["prefix_cache_queries_total"], metrics["prefix_cache_hits_total"]
    if any(hits[rank] > queries[rank] for rank in ranks):
        raise RuntimeError("Prefill cache hit counters exceed query counters")


def _send_to_ranks(base_url, auth, body, model, ranks, requested):
    attempts = 0
    try:
        if (not requested or len(set(requested)) != len(requested)
                or not set(requested) <= set(ranks)):
            raise ValueError("Directed Prefill ranks must be a nonempty unique subset")
        counter, hits = "prefix_cache_queries_total", "prefix_cache_hits_total"
        before = _read_metrics(base_url, auth, model)
        _checked_snapshot(before, ranks)
        with ThreadPoolExecutor(max_workers=min(2, len(requested))) as pool:
            pending = {}
            for rank in requested:
                pending[rank] = pool.submit(_send_prefix, base_url, auth, body, rank)
                attempts += 1
            tokens = {rank: future.result() for rank, future in pending.items()}
        expected = {rank: tokens.get(rank, 0) for rank in ranks}
        deadline = time.monotonic() + 5
        while True:
            after = _read_metrics(base_url, auth, model)
            _checked_snapshot(after, ranks)
            actual = {rank: after[counter][rank] - before[counter][rank] for rank in ranks}
            cache_delta = {rank: after[hits][rank] - before[hits][rank] for rank in ranks}
            if any(actual[rank] < 0 or cache_delta[rank] < 0 or cache_delta[rank] > actual[rank] for rank in ranks):
                raise RuntimeError("Prefill counters decreased/reset or cache hits exceed query increments; routing is not independently confirmed")
            if actual == expected:
                break
            if any(actual[rank] > expected[rank] for rank in ranks) or time.monotonic() >= deadline:
                raise RuntimeError(f"Prefill routing is not independently confirmed; counters may include other traffic or a different route: {actual}, expected {expected}")
            time.sleep(0.2)
        return {rank: {"prompt_tokens": count, "cached_tokens": cache_delta[rank]} for rank, count in tokens.items()}
    except Exception as error:
        raise PrefillWarmupError(str(error), request_attempts=attempts) from error


def _alignment(cache_config):
    for name in ("cache_hit_alignment_tokens", "block_size"):
        value = cache_config.get(name, "")
        if isinstance(value, bool):
            continue
        if re.fullmatch(r"[0-9]+", str(value)) and int(value) > 0:
            return int(value), name
    return None, "unavailable"


def _required_hit(prompt_tokens, cache_config):
    alignment, _ = _alignment(cache_config)
    return (prompt_tokens - 1) // alignment * alignment if alignment else None


def warm_prefill_ranks(url, dataset, model, dp, *, api_key="", enable_thinking=False):
    """Use the generated GSM8K prefix data, leaving both AISBench scopes intact."""
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("PREFILL_RANK_WARMUP_URL cannot contain control characters")
    base_url = url.strip().rstrip("/")
    try:
        parts = urlsplit(base_url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.path or parts.query or parts.fragment or '?' in base_url or '#' in base_url
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in base_url)
                or parts.port == 0):
            raise ValueError("invalid direct service URL")
    except ValueError:
        raise ValueError("PREFILL_RANK_WARMUP_URL must be a direct HTTP(S) base URL without credentials, path or query; use a port between 1 and 65535") from None
    if isinstance(dp, bool) or not isinstance(dp, int) or dp < 1:
        raise ValueError("Rank warmup dp must be a positive integer")
    if not isinstance(model, str) or not model:
        raise ValueError("Rank warmup needs the actual model alias")
    prefixes, seen, empty_prefixes = [], set(), 0
    with Path(dataset).open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            prefix = row.get("question") if isinstance(row, dict) else None
            if not isinstance(prefix, str):
                raise ValueError("Rank warmup requires string GSM8K prefix questions")
            if prefix == "":
                empty_prefixes += 1
                continue
            if prefix not in seen:
                prefixes.append(prefix)
                seen.add(prefix)
    if not prefixes and not empty_prefixes:
        raise ValueError("Rank warmup requires non-empty GSM8K prefix questions")
    if prefixes and empty_prefixes:
        raise ValueError("Rank warmup cannot mix empty and non-empty prefix questions")

    auth = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    requests = {"initial": 0, "verification": 0, "total": 0}
    results = []
    report = {"state": "running", "endpoint": base_url, "model": model, "ranks": [], "configured_dp": dp,
              "route_verified": False, "cache_verification": {"state": "unavailable", "reason": "preparation has not completed"},
              "requests": requests, "max_concurrency": min(2, dp),
              "request_kind": "directed_generation_attempts", "concurrency_basis": "client executor limit", "prefixes": results}
    if not prefixes:
        # Zero effective shared tokens need no directed preparation. The native
        # prefix/main calls remain intact; neither routing nor cache is proven.
        report.update(state="not_applicable", reason="generated shared prefixes are empty", max_concurrency=0,
                      cache_verification={"state": "not_applicable", "reason": "no shared prefix tokens to prepare"})
        return report

    def send(body, requested, phase):
        try:
            value = _send_to_ranks(base_url, auth, body, model, ranks, requested)
        except Exception as error:
            requests[phase] += getattr(error, "request_attempts", 0)
            requests["total"] = requests["initial"] + requests["verification"]
            raise
        requests[phase] += len(requested)
        requests["total"] = requests["initial"] + requests["verification"]
        return value

    try:
        metrics = _read_metrics(base_url, auth, model)
        ranks = sorted(metrics["prefix_cache_queries_total"])
        report.update(ranks=ranks, visible_rank_count=len(ranks))
        if len(ranks) != dp:
            raise RuntimeError(f"Expected {dp} visible Prefill ranks on this one endpoint, found {ranks}; routing is not independently confirmed")
        _checked_snapshot(metrics, ranks)
        config = metrics.get("cache_config_info") or {}
        if any(str(config.get(rank, {}).get("enable_prefix_caching", "")).casefold() == "false" for rank in ranks):
            raise RuntimeError("Prefill prefix caching is disabled")

        bodies = []
        for prefix in prefixes:
            request = {
                "model": model, "messages": [{"role": "user", "content": prefix}],
                "max_tokens": 1, "temperature": 0, "ignore_eos": True, "stream": False,
            }
            if enable_thinking:
                request["chat_template_kwargs"] = {"enable_thinking": True}
            body = json.dumps(request, ensure_ascii=False).encode()
            bodies.append(body)
            results.append(send(body, ranks, "initial"))

        verification = []
        for body, result in zip(bodies, results):
            required = {rank: _required_hit(result[rank]["prompt_tokens"], config.get(rank, {})) for rank in ranks}
            verify = [rank for rank in ranks
                      if required[rank] and (len(prefixes) > 1 or result[rank]["cached_tokens"] < required[rank])]
            # Preserve the existing single confirmation pass. There is no
            # automatic request loop when caching or routing cannot be proven.
            if verify:
                result.update(send(body, verify, "verification"))
            verification.append(required)
        report["route_verified"] = True

        states = []
        for result, required in zip(results, verification):
            for rank in ranks:
                alignment, source = _alignment(config.get(rank, {}))
                result[rank].update(required_cached_tokens=required[rank], cache_alignment_tokens=alignment,
                                    cache_alignment_source=source, route_verified=True)
                if required[rank] is None:
                    state, reason = "unavailable", "missing usable cache alignment or block-size configuration"
                elif required[rank] == 0:
                    state, reason = "not_applicable", "prefix has no cacheable block at the reported alignment"
                elif result[rank]["cached_tokens"] < required[rank]:
                    state, reason = "failed", "reported cache hits do not cover the cacheable prefix"
                else:
                    state, reason = "verified", ""
                result[rank]["cache_verification"] = {"state": state, "reason": reason}
                states.append(state)
        state = ("failed" if "failed" in states else "unavailable" if "unavailable" in states
                 else "verified" if "verified" in states else "not_applicable")
        reason = {"failed": "one or more ranks did not reuse the full cacheable prefix",
                  "unavailable": "routing was verified, but one or more cache alignments are unavailable",
                  "not_applicable": "no prefix has a cacheable block at its reported alignment", "verified": ""}[state]
        report["cache_verification"] = {"state": state, "reason": reason}
        if state == "failed":
            raise RuntimeError(reason)
        report["state"] = "pass"
        return report
    except Exception as error:
        report.update(state="failed", reason=str(error))
        raise PrefillWarmupError(str(error), evidence=report) from error
