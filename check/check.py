import glob
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import cache
from itertools import chain
from typing import Literal

if os.name == "posix":
    import fcntl

PROM = os.environ.get("PROM_URL", "http://prometheus:9090")
RULES_DIR = "/rules"
PROM_RULES_DIR = os.environ.get("PROM_RULES_DIR", "/etc/prometheus/rules")
LOG = "/state/fault.log"
KST = timezone(timedelta(hours=9))
STEP = 5
MAX_POINTS_PER_QUERY = 11_000
BASELINE_SECONDS = 600
SCRAPE_INTERVAL = 15  # prometheus/prometheus.yml
ALERT_SERIES_LABELS = {"__name__", "alertname", "alertstate"}


def kst(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%H:%M:%S")


def fmt(sec):
    m, s = divmod(int(round(sec)), 60)
    return f"{m}분 {s}초"


def api(path, params=None):
    url = PROM + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())["data"]


def reload_prometheus():
    req = urllib.request.Request(PROM + "/-/reload", method="POST")
    urllib.request.urlopen(req, timeout=10).read()


def rule_files():
    files = glob.glob(os.path.join(RULES_DIR, "*.yml"))
    files += glob.glob(os.path.join(RULES_DIR, "*.yaml"))
    return sorted(files)


def read_rule_file(path):
    import yaml

    class RuleLoader(yaml.SafeLoader):
        def construct_object(self, node, deep=False):
            # Prometheus reads rule names, expressions and label values as strings.
            # Keep their spelling (e.g. "0012") while retaining YAML aliases and merges.
            if isinstance(node, yaml.ScalarNode):
                if node.tag == "tag:yaml.org,2002:binary":
                    return self.construct_yaml_binary(node).decode("utf-8", errors="replace")
                if node.tag != "tag:yaml.org,2002:null":
                    return self.construct_scalar(node)
            return super().construct_object(node, deep)

    with open(path) as f:
        return yaml.load(f, Loader=RuleLoader) or {}


def duration_seconds(value):
    # promtool has validated the ordered integer components, including unitless zero.
    units_ms = {"y": 31_536_000_000, "w": 604_800_000, "d": 86_400_000, "h": 3_600_000,
                "m": 60_000, "s": 1_000, "ms": 1}
    parts = re.findall(r"([0-9]+)(ms|[ywdhms])", value or "0")
    return sum(int(number) * units_ms[unit] for number, unit in parts) / 1000


def rule_text_map(values):
    return {key: value or "" for key, value in (values or {}).items() if key is not None}


def file_rules(path):
    for group in read_rule_file(path).get("groups") or []:
        labels = rule_text_map(group.get("labels"))
        for rule in group.get("rules") or []:
            declared = {"query": rule["expr"], "labels": {**labels, **rule_text_map(rule.get("labels"))}}
            if rule.get("alert"):
                kind, name = "alerting", rule["alert"]
                declared.update(duration=duration_seconds(rule.get("for")),
                                keepFiringFor=duration_seconds(rule.get("keep_firing_for")),
                                annotations=rule_text_map(rule.get("annotations")))
            else:
                kind, name = "recording", rule["record"]
            yield (os.path.basename(path), group["name"], kind, name), declared


def loaded_rules(checked_paths):
    found = {}
    for g in api("/api/v1/rules", {"exclude_alerts": "true"})["groups"]:
        if os.path.normpath(g["file"]) not in checked_paths:
            continue
        base = os.path.basename(g["file"])
        for r in g["rules"]:
            if r.get("type") in {"alerting", "recording"}:
                found.setdefault((base, g["name"], r["type"], r["name"]), []).append(r)
    return found


def metric_names(node):
    if isinstance(node, list):
        for child in node:
            yield from metric_names(child)
    elif isinstance(node, dict):
        if node.get("type") in {"vectorSelector", "matrixSelector"}:
            for matcher in node["matchers"]:
                if matcher["name"] == "__name__" and matcher["type"] == "=" and matcher["value"]:
                    yield matcher["value"]
        else:
            for child in node.values():
                yield from metric_names(child)


def check_rules():
    files = rule_files()
    if not files:
        print("룰 파일이 없음 (prometheus/rules/의 .yml 또는 .yaml)")
        return 1

    print("1) 문법")
    syntax_ok = True
    for f in files:
        r = subprocess.run(["promtool", "check", "rules", f], capture_output=True, text=True)
        if r.returncode == 0:
            print(f"   통과  {os.path.basename(f)}")
        else:
            syntax_ok = False
            print(f"   실패  {os.path.basename(f)}")
            for line in (r.stdout + r.stderr).strip().splitlines():
                print(f"         {line}")
    if not syntax_ok:
        print("\n문법 오류가 있어서 여기서 멈춤. 고친 뒤 다시 실행.")
        return 1

    expected = defaultdict(list)
    for path in files:
        for key, rule in file_rules(path):
            expected[key].append(rule)
    if not any(kind == "alerting" for _, _, kind, _ in expected):
        print("\n알람 룰이 없음. rules에 alert 항목을 추가한 뒤 다시 실행.")
        return 1
    reload_prometheus()

    print("\n2) 로드 (Prometheus가 실제로 읽었나)")
    checked_paths = {os.path.normpath(os.path.join(PROM_RULES_DIR, os.path.basename(f))) for f in files}
    deadline = time.monotonic() + 45
    while True:
        found = loaded_rules(checked_paths)
        waiting = any(
            len(found.get(key, ())) < len(rules) or any(r.get("health", "unknown") == "unknown" for r in found[key])
            for key, rules in expected.items()
        )
        if not waiting or time.monotonic() >= deadline:
            break
        time.sleep(3)

    @cache
    def format_query(expr):
        return api("/api/v1/format_query", {"query": expr})

    def settings(rule, kind):
        fields = {"expr": format_query(rule["query"]), "labels": rule.get("labels") or {}}
        if kind == "alerting":
            # The API returns float seconds; rule files specify at most millisecond precision.
            fields.update(for_seconds=round(float(rule["duration"]), 3),
                          keep_firing_for_seconds=round(float(rule["keepFiringFor"]), 3),
                          annotations=rule.get("annotations") or {})
        return json.dumps(fields, ensure_ascii=False, sort_keys=True)

    load_ok = True
    for key in sorted(expected.keys() | found.keys()):
        base, group, kind, name = key
        title = f"record {name}" if kind == "recording" else name
        matches = found.get(key, ())
        declared = expected.get(key, ())
        count = len(declared)
        wanted = Counter(settings(rule, kind) for rule in declared)
        loaded = Counter(settings(rule, kind) for rule in matches)
        if wanted != loaded:
            load_ok = False
            detail = "로드된 룰 설정이 파일과 다름"
            if len(matches) != count:
                detail = f"파일에 {count}개, Prometheus에 {len(matches)}개"
            print(f"   실패  {title} ({base}, {group}): {detail}")
            for source, difference in (("파일에만", wanted - loaded), ("Prometheus에만", loaded - wanted)):
                for definition, copies in difference.items():
                    print(f"         {source} {copies}개  {definition}")
        for rule in matches:
            label = title
            if count > 1 or len(matches) > 1:
                label += " " + json.dumps(rule.get("labels", {}), ensure_ascii=False, sort_keys=True)
            if rule.get("health") != "ok":
                load_ok = False
                print(f"   실패  {label}: {rule.get('health')} {rule.get('lastError', '')}")
            else:
                print(f"   평가 정상  {label}")

    print("\n3) 지표 존재 (룰이 이름으로 지정한 지표가 실제로 있나)")
    known = set(api("/api/v1/label/__name__/values"))
    metric_ok = True
    for (_, _, kind, name), rules in expected.items():
        title = f"record {name}" if kind == "recording" else name
        for rule in rules:
            parsed = api("/api/v1/parse_query", {"query": rule["query"]})
            names = set(metric_names(parsed))
            missing = sorted(n for n in names if n not in known)
            if missing:
                metric_ok = False
                print(f"   실패  {title}: 없는 지표 {', '.join(missing)}")
            else:
                print(f"   통과  {title}: {', '.join(sorted(names)) or '고정 지표명 없음'}")

    ok = load_ok and metric_ok
    print("\n결과:", "모두 통과" if ok else "실패 항목 있음")
    return 0 if ok else 1


