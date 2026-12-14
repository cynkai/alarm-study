import fcntl
import hashlib
import json
import logging
import math
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from functools import cache
from http.client import HTTPException
from threading import Event, Lock, Thread

from flask import Flask, jsonify, request

if __package__:
    from . import rule_evidence
else:
    import rule_evidence

STATE = "/state/active.json"
LOG = "/state/fault.log"
PROM = os.environ.get("PROM_URL", "http://prometheus:9090")
RELOAD_POLL_SECONDS = 4

app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

_lock = Lock()
_observation = None
_watched_run = None


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def observed_event(log, state) -> str | None:
    """Recover this run only; untagged observations belong to their armed segment."""
    event = None
    legacy_segment = False
    log.seek(0)
    for line in log:
        if not line.strip():
            continue
        record = json.loads(line)
        if state.get("run_id"):
            belongs = record.get("run_id") == state["run_id"]
        else:
            if record.get("event") == "armed":
                legacy_segment = (
                    not record.get("run_id")
                    and record.get("start") == state["start"]
                    and record.get("end") == state["end"]
                    and record.get("sha256") == state.get("sha256", "")[:12]
                )
                event = None
            belongs = legacy_segment and not record.get("run_id")
        if belongs:
            transition = record.get("event")
            if transition == "on" and event is None:
                event = "on"
            elif transition == "off" and event == "on":
                event = "off"
            elif transition in {"stopped", "replaced"}:
                event = transition
    return event


def last_successful_reload() -> float:
    # Read the live gauges; the most recent Prometheus self-scrape may predate a reload.
    last_reload = successful = None
    with urllib.request.urlopen(PROM + "/metrics", timeout=1) as response:
        for line in response:
            name, _, value = line.partition(b" ")
            if name == b"prometheus_config_last_reload_success_timestamp_seconds":
                last_reload = float(value)
            elif name == b"prometheus_config_last_reload_successful":
                successful = float(value)
            if last_reload is not None and successful is not None:
                break
    if successful != 1 or last_reload is None or not math.isfinite(last_reload) or last_reload <= 0:
        raise ValueError("cannot establish last successful reload")
    return last_reload


def could_match(matcher: dict, fixed_labels: dict[str, str]) -> bool:
    """Only fixed output labels can exclude a producer; expression labels may be inherited."""
    key, op, value = matcher["name"], matcher["type"], matcher["value"]
    if key not in fixed_labels:
        return True
    actual = fixed_labels[key]
    if op == "=":
        return actual == value
    if op == "!=":
        return actual != value
    if op not in {"=~", "!~"}:
        raise ValueError("unknown label matcher")
    # Prometheus fully anchors regexes. Don't interpret arbitrary RE2 patterns as Python regex.
    alternatives = value.split("|")
    if not all(re.fullmatch(r"[A-Za-z0-9_:\-]*(?:\.\*)?", item) for item in alternatives):
        return True
    matches = any(actual.startswith(item[:-2]) if item.endswith(".*") else actual == item for item in alternatives)
    return matches if op == "=~" else not matches


def query_selectors(node: dict):
    kind = node["type"]
    if kind in {"vectorSelector", "matrixSelector"}:
        yield node["matchers"]
        return
    if kind in {"numberLiteral", "stringLiteral"}:
        return
    if kind == "call":
        children = node["args"]
        if node["func"]["name"] == "info":
            raise ValueError("implicit info series")
    elif kind == "binaryExpr":
        children = [node["lhs"], node["rhs"]]
    elif kind == "aggregation":
        children = [node["expr"]]
        if node["param"] is not None:
            children.append(node["param"])
    elif kind in {"subquery", "parenExpr", "unaryExpr"}:
        children = [node["expr"]]
    else:
        raise ValueError("unknown expression node")
    for child in children:
        yield from query_selectors(child)


@dataclass
class RuleProducer:
    group: str
    name: str
    labels: dict[str, str]
    query: str | None
    interval: float | None
    duration: float | None = None
    keep_firing_for: float | None = None

    def outputs(self):
        if self.duration is None:
            yield {**self.labels, "__name__": self.name}
            return
        # Template values and expression labels cannot exclude a possible alert instance.
        fixed = {key: value for key, value in self.labels.items() if "{{" not in value}
        fixed["alertname"] = self.name
        yield {**fixed, "__name__": "ALERTS_FOR_STATE"}
        for state in ("pending", "firing"):
            yield {**fixed, "__name__": "ALERTS", "alertstate": state}

    def digest(self) -> bytes:
        definition = [self.group, self.name, self.labels, self.query, self.duration, self.keep_firing_for, self.interval]
        return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).digest()


