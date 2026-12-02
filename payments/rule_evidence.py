"""Identify individual failed rules only for fully observed Prometheus group iterations."""
import json
import math
import re
import time
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime

GROUP_METRIC = re.compile(
    rb'prometheus_rule_(evaluations_total|evaluation_failures_total|group_rules|group_last_evaluation_timestamp_seconds|group_last_duration_seconds)'
    rb'\{rule_group=("(?:[^"\\]|\\.)*")\} (\S+)'
)
RELOAD = b"prometheus_config_last_reload_success_timestamp_seconds"
SUCCESS = b"prometheus_config_last_reload_successful"
PROCESS = b"process_start_time_seconds"


@dataclass(frozen=True)
class Group:
    epoch: float
    process: float
    total: int
    failures: int
    size: int
    started: float
    duration: float


@dataclass(frozen=True)
class Checkpoint:
    group: Group
    sampled_at: float
    complete: bool


def groups_from_metrics(lines):
    gauges = {}
    groups = {}
    for line in lines:
        if line.startswith(b"prometheus_rule_"):
            match = GROUP_METRIC.fullmatch(line.rstrip())
            if match:
                metric, label, value = match.groups()
                groups.setdefault(json.loads(label), {})[metric] = float(value)
        elif line.startswith((RELOAD, SUCCESS, PROCESS)):
            metric, _, value = line.partition(b" ")
            gauges[metric] = float(value)

    if gauges.get(SUCCESS) != 1 or not all(math.isfinite(gauges.get(k, 0)) and gauges.get(k, 0) > 0
                                           for k in (RELOAD, PROCESS)):
        raise ValueError("missing Prometheus reload or process evidence")
    snapshots = {}
    for name, metrics in groups.items():
        if len(metrics) != 5 or not all(math.isfinite(v) and v >= 0 for v in metrics.values()):
            continue
        counters = [metrics[k] for k in (b"evaluations_total", b"evaluation_failures_total", b"group_rules")]
        if not all(v.is_integer() and v < 2**53 for v in counters):
            continue
        total, failures, size = map(int, counters)
        if size and failures <= total:
            snapshots[name] = Group(gauges[RELOAD], gauges[PROCESS], total, failures, size,
                                    metrics[b"group_last_evaluation_timestamp_seconds"], metrics[b"group_last_duration_seconds"])
    return snapshots


def read_counters(prom):
    start = time.time()
    with urllib.request.urlopen(prom + "/metrics", timeout=1) as response:
        groups = groups_from_metrics(response)
    return start, groups, time.time()


def advance(checkpoints, counters):
    """Separate completed iterations from counters incremented while rules are still running."""
    start, groups, end = counters
    following = {}
    candidates = {}
    events = []
    for name, cur in groups.items():
        prev = checkpoints.get(name)
        if not prev or prev.group.process != cur.process:
            following[name] = Checkpoint(cur, end, False)
            continue
        if cur.epoch != prev.group.epoch:
            # A surviving group keeps its completed round across a reload. Re-anchor only
            # if we caught the new configuration before it ran even one more rule.
            retained = (prev.complete and cur.epoch > prev.group.epoch and cur.started > 0
                        and cur.started + cur.duration < cur.epoch <= start
                        and replace(cur, epoch=prev.group.epoch) == prev.group)
            following[name] = Checkpoint(cur, end, retained)
            if retained:
                events.append({"event": "rule_counter_continuity", "group": name, "process_start": cur.process,
                               "previous_reload_ts": prev.group.epoch, "reload_ts": cur.epoch,
                               "failures": cur.failures})
            continue
        if cur.started == prev.group.started or cur.started + cur.duration >= start:
            # Keep the old anchor if the scrape caught only part of this iteration.
            following[name] = prev
            continue
        old = prev.group
        # All N invocations started after the old read and this entire round finished before this read.
        # Nothing else could have started in the intervening total-counter range.
        complete = (cur.started > prev.sampled_at and cur.size == old.size
                    and cur.total - old.total == cur.size and cur.failures >= old.failures)
        following[name] = Checkpoint(cur, end, complete)
        if complete and prev.complete and cur.failures > old.failures:
            candidates[name] = old.failures + 1
    return following, candidates, events


def rule_names(group, expected):
    """The API records per-rule start times on completion. Require every rule's current round."""
    rules = group["rules"]
    if not isinstance(rules, list) or len(rules) != expected.size:
        return None
    group_start = datetime.fromisoformat(group["lastEvaluation"]).timestamp()
    if abs(group_start - expected.started) > 0.000002 or group["evaluationTime"] != expected.duration:
        return None
    end = expected.started + expected.duration
    failed = []
    for rule in rules:
        ts = datetime.fromisoformat(rule["lastEvaluation"]).timestamp()
        # Python parses RFC3339 at microsecond precision; the exported gauge retains nanoseconds.
        if ts < group_start or ts > end or rule["health"] not in ("ok", "err"):
            return None
        if not isinstance(rule["name"], str) or not rule["name"]:
            return None
        if rule["health"] == "err":
            failed.append(rule["name"])
    return failed


def observe(prom, checkpoints):
    counters = read_counters(prom)
    initial = counters[1]
    following, candidates, events = advance(checkpoints, counters)
    if not candidates:
        return following, events
    with urllib.request.urlopen(prom + "/api/v1/rules?exclude_alerts=true", timeout=1) as response:
        inventory = json.load(response)
    if inventory["status"] != "success" or inventory["data"].get("groupNextToken"):
        return following, events
    _, final, _ = read_counters(prom)
    for group in inventory["data"]["groups"]:
        key = group["file"] + ";" + group["name"]
        if key not in candidates or initial[key] != final.get(key):
            continue
        cur = initial[key]
        failed = rule_names(group, cur)
        first = candidates[key]
        if failed is not None and len(failed) == cur.failures - first + 1:
            events.append({"event": "rule_failures", "group": key, "process_start": cur.process, "reload_ts": cur.epoch,
                           "first_failure": first, "last_failure": cur.failures, "rules": sorted(set(failed)),
                           "evaluation_ts": cur.started, "evaluation_end": cur.started + cur.duration})
    return following, events