def episodes(times):
    out = []
    for t in sorted(times):
        if out and round(t - out[-1][1], 3) <= STEP:
            out[-1][1] = t
        else:
            out.append([t, t])
    return [(a, b + STEP) for a, b in out]


def alert_history(start: float, end: float, *, source_times=False):
    """Page the inclusive Prometheus range on one continuous evaluation grid."""
    query = "timestamp(ALERTS)" if source_times else "ALERTS"
    while start <= end:
        page_end = min(end, start + (MAX_POINTS_PER_QUERY - 1) * STEP)
        yield from api("/api/v1/query_range", {
            "query": query, "start": start, "end": page_end, "step": STEP,
        })["result"]
        start += MAX_POINTS_PER_QUERY * STEP


@dataclass(frozen=True, slots=True)
class ObservationGap:
    timestamp: float
    reason: Literal[
        "coverage", "restart", "unknown", "app_coverage", "app_restart",
        "traffic_silent", "traffic_unknown", "app_boundary", "rule_failure", "rule_coverage", "rule_boundary",
        "alert_ambiguous", "alert_unmatched", "alert_missing", "alert_added", "alert_duplicate", "alert_for_changed",
        "alert_keep_firing_for_changed", "alert_keep_firing_for_unknown",
        "alert_interval_changed", "alert_interval_unknown",
        "alert_query_changed", "alert_query_unknown", "alert_inputs_changed", "alert_inputs_unknown",
    ] = "coverage"
    group: str | None = None
    until: float | None = None
    # Attribution evidence is separate from the first gap shown to the user.
    reload_epochs: frozenset[float | None] = field(default=frozenset(), compare=False)
    reload_window: tuple[float, float] | None = field(default=None, compare=False)
    rule: str | None = None
    observed_labels: dict[str, str] | None = field(default=None, hash=False)
    observed_for_seconds: float | None = None
    observed_keep_firing_for_seconds: float | None = None
    observed_interval_seconds: float | None = None

    def report(self):
        data = {"reason": self.reason, "group": self.group, "timestamp": self.timestamp, "until": self.until}
        if self.rule:
            data["rule"] = self.rule
        if self.observed_labels is not None:
            data["observed_labels"] = self.observed_labels
        if self.observed_for_seconds is not None:
            data["observed_for_seconds"] = self.observed_for_seconds
        if self.observed_keep_firing_for_seconds is not None:
            data["observed_keep_firing_for_seconds"] = self.observed_keep_firing_for_seconds
        if self.observed_interval_seconds is not None:
            data["observed_interval_seconds"] = self.observed_interval_seconds
        return data


def raw_observations(job: str, metrics: str, start: float, query_end: float):
    # The range selector excludes its left edge. Include the full freshness allowance.
    duration_ms = math.ceil((query_end - start + 2 * SCRAPE_INTERVAL) * 1000) + 1
    return api("/api/v1/query", {
        "query": f'{{job="{job}",__name__=~"{metrics}"}}[{duration_ms}ms]',
        "time": query_end,
    })["result"]


def first_prometheus_gap(start: float, end: float) -> ObservationGap | None:
    """Check raw self-scrapes and bounded process evidence over [start, end)."""
    freshness = 2 * SCRAPE_INTERVAL
    now = time.time()
    query_end = math.floor(min(now, end + freshness) * 1000) / 1000
    series = raw_observations("prometheus", "up|process_start_time_seconds", start, query_end)
    process_series = [
        sorted((float(ts), float(value)) for ts, value in s["values"] if float(ts) <= query_end)
        for s in series if s["metric"]["__name__"] == "process_start_time_seconds"
    ]
    process_samples = [sample for samples in process_series for sample in samples]
    first_restart = min((
        restart for samples in process_series
        if (restart := first_process_restart(samples, start, end)) is not None
    ), default=None)
    samples = sorted(
        (float(ts), float(value)) for s in series
        if s["metric"]["__name__"] == "up"
        for ts, value in s["values"] if float(ts) < end
    )
    gap = first_raw_scrape_gap(samples, start, end)
    if first_restart is not None and (gap is None or first_restart <= gap):
        return ObservationGap(first_restart, reason="restart")
    if gap is not None:
        return ObservationGap(gap)
    # A recent restart may not have reached its first self-scrape yet.
    if end > now - freshness and process_samples and max(ts for ts, _ in process_samples) < end:
        try:
            runtime = api("/api/v1/status/runtimeinfo")
            started = datetime.fromisoformat(runtime["startTime"]).timestamp()
        except (OSError, KeyError, TypeError, ValueError):
            return ObservationGap(end, reason="unknown")
        if start <= started < end:
            return ObservationGap(started, reason="restart")
    return None


def first_process_restart(samples: list[tuple[float, float]], start: float, end: float) -> float | None:
    """Bound jittered process epochs by the previous process's last raw sample."""
    first_restart = None
    previous = None
    for ts, started in samples:
        if previous is None or started != previous[1]:
            restart = started if start <= started < end else None
            if previous is not None and started <= previous[0]:
                # A changed epoch cannot predate a scrape proving the old process alive.
                # Keep this bound for the entire new epoch, including repeated samples.
                restart = max(start, previous[0]) if start <= ts and previous[0] < end else None
            if restart is not None and (first_restart is None or restart < first_restart):
                first_restart = restart
        previous = (ts, started)
    return first_restart


def first_raw_scrape_gap(samples: list[tuple[float, float]], start: float, end: float) -> float | None:
    """Return the first interruption in sorted successful/failed scrape samples before end."""
    freshness = 2 * SCRAPE_INTERVAL
    leading = [(ts, value) for ts, value in samples if ts <= start]
    if not leading:
        return start
    previous, value = leading[-1]
    if value != 1 or start > previous + freshness:
        return start
    for ts, value in samples:
        if ts <= start:
            continue
        if ts > previous + freshness:
            return previous + freshness
        if value != 1:
            return ts
        previous = ts
    if end > previous + freshness:
        return previous + freshness
    return None


def raw_app_series(series, name):
    return [row for row in series
            if row["metric"].get("job") == "app" and row["metric"].get("__name__") == name]


def app_target(row):
    labels = row["metric"].copy()
    if labels.pop("__name__") == "http_requests_total":
        for name in ("endpoint", "method", "status"):
            # Prometheus prefixes the application's label on a target label collision.
            while f"exported_{name}" in labels:
                name = f"exported_{name}"
            labels.pop(name, None)
    return frozenset(labels.items())