def add_evaluation_groups(alerts, producers):
    outputs = {}
    for index, producer in enumerate(producers):
        for labels in producer.outputs():
            outputs.setdefault(labels["__name__"], []).append((index, labels))
    digests = [producer.digest() for producer in producers]

    @cache
    def inputs(query):
        if not isinstance(query, str) or not query:
            return None
        params = urllib.parse.urlencode({"query": query})
        try:
            with urllib.request.urlopen(PROM + "/api/v1/parse_query?" + params, timeout=1) as response:
                parsed = json.load(response)
            if parsed["status"] == "success":
                matched = set()
                reads_alerts = False
                for matchers in query_selectors(parsed["data"]):
                    for metric, candidates in outputs.items():
                        if not all(could_match(m, {"__name__": metric}) for m in matchers):
                            continue
                        reads_alerts |= metric in ("ALERTS", "ALERTS_FOR_STATE")
                        for index, labels in candidates:
                            if all(could_match(m, labels) for m in matchers):
                                matched.add(index)
                return matched, reads_alerts
        except (OSError, HTTPException, KeyError, TypeError, ValueError, RecursionError):
            pass
        return None

    for alert, own_group, expression in alerts:
        rules_by_group = {own_group: {alert["name"]}}
        queries = [expression]
        sources = set()
        reads_alerts = False
        while queries:
            result = inputs(queries.pop())
            if result is None:
                break  # Preserve the alert settings, but do not claim proven independence.
            matched, synthetic = result
            reads_alerts |= synthetic
            for index in matched - sources:
                upstream = producers[index]
                rules_by_group.setdefault(upstream.group, set()).add(upstream.name)
                queries.append(upstream.query)
            sources.update(matched)
        else:
            # Hash each reachable definition once, independent of rule order and cycles.
            combined = b"".join(sorted(digests[i] for i in sources))
            alert["inputs_sha256"] = hashlib.sha256(combined).hexdigest()
            if reads_alerts:
                # Synthetic series can outlive the emitting rule. Keep failure attribution conservative.
                continue
            alert["evaluation_groups"] = sorted(rules_by_group)
            alert["evaluation_rules"] = {group: sorted(rules_by_group[group]) for group in alert["evaluation_groups"]}


def rule_seconds(value) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid rule duration")
    return float(value)


def rule_snapshot(cutoff: float) -> tuple[float, list[dict]] | None:
    """Read one configuration and bind its dependency graph to the observed reload epoch."""
    try:
        with urllib.request.urlopen(PROM + "/api/v1/rules?exclude_alerts=true", timeout=1) as response:
            answer = json.load(response)
        groups = answer["data"]["groups"]
        if answer["status"] != "success" or not isinstance(groups, list) or answer["data"].get("groupNextToken"):
            raise ValueError("incomplete rule inventory")
        alerts = []
        producers = []
        for group in groups:
            file = os.path.basename(group["file"])
            group_name = group["name"]
            if not file or not isinstance(group_name, str) or not group_name or not isinstance(group["rules"], list):
                raise ValueError("invalid rule group")
            group_key = group["file"] + ";" + group_name
            interval = rule_seconds(group["interval"]) if "interval" in group else None
            if interval == 0:
                raise ValueError("invalid rule group interval")
            for rule in group["rules"]:
                name = rule["name"]
                if not isinstance(name, str) or not name:
                    raise ValueError("invalid rule name")
                query = rule.get("query")
                if not isinstance(query, str) or not query.strip():
                    query = None
                labels = rule.get("labels", {})
                if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
                    raise ValueError("invalid rule labels")
                if rule["type"] == "recording":
                    # The rules API returns effective labels after group/rule overrides.
                    producers.append(RuleProducer(group_key, name, labels, query, interval))
                    continue
                if rule["type"] != "alerting":
                    raise ValueError("invalid alerting rule")
                duration = rule_seconds(rule["duration"])
                keep = rule_seconds(rule["keepFiringFor"]) if "keepFiringFor" in rule else None
                alert = {"file": file, "group": group_name, "name": name, "labels": labels, "duration": duration}
                if keep is not None:
                    alert["keep_firing_for"] = keep
                if interval is not None:
                    alert["interval"] = interval
                if query is not None:
                    # Compare the expression Prometheus loaded without copying PromQL into fault.log.
                    alert["query_sha256"] = hashlib.sha256(query.encode()).hexdigest()
                # A label template can read additional series outside the main expression.
                if any("{{" in value and "query" in value for value in labels.values()):
                    query = None
                producers.append(RuleProducer(group_key, name, labels, query, interval, duration, keep))
                alerts.append((alert, group_key, query))
        add_evaluation_groups(alerts, producers)
        # A delayed worker may already be seeing the next rule configuration.
        reload_ts = last_successful_reload()
        if reload_ts > cutoff:
            raise ValueError("configuration changed during snapshot")
        return reload_ts, [alert for alert, _, _ in alerts]
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        app.logger.warning("알람 룰 설정을 확인하지 못함: %s", error)
        return None