def app_up_by_target(series, end):
    """Ignore targets that first appeared at or after the observation cutoff."""
    return {app_target(row): row["values"] for row in raw_app_series(series, "up")
            if any(float(ts) < end for ts, _ in row["values"])}


def first_app_gap(series, start: float, end: float) -> ObservationGap | None:
    """Compare each app target's raw up and process samples over [start, end)."""
    targets = app_up_by_target(series, end)
    if not targets:
        return ObservationGap(start, "app_coverage")
    processes = {app_target(row): row["values"] for row in raw_app_series(series, "process_start_time_seconds")}
    gaps = []
    for target, values in targets.items():
        up = sorted((float(ts), float(value)) for ts, value in values if float(ts) < end)
        epochs = sorted((float(ts), float(value)) for ts, value in processes.get(target, ()))
        # Process evidence may be scraped after the window, even for a restart inside it.
        valid_epochs = [(ts, value) for ts, value in epochs if math.isfinite(value) and value > 0]
        restart = first_process_restart(valid_epochs, start, end)
        if restart is not None:
            gaps.append(ObservationGap(restart, "app_restart"))
        process_coverage = [(ts, int(math.isfinite(value) and value > 0)) for ts, value in epochs if ts < end]
        for samples in (up, process_coverage):
            gap = first_raw_scrape_gap(samples, start, end)
            if gap is not None:
                gaps.append(ObservationGap(gap, "app_coverage"))
    return min(gaps, key=lambda gap: (gap.timestamp, gap.reason != "app_restart"), default=None)


def target_request_gap(snapshots, start, end, flat_changes) -> ObservationGap | None:
    """Validate one target's counters and record intervals proven to have no requests."""
    freshness = 2 * SCRAPE_INTERVAL
    leading = max((ts for ts in snapshots if ts <= start), default=None)
    if leading is None:
        return ObservationGap(start, "traffic_unknown")
    previous_ts = leading
    previous = {}
    for ts in sorted(ts for ts in snapshots if ts >= leading):
        covered_to = min(ts, end)
        if covered_to > previous_ts + freshness:
            return ObservationGap(previous_ts + freshness, "traffic_unknown")
        if ts > previous_ts + freshness:
            break  # A gap outside the run cannot establish silence within it.
        current = snapshots[ts]
        comparable = current and previous.keys() <= current.keys() and all(
            math.isfinite(value) and value >= previous.get(label, 0) for label, value in current.items()
        )
        if not comparable:
            if ts < end:
                return ObservationGap(max(start, ts), "traffic_unknown")
            break
        if previous and all(value == previous.get(label, 0) for label, value in current.items()):
            flat_changes[max(start, previous_ts)] += 1
            flat_changes[covered_to] -= 1
        if ts >= end:
            break
        previous_ts, previous = ts, current
    if end > previous_ts + freshness:
        return ObservationGap(previous_ts + freshness, "traffic_unknown")
    return None


def first_request_gap(series: list[dict], start: float, end: float) -> ObservationGap | None:
    """Require continuous counters per target, but check traffic across the whole app."""
    freshness = 2 * SCRAPE_INTERVAL
    by_target = {
        target: {float(ts): {} for ts, value in values
                 if float(value) == 1 and float(ts) + freshness >= start and float(ts) <= end + freshness}
        for target, values in app_up_by_target(series, end).items()
    }
    if not by_target:
        return ObservationGap(start, "traffic_unknown")
    for label_set, counter in enumerate(raw_app_series(series, "http_requests_total")):
        snapshots = by_target.get(app_target(counter), {})
        for ts, value in counter["values"]:
            timestamp = float(ts)
            if timestamp in snapshots:
                snapshots[timestamp][label_set] = float(value)

    flat_changes = Counter()
    gaps = []
    for snapshots in by_target.values():
        gap = target_request_gap(snapshots, start, end, flat_changes)
        if gap is not None:
            gaps.append(gap)

    # Scrape clocks can differ. Count only the overlap of proven idle intervals.
    idle = 0
    silent_since = None
    for ts, change in sorted(flat_changes.items()):
        idle += change
        if idle == len(by_target):
            if silent_since is None:
                silent_since = ts
        elif silent_since is not None:
            if ts >= silent_since + SCRAPE_INTERVAL:
                gaps.append(ObservationGap(silent_since, "traffic_silent"))
                break
            silent_since = None
    return min(gaps, key=lambda gap: gap.timestamp, default=None)


def closing_scrapes(rows, metric: str, end: float, query_end: float) -> set:
    """Target and timestamp pairs with usable evidence at or just after the cutoff."""
    samples = set()
    for row in raw_app_series(rows, metric):
        for ts, value in reversed(row["values"]):
            ts, value = float(ts), float(value)
            if ts < end:
                break
            if ts > query_end or not math.isfinite(value) or value < 0:
                continue
            if (metric == "up" and value != 1) or (metric == "process_start_time_seconds" and value == 0):
                continue
            samples.add((app_target(row), ts))
    return samples


def first_workload_gap(start: float, end: float) -> ObservationGap | None:
    """Freeze the observation window while waiting for the app scrape that closes it."""
    deadline = end + 2 * SCRAPE_INTERVAL
    metrics = ("up", "process_start_time_seconds", "http_requests_total")
    while True:
        now = time.time()
        query_end = math.floor(min(now, deadline) * 1000) / 1000
        rows = raw_observations("app", "|".join(metrics), start, query_end)
        gap = first_app_gap(rows, start, end) or first_request_gap(rows, start, end)
        if gap is not None:
            return gap
        # A restart between the last scrape and the CLI invocation is still invisible.
        # Only a subsequent successful scrape of the same target closes that tail.
        closing = [closing_scrapes(rows, name, end, query_end) for name in metrics]
        targets = app_up_by_target(rows, end)
        closed = {target for target, _ in set.intersection(*closing)}
        pending = targets.keys() - closed
        if not pending:
            return None
        if now >= deadline:
            return ObservationGap(end, "app_boundary")
        last_scrape = max(float(ts) for target in pending for ts, _ in targets[target])
        delay = max(1.0, last_scrape + SCRAPE_INTERVAL + 0.5 - now)
        time.sleep(min(delay, deadline - now))


RULE_GROUP_SIZE = "prometheus_rule_group_rules"
RULE_FAILURES = "prometheus_rule_evaluation_failures_total"
RULE_RELOAD = "prometheus_config_last_reload_success_timestamp_seconds"
PROCESS_START = "process_start_time_seconds"


@dataclass
class RuleScrape:
    up: float | None = None
    reload_ts: float | None = None
    process_start: float | None = None
    sizes: dict[str, float] = field(default_factory=dict)
    failures: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class FailureRound:
    start: float
    end: float
    reload_ts: float
    first: int
    last: int
    rules: frozenset[str]

    @classmethod
    def from_event(cls, event):
        first, last = event.get("first_failure"), event.get("last_failure")
        names = event.get("rules")
        times = [event.get(k) for k in ("process_start", "reload_ts", "evaluation_ts", "evaluation_end", "ts")]
        if (type(first) is not int or type(last) is not int or not 0 < first <= last
                or not isinstance(names, list) or not names or len(names) > last - first + 1
                or not all(isinstance(name, str) and name for name in names)
                or not all(type(t) in (int, float) and math.isfinite(t) for t in times)
                or not 0 < times[0] <= times[1] <= times[2] <= times[3] <= times[4]):
            return None
        return cls(times[2], times[3], times[1], first, last, frozenset(names))


@dataclass
class CounterHistory:
    rounds: list[FailureRound] = field(default_factory=list)
    latest_ends: list[float] = field(default_factory=list)
    conflicts: set[FailureRound] = field(default_factory=set)
    # New reload timestamp -> (previous reload timestamp, unchanged counter).
    bridges: dict[float, set[tuple[float, int]]] = field(default_factory=lambda: defaultdict(set))

    def index_rounds(self):
        self.rounds = sorted(set(self.rounds), key=lambda r: (r.start, r.end))
        self.latest_ends.clear()
        self.conflicts.clear()
        latest = None
        for record in self.rounds:
            # One group cannot run two iterations at once, even if their ordinals agree with the scrapes.
            if latest is not None and record.start < latest.end:
                self.conflicts.update((latest, record))
            if latest is None or record.end > latest.end:
                latest = record
            self.latest_ends.append(latest.end)

    def candidates(self, group, previous, current, lower, upper):
        """Intersect round times, then exclude ordinals proven to belong to a neighboring scrape."""
        first = bisect_left(self.latest_ends, lower)
        stop = bisect_right(self.rounds, upper, lo=first, key=lambda r: r.start)
        for record in self.rounds[first:stop]:
            if record.end < lower:
                continue
            if (record.start <= lower and record.reload_ts == previous.reload_ts
                    and previous.process_start == current.process_start
                    and record.last <= previous.failures.get(group, math.nan)):
                continue
            if (record.end > upper and record.reload_ts == current.reload_ts
                    and record.first > current.failures.get(group, math.nan)):
                continue
            yield record

    def ordinal_ranges(self, previous, current, before, after):
        # The same group key may have been deleted and recreated with reused ordinals.
        limits = {}
        while current > previous:
            links = self.bridges.get(current, ())
            if len(links) != 1:
                return {}
            prior_epoch, count = next(iter(links))
            if not before <= count <= after:
                return {}
            limits[current] = (count, after)
            current, after = prior_epoch, count
        limits[previous] = (before, after)
        return limits if current == previous else {}


def run_rule_evidence(run_id):
    histories = defaultdict(CounterHistory)
    active = False
    with open(LOG) as log:
        if os.name == "posix":
            fcntl.flock(log, fcntl.LOCK_SH)
        for line in log:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("run_id") != run_id:
                continue
            kind = event["event"]
            if kind in {"off", "stopped", "replaced"}:
                break
            if kind == "on":
                active = True
            if not active or not isinstance(event.get("group"), str):
                continue
            if kind == "rule_failures":
                record = FailureRound.from_event(event)
                if record is not None:
                    histories[event["group"], event["process_start"]].rounds.append(record)
            elif kind == "rule_counter_continuity":
                previous, epoch = event.get("previous_reload_ts"), event.get("reload_ts")
                process, count = event.get("process_start"), event.get("failures")
                times = (process, previous, epoch, event.get("ts"))
                if (all(type(t) in (int, float) and math.isfinite(t) for t in times)
                        and 0 < process <= previous < epoch <= event["ts"] and type(count) is int and count >= 0):
                    histories[event["group"], process].bridges[epoch].add((previous, count))
    for history in histories.values():
        history.index_rounds()
    return histories


def failing_rules(history, records, group, previous, current, lower, upper, start, end):
    """Reconcile every failure-counter increment between these two self-scrapes."""
    if not history or not previous.process_start or previous.process_start != current.process_start:
        return None
    if not previous.reload_ts or not current.reload_ts:
        return None
    before = previous.failures.get(group)
    if before is None:
        return None
    after = current.failures[group]
    limits = history.ordinal_ranges(previous.reload_ts, current.reload_ts, before, after)
    count = before
    names = set()
    for record in records:
        crosses_scrape = record.start <= lower or record.end > upper
        if record in history.conflicts or (crosses_scrape and previous.reload_ts != current.reload_ts):
            return None
        bounds = limits.get(record.reload_ts)
        if (not bounds or not bounds[0] < record.first <= record.last <= bounds[1] or record.first != count + 1
                or not previous.reload_ts <= record.reload_ts <= min(current.reload_ts, record.start)
                or (record.reload_ts != previous.reload_ts and record.reload_ts <= lower)
                or (current.reload_ts <= record.start and record.reload_ts != current.reload_ts)):
            return None
        if record.start < end and record.end >= start:
            names.update(record.rules)
        count = record.last
    return names if count == after else None


def target_rule_gaps(scrapes: dict[float, RuleScrape], start: float, end: float, evidence):
    leading = max((ts for ts in scrapes if ts <= start), default=None)
    freshness = 2 * SCRAPE_INTERVAL
    if leading is None or start - leading > freshness:
        yield ObservationGap(start, "rule_coverage")
        return

    previous_ts = leading
    previous = scrapes[leading]
    known_groups = set()
    last_issue = {}
    seen_epochs = defaultdict(set)
    for (_, process), history in evidence.items():
        seen_epochs[process].update(r.reload_ts for r in history.rounds)
        for epoch, links in history.bridges.items():
            seen_epochs[process].add(epoch)
            seen_epochs[process].update(prior for prior, _ in links)
    for ts in sorted(t for t in scrapes if t >= leading):
        sample = scrapes[ts]
        if ts >= end and sample.up == 0:
            continue  # A later successful scrape may still close the window.
        if ts - previous_ts > freshness or sample.up != 1 or not (sample.sizes or sample.failures):
            yield ObservationGap(max(start, previous_ts), "rule_coverage")
            return
        # A missing group counter invalidates that group's evidence. Other groups still have to close the window.
        epochs = {previous.reload_ts}
        if sample.reload_ts is None or sample.reload_ts < end:
            epochs.add(sample.reload_ts)
        window = max(start, previous_ts), max(start, min(ts, end))
        epochs.update(epoch for epoch in seen_epochs[sample.process_start] if window[0] < epoch < window[1])
        epochs = frozenset(epochs)
        current_groups = sample.sizes.keys() | sample.failures.keys()
        for group in current_groups | known_groups:
            size = sample.sizes.get(group, math.nan)
            value = sample.failures.get(group, math.nan)
            prior = previous.failures.get(group, math.nan) if group in known_groups else 0
            history = evidence.get((group, sample.process_start))
            records = history.candidates(group, previous, sample, previous_ts, ts) if history else ()
            if not all(math.isfinite(v) and v >= 0 for v in (size, value, prior)) or value < prior:
                last_issue[group, None] = ObservationGap(max(start, previous_ts), "rule_coverage", group)
            elif ts != leading and value > prior:
                # Counters timestamp the scrapes, not the failed evaluation itself.
                names = failing_rules(history, records, group, previous, sample, previous_ts, ts, start, end)
                owners = (None,) if names is None else sorted(names)
                for name in owners:
                    last_issue[group, name] = ObservationGap(previous_ts, "rule_failure", group, ts, rule=name)
            elif previous.reload_ts != sample.reload_ts and any(
                    r.start < end and r.end >= start for r in records):
                # A reset across a reload can mask a witnessed failure even on a flat raw counter.
                last_issue[group, None] = ObservationGap(max(start, previous_ts), "rule_coverage", group)
        # A later range or offset selector can still read the earlier missing samples.
        for issue in last_issue.values():
            yield replace(issue, reload_epochs=epochs, reload_window=window)
        if ts >= end:
            return
        known_groups.update(current_groups)
        previous_ts, previous = ts, sample
    if end - previous_ts > freshness:
        yield ObservationGap(previous_ts, "rule_coverage")
    else:
        yield ObservationGap(end, "rule_boundary")