def retryable_prometheus_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in (408, 429) or 500 <= error.code < 600
    return True  # Connection, timeout or incomplete HTTP response.


def save_rule_snapshot(run_id: str, activated_at: float, event: str, snapshot: tuple[float, list[dict]]) -> bool:
    reload_ts, rules = snapshot
    return save_rule_event(run_id, activated_at, {"event": event, "reload_ts": reload_ts, "rules": rules})


def save_rule_event(run_id: str, activated_at: float, details: dict) -> bool:
    global _observation
    captured_at = time.time()
    try:
        with _lock, open(LOG, "a+b", buffering=0) as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            state = load_state()
            if not state or state.get("run_id") != run_id:
                return False
            size = os.fstat(log.fileno()).st_size
            if (not activated_at <= captured_at <= time.time() < state["end"]
                    or cached_event(log, state, run_id, size) != "on"):
                return False
            if details["event"] in {"rule_snapshot", "rule_dependencies"}:
                _, last = activation_and_latest_snapshot(log, run_id)
                if details["event"] == "rule_snapshot":
                    if last is not None:
                        return True  # A concurrent worker already saved the activation settings.
                elif last is None or last.get("reload_ts") is None:
                    return False
                elif last["reload_ts"] >= details["reload_ts"]:
                    return True  # Another payments worker already recorded this or a newer epoch.
            record = {"run_id": run_id, "ts": captured_at, **details}
            line = (json.dumps(record) + "\n").encode()
            checkpoint = log.seek(0, os.SEEK_END)
            try:
                if log.write(line) != len(line):
                    raise OSError("incomplete rule snapshot write")
            except OSError:
                log.truncate(checkpoint)
                raise
            # An evidence record extends the journal without changing the fault's state.
            _observation = (run_id, checkpoint + len(line), "on")
            return True
    except OSError as error:
        app.logger.warning("알람 룰 기록을 저장하지 못함: %s", error)
        return False


def watch_rule_dependencies(run_id: str, activated_at: float, previous_reload: float) -> None:
    reloaded = Event()

    def observe_epoch(epoch: float) -> None:
        # Keep signalling on subsequent samples until a snapshot is actually saved.
        if epoch > previous_reload:
            reloaded.set()

    try:
        Thread(target=watch_rule_failures, args=(run_id, activated_at, observe_epoch), daemon=True).start()
    except RuntimeError as error:
        app.logger.warning("룰별 실패 기록을 시작하지 못함: %s", error)
    while True:
        # Fall back to polling if the counter observer is unavailable or sees no groups.
        reloaded.wait(RELOAD_POLL_SECONDS)
        reloaded.clear()
        state = load_state()
        if not state or state.get("run_id") != run_id or time.time() >= state["end"]:
            return
        try:
            current = last_successful_reload()
            if current == previous_reload:
                continue
            snapshot = rule_snapshot(current)
        except (OSError, HTTPException, ValueError):
            continue
        if snapshot is None or snapshot[0] != current:
            continue  # Retry the current epoch; never associate rules from a racing reload.
        if not save_rule_snapshot(run_id, activated_at, "rule_dependencies", snapshot):
            return
        previous_reload = current


def watch_rule_failures(run_id: str, activated_at: float, observe_epoch) -> None:
    checkpoints = {}
    while True:
        state = load_state()
        if not state or state.get("run_id") != run_id or time.time() >= state["end"]:
            return
        try:
            checkpoints, events = rule_evidence.observe(PROM, checkpoints)
        except (OSError, HTTPException, ValueError, OverflowError, KeyError, TypeError):
            checkpoints = {}
        else:
            if checkpoints:
                # All groups in this scrape share the same successful reload timestamp.
                observe_epoch(next(iter(checkpoints.values())).group.epoch)
            for details in events:
                if not save_rule_event(run_id, activated_at, details):
                    return
        time.sleep(0.6)