def first_group_gaps(gaps):
    first = {}
    for gap in gaps:
        first.setdefault((gap.group, gap.rule), gap)
    return list(first.values())


def observed_rule_gaps(rows, start: float, end: float, evidence=None) -> list[ObservationGap]:
    targets = {}
    for row in rows:
        labels = row["metric"]
        name = labels["__name__"]
        if labels.get("job") != "prometheus" or name not in {"up", RULE_GROUP_SIZE, RULE_FAILURES, RULE_RELOAD, PROCESS_START}:
            continue
        target = frozenset((k, v) for k, v in labels.items() if k not in {"__name__", "rule_group"})
        scrapes = targets.setdefault(target, defaultdict(RuleScrape))
        for ts, value in row["values"]:
            sample = scrapes[float(ts)]
            if name == "up":
                sample.up = float(value)
            elif name == PROCESS_START:
                sample.process_start = float(value)
            elif name == RULE_RELOAD:
                epoch = float(value)
                if math.isfinite(epoch) and 0 < epoch <= float(ts):
                    sample.reload_ts = epoch
            elif group := labels.get("rule_group"):
                values = sample.sizes if name == RULE_GROUP_SIZE else sample.failures
                values[group] = float(value)
    observed = [scrapes for scrapes in targets.values() if scrapes and min(scrapes) < end]
    if not observed:
        return [ObservationGap(start, "rule_coverage")]
    # The live observer reads one Prometheus process. Multiple self-targets are ambiguous.
    evidence = evidence if len(observed) == 1 and evidence else {}
    gaps = (gap for scrapes in observed for gap in target_rule_gaps(scrapes, start, end, evidence))
    return sorted(gaps, key=lambda g: (g.reload_window or (g.timestamp, g.timestamp), g.timestamp, g.group or ""))


def rule_evaluation_gaps(start: float, end: float, run_id=None) -> list[ObservationGap]:
    deadline = end + 2 * SCRAPE_INTERVAL
    while True:
        now = time.time()
        query_end = math.floor(min(now, deadline) * 1000) / 1000
        rows = raw_observations("prometheus", f"up|{RULE_GROUP_SIZE}|{RULE_FAILURES}|{RULE_RELOAD}|{PROCESS_START}", start, query_end)
        gaps = observed_rule_gaps(rows, start, end)
        if now >= deadline or not any(gap.reason == "rule_boundary" for gap in gaps):
            if run_id and not any(gap.group is None for gap in gaps):
                # Receipts can arrive while the CLI waits for the closing self-scrape.
                evidence = run_rule_evidence(run_id)
                if evidence:
                    return observed_rule_gaps(rows, start, end, evidence)
            return gaps
        last = max(float(ts) for row in rows if row["metric"]["__name__"] == "up" for ts, _ in row["values"])
        time.sleep(min(max(1.0, last + SCRAPE_INTERVAL + 0.5 - now), deadline - now))


@dataclass
class RuleObservations:
    name: str
    labels: dict[str, str]
    duration: float | None = None
    file: str | None = None
    group: str | None = None
    gaps: tuple[ObservationGap, ...] = ()
    keep_firing_for: float | None = None
    interval: float | None = None
    firing_times: set[float] = field(default_factory=set)
    pending_by_labels: dict[frozenset[tuple[str, str]], set[float]] = field(default_factory=dict)
    attribution_gaps: dict[str, ObservationGap] = field(default_factory=dict)

    def matches(self, observed: dict[str, str]) -> bool:
        # Templates are expanded by Prometheus. Only literal output labels can rule out a match.
        return all(
            "{{" in value or observed.get(key, "") == value
            for key, value in self.labels.items() if key not in ALERT_SERIES_LABELS
        )

    def record_attribution_gap(self, reason, timestamp, labels):
        # Keep one reproducible example per reason across instances and query pages.
        previous = self.attribution_gaps.get(reason)
        if previous is None or timestamp < previous.timestamp or (
            timestamp == previous.timestamp and sorted(labels.items()) < sorted(previous.observed_labels.items())
        ):
            self.attribution_gaps[reason] = ObservationGap(timestamp, reason, self.group, observed_labels=labels)


def alert_identity(rule):
    return rule["file"], rule["group"], rule["name"], tuple(sorted(rule["labels"].items()))


def alert_setting_gaps(snapshot, epochs, fault_on, observed_end):
    """Keep the first incompatible reload even if a later one restores the rule."""
    changes = {}
    reloads = [(ts, epochs[ts]) for ts in sorted(epochs) if fault_on <= ts < observed_end]
    for rule in snapshot:
        key = alert_identity(rule)
        original_query = rule.get("query_sha256")
        original_inputs = rule.get("inputs_sha256")
        for epoch, graph in reloads:
            current = graph.get(key)
            if current is None:
                reason = "alert_duplicate" if key in graph else "alert_missing"
                changes[key] = ObservationGap(epoch, reason, rule["group"])
                break
            if current["duration"] != rule["duration"]:
                changes[key] = ObservationGap(epoch, "alert_for_changed", rule["group"],
                                              observed_for_seconds=current["duration"])
                break
            # Old snapshots may lack both timings. A recorded zero is distinct from an unknown value.
            keep = current.get("keep_firing_for")
            if keep != rule.get("keep_firing_for"):
                known = keep is not None and rule.get("keep_firing_for") is not None
                reason = "alert_keep_firing_for_changed" if known else "alert_keep_firing_for_unknown"
                changes[key] = ObservationGap(epoch, reason, rule["group"], observed_keep_firing_for_seconds=keep)
                break
            interval = current.get("interval")
            if interval != rule.get("interval"):
                known = interval is not None and rule.get("interval") is not None
                reason = "alert_interval_changed" if known else "alert_interval_unknown"
                changes[key] = ObservationGap(epoch, reason, rule["group"], observed_interval_seconds=interval)
                break
            # Older runs have no query hashes on either side of a reload.
            current_query = current.get("query_sha256")
            if original_query != current_query:
                reason = "alert_query_changed" if original_query and current_query else "alert_query_unknown"
                changes[key] = ObservationGap(epoch, reason, rule["group"])
                break
            current_inputs = current.get("inputs_sha256")
            if original_inputs != current_inputs:
                reason = "alert_inputs_changed" if original_inputs and current_inputs else "alert_inputs_unknown"
                changes[key] = ObservationGap(epoch, reason, rule["group"])
                break
    return changes


def alert_evaluation_gaps(snapshot, epochs, gaps):
    """Use only dependency graphs that can describe the failed evaluations."""
    if not gaps:
        return {}
    affected = defaultdict(dict)
    for gap in gaps:
        relevant = set(gap.reload_epochs)
        # A configuration may have been journaled and replaced between two self-scrapes.
        if gap.reload_window:
            lower, upper = gap.reload_window
            relevant.update(epoch for epoch in epochs if lower < epoch < upper)
        for rule in snapshot:
            identity = alert_identity(rule)
            for epoch in relevant or {None}:
                definition = epochs.get(epoch, {}).get(identity) or {}
                groups = definition.get("evaluation_groups")
                if groups and gap.group not in groups:
                    continue
                names = definition.get("evaluation_rules", {}).get(gap.group)
                if not groups or not names or not gap.rule or gap.rule in names:
                    affected[identity].setdefault((gap.group, gap.rule), gap)
                    break
    return {key: tuple(groups.values()) for key, groups in affected.items()}


def gap_message(gap):
    if gap.reason == "alert_missing":
        return f"{kst(gap.timestamp)} 리로드 후 활성화 당시와 동일한 룰을 찾을 수 없습니다."
    if gap.reason == "alert_added":
        return f"{kst(gap.timestamp)} 리로드로 동명 룰이 추가되어 활성화 시점부터의 결과를 집계할 수 없습니다."
    if gap.reason == "alert_duplicate":
        return f"{kst(gap.timestamp)} 리로드 후 파일·그룹·이름·라벨이 같은 룰이 여러 개입니다."
    if gap.reason == "alert_for_changed":
        return f"{kst(gap.timestamp)} 리로드로 for가 {fmt(gap.observed_for_seconds)}로 변경됐습니다."
    if gap.reason == "alert_keep_firing_for_changed":
        seconds = gap.observed_keep_firing_for_seconds
        return f"{kst(gap.timestamp)} 리로드로 울림 유지 시간(keep_firing_for)이 {seconds:.12g}초로 변경됐습니다."
    if gap.reason == "alert_keep_firing_for_unknown":
        return f"{kst(gap.timestamp)} 리로드 전후의 울림 유지 시간(keep_firing_for)을 비교할 수 없습니다."
    if gap.reason == "alert_interval_changed":
        return f"{kst(gap.timestamp)} 리로드로 룰 그룹의 평가 간격이 {gap.observed_interval_seconds:.12g}초로 변경됐습니다."
    if gap.reason == "alert_interval_unknown":
        return f"{kst(gap.timestamp)} 리로드 전후의 룰 그룹 평가 간격을 비교할 수 없습니다."
    if gap.reason == "alert_query_changed":
        return f"{kst(gap.timestamp)} 리로드로 알람 룰의 쿼리 식이 변경됐습니다."
    if gap.reason == "alert_query_unknown":
        return f"{kst(gap.timestamp)} 리로드 전후의 쿼리 식 기록이 불완전해 변경 여부를 확인할 수 없습니다."
    if gap.reason == "alert_inputs_changed":
        return f"{kst(gap.timestamp)} 리로드로 이 알람이 참조하는 룰의 구성이나 설정이 변경됐습니다."
    if gap.reason == "alert_inputs_unknown":
        return f"{kst(gap.timestamp)} 리로드 전후에 이 알람이 참조하는 룰의 설정을 비교할 수 없습니다."
    if gap.reason in {"alert_ambiguous", "alert_unmatched"}:
        labels = json.dumps(gap.observed_labels, ensure_ascii=False, sort_keys=True)
        detail = "여러 룰과 일치함" if gap.reason == "alert_ambiguous" else "어느 룰과도 일치하지 않음"
        return f"{kst(gap.timestamp)} 관측 라벨 {labels} · {detail}."
    group = f" ({gap.group})" if gap.group else ""
    if gap.reason == "rule_failure":
        if gap.rule:
            return f"룰 그룹{group}에서 {gap.rule} 평가 실패를 {kst(gap.timestamp)} ~ {kst(gap.until)} 사이에 확인했습니다."
        return f"룰 그룹{group}의 평가 실패 횟수가 {kst(gap.timestamp)} ~ {kst(gap.until)} 두 수집 시각 사이에 증가했습니다."
    if gap.reason == "rule_boundary":
        return f"집계 종료 시각 {kst(gap.timestamp)}을 확인할 Prometheus 룰 그룹 수집 기록이 없습니다."
    return f"{kst(gap.timestamp)}에 룰 그룹{group}의 평가 실패 카운터가 연속해서 수집됐는지 확인할 수 없습니다."


def reloaded_variants(snapshot, epochs, fault_on, observed_end):
    """Keep the rules active at each reload for names that gained a new identity."""
    original = {alert_identity(rule) for rule in snapshot}
    names = {rule["name"] for rule in snapshot}
    reloads = sorted(ts for ts in epochs if fault_on <= ts < observed_end)
    changed = names.intersection(key[2] for ts in reloads for key in epochs[ts] if key not in original)
    if not changed:
        return {}
    # An empty list matters when every variant of a name was removed.
    variants = {name: {ts: [] for ts in reloads} for name in changed}
    for ts in reloads:
        for key in epochs[ts]:
            name = key[2]
            if name in variants:
                variants[name][ts].append(key)
    return variants


def alert_sample_groups(series, variants, observed_end):
    """Group ticks on a query page by the configuration that produced each sample."""
    for row in series:
        metric = row["metric"]
        epochs = variants.get(metric["alertname"], {})
        times = list(epochs)
        groups = defaultdict(set)
        for tick, value in row["values"]:
            tick = float(tick)
            if tick >= observed_end:
                continue
            # A range query may still return the previous rule's last sample after a reload.
            # Choose the owner by source time, but keep the grid tick for episode lengths.
            index = bisect_right(times, float(value)) if times else 0
            groups[index].add(tick)
        for index, ticks in groups.items():
            yield metric, ticks, epochs[times[index - 1]] if index else None