def record_rule_snapshot(run_id: str, activated_at: float) -> None:
    while True:
        state = load_state()
        if not state or state.get("run_id") != run_id or time.time() >= state["end"]:
            return
        try:
            snapshot = rule_snapshot(activated_at)
        except (OSError, HTTPException) as error:
            app.logger.warning("알람 룰 설정을 확인하지 못함: %s", error)
            if not retryable_prometheus_error(error):
                return
            time.sleep(RELOAD_POLL_SECONDS)
            continue
        if snapshot is not None and save_rule_snapshot(run_id, activated_at, "rule_snapshot", snapshot):
            watch_rule_dependencies(run_id, activated_at, snapshot[0])
        return


def activation_and_latest_snapshot(log, run_id):
    log.seek(0)
    scheduled_start = -math.inf
    activated_at = None
    latest = None
    for line in log:
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("run_id") != run_id:
            continue
        if record["event"] == "armed":
            scheduled_start = record["start"]
        elif record["event"] == "on" and activated_at is None:
            # Old journals rounded ts to milliseconds. Only use a cutoff known to precede activation.
            activated_at = record.get("activated_at", max(scheduled_start, record["ts"] - 0.001))
        elif record["event"] in {"rule_snapshot", "rule_dependencies"}:
            latest = record
    return activated_at, latest


def resume_rule_watch(run_id: str, now: float) -> None:
    with open(LOG, "rb") as log:
        fcntl.flock(log, fcntl.LOCK_SH)
        activated_at, last = activation_and_latest_snapshot(log, run_id)
    if last is not None:
        if last.get("reload_ts") is not None:
            watch_rule_dependencies(run_id, now, last["reload_ts"])
    elif activated_at is not None:
        record_rule_snapshot(run_id, activated_at)


def cached_event(log, state, identity, size):
    if _observation is not None and _observation[:2] == (identity, size):
        return _observation[2]
    return observed_event(log, state)


def select_parts(parts, path):
    """Sample each matching part once, in order, up to the first error response."""
    selected = []
    for part in parts:
        if part["path"] != path or random.random() >= float(part.get("rate", 1.0)):
            continue
        selected.append(part)
        if part["type"] == "error":
            break
    return selected


def active_parts(path):
    global _observation, _watched_run
    worker = None
    with _lock, open(LOG, "a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        s = load_state()
        if not s:
            _observation = None
            return []
        identity = s.get("run_id") or (s["start"], s["end"], s.get("sha256"))
        size = os.fstat(log.fileno()).st_size
        previous = cached_event(log, s, identity, size)
        now = time.time()
        in_window = s["start"] <= now < s["end"] and previous not in {"off", "stopped", "replaced"}
        # Select and journal against the same reservation. Apply delays after releasing the lock.
        selected = select_parts(s["parts"], path) if in_window else []
        event = None
        if selected and previous is None:
            event = {"event": "on", "late_by_s": round(now - s["start"], 1), "activated_at": now,
                     "path": path, "types": [part["type"] for part in selected]}
        elif now >= s["end"] and previous == "on":
            event = {"event": "off"}
        if event is not None:
            event["ts"] = round(now, 3)
            if "run_id" in s:
                event["run_id"] = s["run_id"]
            log.write(json.dumps(event) + "\n")
            log.flush()
            previous = event["event"]
            size = os.fstat(log.fileno()).st_size
        _observation = (identity, size, previous)
        if in_window and previous == "on" and s.get("run_id") and _watched_run != s["run_id"]:
            _watched_run = s["run_id"]
            worker = record_rule_snapshot if event else resume_rule_watch
    if worker is not None:
        try:
            Thread(target=worker, args=(s["run_id"], now), daemon=True).start()
        except RuntimeError as error:
            with _lock:
                if _watched_run == s["run_id"]:
                    _watched_run = None
            app.logger.warning("알람 룰 기록을 시작하지 못함: %s", error)
    return selected


def injected_error(path):
    for p in active_parts(path):
        if p["type"] == "latency":
            time.sleep(p["ms"] / 1000)
        elif p["type"] == "error":
            return True
    return False


@app.get("/stock")
def stock():
    time.sleep(random.uniform(0.01, 0.04))
    if injected_error(request.path):
        return jsonify(error="internal error"), 500
    return jsonify(stock=42)


@app.post("/pay")
def pay():
    time.sleep(random.uniform(0.05, 0.12))
    if injected_error(request.path):
        return jsonify(error="internal error"), 500
    return jsonify(paid=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=9000, threaded=True)