def summarize_rules(snapshot, series, fault_on, observed_end, affected=None, gaps=(), *, variants=None):
    affected = affected or {}
    variants = variants or {}
    by_name = {}
    by_key = defaultdict(list)
    for definition in snapshot:
        key = alert_identity(definition)
        rule = RuleObservations(definition["name"], definition["labels"], definition["duration"],
                                definition["file"], definition["group"], affected.get(key, ()),
                                keep_firing_for=definition.get("keep_firing_for"), interval=definition.get("interval"))
        by_name.setdefault(rule.name, []).append(rule)
        by_key[key].append(rule)

    added = []
    for name, history in variants.items():
        for epoch, keys in history.items():
            for key in keys:
                if key not in by_key:
                    file, group, _, labels = key
                    gap = ObservationGap(epoch, "alert_added", group)
                    rule = RuleObservations(name, dict(labels), file=file, group=group, gaps=(gap,))
                    by_key[key].append(rule)
                    added.append(rule)

    historical = {}
    for metric, ticks, active in alert_sample_groups(series, variants, observed_end):
        name = metric["alertname"]
        labels = {k: v for k, v in metric.items() if k not in ALERT_SERIES_LABELS}
        label_set = frozenset(labels.items())
        if name in by_name:
            eligible = by_name[name] if active is None else chain.from_iterable(by_key[key] for key in active)
            candidates = [rule for rule in eligible if rule.matches(labels)]
            if len(candidates) != 1:
                # An unmatched series can reflect a label change on any rule of this name.
                reason = "alert_ambiguous" if candidates else "alert_unmatched"
                observed_at = min(ticks)
                for rule in candidates or by_name[name]:
                    rule.record_attribution_gap(reason, observed_at, labels)
                continue
            owner = candidates[0]
        else:
            # Without a recorded definition, expression labels cannot be distinguished from rule labels.
            key = (name, label_set)
            if key not in historical:
                historical[key] = RuleObservations(name, labels, gaps=gaps)
            owner = historical[key]
        # Each label set must satisfy the rule's for duration independently.
        if metric["alertstate"] == "pending":
            owner.pending_by_labels.setdefault(label_set, set()).update(ticks)
        elif metric["alertstate"] == "firing":
            owner.firing_times.update(ticks)

    for rule in added:
        if rule.pending_by_labels or rule.firing_times or rule.attribution_gaps:
            by_name[rule.name].append(rule)
    rows = [*chain.from_iterable(by_name.values()), *historical.values()]
    reports = []
    rows.sort(key=lambda r: (
        r.name, r.file or "", r.group or "", sorted(r.labels.items()), r.duration or 0
    ))
    for rule in rows:
        issues = [*rule.gaps, *sorted(rule.attribution_gaps.values(), key=lambda g: (g.timestamp, g.reason))]
        if issues:
            report = {
                "name": rule.name, "configured_for_seconds": rule.duration, "evaluation_status": "withheld",
                "evaluation_gaps": [gap.report() for gap in issues],
            }
        else:
            report = alert_summary(rule, fault_on, observed_end)
        if rule.keep_firing_for is not None:
            report["configured_keep_firing_for_seconds"] = rule.keep_firing_for
        if rule.interval is not None:
            report["configured_interval_seconds"] = rule.interval
        if rule.file is None:
            if rule.labels:
                report["observed_labels"] = rule.labels
        elif len(by_name[rule.name]) > 1 or rule.attribution_gaps:
            report.update(labels=rule.labels, rule_file=rule.file, rule_group=rule.group)
        reports.append(report)
    return reports


def alert_summary(rule, fault_on, observed_end):
    fire = episodes(rule.firing_times)
    pend = [episode for times in rule.pending_by_labels.values() for episode in episodes(times)]
    before = [e for e in fire if e[0] < fault_on]
    during = [e for e in fire if fault_on <= e[0] < observed_end]
    pend_during = [e for e in pend if fault_on <= e[0] < observed_end]
    firing_seconds = sum(
        min(b, observed_end) - max(a, fault_on) for a, b in fire
        if b > fault_on and a < observed_end
    )
    longest_pending = max((min(b, observed_end) - a for a, b in pend_during), default=0)
    return {
        "name": rule.name,
        "baseline_first_firing_ts": before[0][0] if before else None,
        "continuing_firing": any(b > fault_on for _, b in before),
        "new_firing_count": len(during),
        "first_new_firing_ts": during[0][0] if during else None,
        "firing_seconds": round(firing_seconds, 3),
        "baseline_pending_count": sum(a < fault_on for a, _ in pend),
        "new_pending_count": len(pend_during),
        "longest_new_pending_seconds": round(longest_pending, 3),
        "configured_for_seconds": rule.duration,
    }


def rule_title(name, labels, file, group):
    return f"{name} {json.dumps(labels, ensure_ascii=False, sort_keys=True)} ({file} / {group})"


def print_alert(alert, fault_on, total):
    title = alert["name"]
    if "labels" in alert:
        title = rule_title(title, alert["labels"], alert["rule_file"], alert["rule_group"])
        if not alert.get("new_pending_count") and alert["configured_for_seconds"] is not None:
            title += f" · 설정 for {fmt(alert['configured_for_seconds'])}"
    elif "observed_labels" in alert:
        title += " · 관측 라벨 " + json.dumps(alert["observed_labels"], ensure_ascii=False, sort_keys=True)
    print(f"\n   {title}")
    if alert.get("evaluation_status") == "withheld":
        print("      판정 보류 · Pending과 울림 횟수·시간을 확인할 수 없음.")
        for gap in alert["evaluation_gaps"]:
            print("      " + gap_message(ObservationGap(**gap)))
        return
    first_before = alert["baseline_first_firing_ts"]
    if first_before is not None:
        print(f"      장애 전에도 울림 관측 ({kst(first_before)})")
    continuing = alert["continuing_firing"]
    if continuing:
        print("      장애 시작 전부터 이어진 울림 있음")
    first_new = alert["first_new_firing_ts"]
    if first_new is not None:
        print(f"      첫 새 울림: 장애 시작 후 {fmt(first_new - fault_on)} ({kst(first_new)})")
    new_firing = alert["new_firing_count"]
    new_pending = alert["new_pending_count"]
    if new_firing or continuing:
        rang = alert["firing_seconds"]
        print(f"      새 울림 {new_firing}회 · 장애 중 울린 시간 {fmt(rang)} / {fmt(total)} ({rang / total:.0%})")
    elif new_pending:
        print("      장애 중 울림 없음 · Pending 기록만 있음")
    else:
        print("      장애 중 울림 없음")
    if new_pending:
        longest = alert["longest_new_pending_seconds"]
        hold = alert["configured_for_seconds"]
        setting = f" (설정 for {fmt(hold)})" if hold is not None else ""
        print(f"      장애 중 시작된 Pending {new_pending}회 · 가장 길게 {fmt(longest)}{setting}")
    before = alert["baseline_pending_count"]
    if before:
        print(f"      장애 전 10분 동안 Pending {before}회 관측")


def appended_rule_settings(run_id, offset):
    settings = []
    with open(LOG) as log:
        if os.name == "posix":
            fcntl.flock(log, fcntl.LOCK_SH)
        log.seek(offset)
        for line in log:
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("run_id") != run_id:
                continue
            if event["event"] in {"off", "stopped", "replaced"}:
                break
            if event["event"] in {"rule_snapshot", "rule_dependencies"}:
                settings.append(event)
    return settings


def result(as_json: bool = False, run_id: str | None = None) -> int:
    error_output = sys.stderr if as_json else sys.stdout
    if not os.path.exists(LOG):
        print("장애 기록이 없음. fault start를 먼저 실행.", file=error_output)
        return 1
    armed = None
    recent = []
    with open(LOG) as f:
        if os.name == "posix":
            fcntl.flock(f, fcntl.LOCK_SH)
        for line in f:
            if not line.strip():
                continue
            event = json.loads(line)
            if event["event"] == "armed":
                if run_id is None or event.get("run_id") == run_id:
                    armed = event
                    recent.clear()
            elif (armed is not None and event.get("run_id") == armed.get("run_id")
                  and event["event"] in {"on", "off", "stopped", "replaced", "rule_snapshot", "rule_dependencies"}):
                recent.append(event)
        journal_offset = f.tell()
        now = time.time()
    if armed is None:
        message = "예약된 장애가 없음" if run_id is None else f"실행 기록을 찾을 수 없음: {run_id}"
        print(message, file=error_output)
        return 1
    selected_id = armed.get("run_id")
    transitions = iter(recent)
    first_transition = next((e for e in transitions if e["event"] in {"on", "stopped", "replaced"}), None)
    if first_transition is None or first_transition["event"] != "on":
        if first_transition is not None and first_transition["event"] == "replaced":
            message = "활성화 기록 없이 다른 예약으로 교체됨."
        elif first_transition is None and now < armed["start"]:
            message = f"예약 시작 전 ({kst(armed['start'])} 시작 예정)"
        elif first_transition is None and now < armed["end"]:
            message = "활성화 기록을 기다리는 중. payments의 대상 경로에 요청이 들어오는지와 장애 적용 확률(rate)을 확인하세요."
        # fault.log timestamps have millisecond precision.
        elif first_transition is not None and first_transition["ts"] < round(armed["end"], 3):
            message = "활성화 기록 없이 예약이 취소됨."
        else:
            message = "활성화 기록 없이 예약 구간이 끝남. 집계할 장애 구간이 없음. 대상 경로와 장애 적용 확률(rate)을 확인하세요."
        print(message, file=error_output)
        return 1

    on = first_transition
    fault_on = on["ts"]
    ended = [e["ts"] for e in recent if e["event"] in {"off", "stopped", "replaced"} and e["ts"] >= fault_on]
    fault_end = min(armed["end"], *ended) if ended else armed["end"]
    observed_end = min(now, fault_end)
    total = observed_end - fault_on
    if total <= 0:
        print("집계할 장애 시간이 없음", file=error_output)
        return 1

    in_progress = now < fault_end
    if not as_json:
        if selected_id is not None:
            print(f"실행 ID: {selected_id}")
        print(f"장애 켜짐: {kst(fault_on)} (예약보다 {on.get('late_by_s', 0)}초 늦음)")
        if in_progress:
            print(f"중간 결과: {kst(observed_end)}까지 ({fmt(total)} 경과, 종료 예정 {kst(fault_end)})")
        else:
            print(f"장애 끝:   {kst(fault_end)} (총 {fmt(total)})")

    baseline_start = fault_on - BASELINE_SECONDS
    gap = first_prometheus_gap(baseline_start, observed_end) or first_workload_gap(baseline_start, observed_end)
    if gap is not None:
        period = "장애 전 10분" if gap.timestamp < fault_on else "장애 중"
        reason = {
            "restart": "Prometheus 재시작 구간과 겹쳐 연속 관측을 확인할 수 없음",
            "coverage": "정상 Prometheus 자체 수집 기록이 빠져 있음",
            "unknown": "최근 Prometheus 프로세스의 연속 관측 여부를 확인할 수 없음",
            "app_coverage": "app 수집 실패 또는 앱 지표 누락으로 관측을 확인할 수 없음",
            "app_restart": "app 재시작 구간과 겹쳐 연속 관측을 확인할 수 없음",
            "traffic_silent": f"이 시점부터 {SCRAPE_INTERVAL}초 이상 앱 요청 증가가 없음",
            "traffic_unknown": "앱 요청 지표가 누락되거나 초기화되어 요청량을 확인할 수 없음",
            "app_boundary": "집계 종료 시각을 확인할 app 수집 기록이 없음",
        }[gap.reason]
        print(f"\n경고: {period} {kst(gap.timestamp)}에 {reason}.", file=error_output)
        print("      이 구간의 알람 발생 여부와 지속 시간을 판정할 수 없음.", file=error_output)
        return 1

    rule_gaps = rule_evaluation_gaps(baseline_start, observed_end, selected_id)
    snapshot = None
    epochs = {}
    if selected_id:
        # A snapshot or dependency graph can be saved while waiting for the closing scrapes.
        if in_progress:
            transitions = chain(transitions, appended_rule_settings(selected_id, journal_offset))
        # Journal order resolves captures and lifecycle transitions within the same millisecond.
        for event in transitions:
            if event["event"] in {"off", "stopped", "replaced"}:
                break
            if event["event"] not in {"rule_snapshot", "rule_dependencies"} or event["ts"] >= armed["end"]:
                continue
            if event["event"] == "rule_snapshot" and snapshot is None:
                snapshot = event["rules"]
            elif event["event"] != "rule_dependencies" or snapshot is None:
                continue
            epoch = event.get("reload_ts")
            if epoch is not None and epoch not in epochs:
                graph = {}
                for rule in event["rules"]:
                    key = alert_identity(rule)
                    graph[key] = None if key in graph else rule
                epochs[epoch] = graph
    first_gaps = first_group_gaps(rule_gaps)
    global_gaps = [gap for gap in first_gaps if gap.group is None]
    rules = snapshot or []
    affected = alert_evaluation_gaps(rules, epochs, rule_gaps)
    changes = alert_setting_gaps(rules, epochs, fault_on, observed_end)
    for key, change in changes.items():
        affected[key] = (*affected.get(key, ()), change)
    if global_gaps or ((rule_gaps or changes) and all(alert_identity(rule) in affected for rule in rules)):
        for gap in global_gaps or first_gaps:
            print(f"경고: {gap_message(gap)}", file=error_output)
        if not global_gaps:
            for (file, group, name, labels), gap in changes.items():
                print(f"경고: {rule_title(name, dict(labels), file, group)}: {gap_message(gap)}", file=error_output)
        print("      이 구간의 알람 발생 여부와 지속 시간을 판정할 수 없음.", file=error_output)
        return 1

    variants = reloaded_variants(rules, epochs, fault_on, observed_end)
    series = alert_history(baseline_start, observed_end, source_times=bool(variants))
    alerts = summarize_rules(rules, series, fault_on, observed_end, affected, tuple(first_gaps), variants=variants)
    withheld = [alert for alert in alerts if alert.get("evaluation_status") == "withheld"]
    if withheld and len(withheld) == len(alerts):
        warnings = dict.fromkeys(
            f"{alert['name']}: {gap_message(ObservationGap(**gap))}"
            for alert in withheld for gap in alert["evaluation_gaps"]
        )
        for warning in warnings:
            print(f"경고: {warning}", file=error_output)
        print("      룰별 결과를 판정할 수 없음.", file=error_output)
        return 1
    partial = bool(withheld)
    if as_json:
        print(json.dumps({
            "schema_version": 2 if partial else 1,
            **({"evaluation_status": "partial"} if partial else {}),
            **({"run_id": selected_id} if selected_id is not None else {}),
            "status": "in_progress" if in_progress else "complete",
            "rule_snapshot_status": "unavailable" if snapshot is None else "captured",
            "fault_on_ts": fault_on,
            "fault_start_late_seconds": on.get("late_by_s", 0),
            "fault_end_ts": fault_end,
            "observed_end_ts": observed_end,
            "observed_seconds": round(total, 3),
            "sample_step_seconds": STEP,
            "alerts": alerts,
        }, ensure_ascii=False, indent=2))
    else:
        if snapshot is None:
            print("\n장애 활성화 시점의 룰 설정 기록이 없어 관측된 알람만 표시합니다. 당시 for는 알 수 없습니다.")
        for alert in alerts:
            print_alert(alert, fault_on, total)
        print(f"\n시간은 {STEP}초 간격으로 조회한 근사값이며, 룰 평가 간격의 영향을 받음.")
    return int(partial)


def main():
    args = sys.argv[1:]
    try:
        if args in ([], ["rules"]):
            sys.exit(check_rules())
        if args and args[0] == "result":
            options = args[1:]
            as_json = "--json" in options
            if as_json:
                options.remove("--json")
            if not options:
                sys.exit(result(as_json=as_json))
            if len(options) == 2 and options[0] == "--run" and options[1] and not options[1].startswith("--"):
                sys.exit(result(as_json=as_json, run_id=options[1]))
        print("사용법: check [rules | result [--run ID] [--json]]", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"Prometheus에 연결하지 못함: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
