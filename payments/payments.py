import fcntl
import json
import logging
import math
import os
import random
import re
import time
import urllib.parse
import urllib.request
from functools import cache
from http.client import HTTPException
from threading import Lock, Thread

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


def add_evaluation_groups(alerts, producers):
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
                for matchers in query_selectors(parsed["data"]):
                    for metric in ("ALERTS", "ALERTS_FOR_STATE"):
                        if all(could_match(m, {"__name__": metric}) for m in matchers):
                            return None
                    for labels, group_key, upstream in producers:
                        if all(could_match(m, labels) for m in matchers):
                            matched.add((group_key, labels["__name__"], upstream))
                return matched
        except (OSError, HTTPException, KeyError, TypeError, ValueError, RecursionError):
            pass
        return None

    for alert, own_group, expression in alerts:
        # A template query can change an alert instance's labels independently of the main expression.
        if any("{{" in value and "query" in value for value in alert["labels"].values()):
            continue
        rules_by_group = {own_group: {alert["name"]}}
        queries = [expression]
        visited = set()
        while queries:
            query = queries.pop()
            if query in visited:
                continue
            visited.add(query)
            matched = inputs(query)
            if matched is None:
                break  # Preserve the alert settings, but do not claim proven independence.
            for group_key, name, upstream in matched:
                rules_by_group.setdefault(group_key, set()).add(name)
                queries.append(upstream)
        else:
            alert["evaluation_groups"] = sorted(rules_by_group)
            alert["evaluation_rules"] = {group: sorted(rules_by_group[group]) for group in alert["evaluation_groups"]}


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
            for rule in group["rules"]:
                name = rule["name"]
                if not isinstance(name, str) or not name:
                    raise ValueError("invalid rule name")
                query = rule.get("query")
                if not isinstance(query, str):
                    query = None
                labels = rule.get("labels", {})
                if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
                    raise ValueError("invalid rule labels")
                if rule["type"] == "recording":
                    # The rules API returns effective labels after group/rule overrides.
                    producers.append(({**labels, "__name__": name}, group_key, query))
                    continue
                duration = rule["duration"]
                if rule["type"] != "alerting":
                    raise ValueError("invalid alerting rule")
                if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
                    raise ValueError("invalid rule duration")
                alert = {"file": file, "group": group_name, "name": name, "labels": labels, "duration": duration}
                alerts.append((alert, group_key, query))
        add_evaluation_groups(alerts, producers)
        # A delayed worker may already be seeing the next rule configuration.
        reload_ts = last_successful_reload()
        if reload_ts > cutoff:
            raise ValueError("configuration changed during snapshot")
        return reload_ts, [alert for alert, _, _ in alerts]
    except (OSError, HTTPException, KeyError, TypeError, ValueError, OverflowError) as error:
        app.logger.warning("알람 룰 설정을 확인하지 못함: %s", error)
        return None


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
            if details["event"] == "rule_dependencies":
                last = latest_rule_snapshot(log, run_id)
                if last is None:
                    return False
                if last["reload_ts"] >= details["reload_ts"]:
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
    try:
        Thread(target=watch_rule_failures, args=(run_id, activated_at), daemon=True).start()
    except RuntimeError as error:
        app.logger.warning("룰별 실패 기록을 시작하지 못함: %s", error)
    while True:
        time.sleep(RELOAD_POLL_SECONDS)
        state = load_state()
        if not state or state.get("run_id") != run_id or time.time() >= state["end"]:
            return
        try:
            current = last_successful_reload()
        except (OSError, HTTPException, ValueError):
            continue
        if current == previous_reload:
            continue
        snapshot = rule_snapshot(current)
        if snapshot is None or snapshot[0] != current:
            continue  # Retry the current epoch; never associate rules from a racing reload.
        if not save_rule_snapshot(run_id, activated_at, "rule_dependencies", snapshot):
            return
        previous_reload = current


def watch_rule_failures(run_id: str, activated_at: float) -> None:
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
            for details in events:
                if not save_rule_event(run_id, activated_at, details):
                    return
        time.sleep(0.6)


def record_rule_snapshot(run_id: str, activated_at: float) -> None:
    snapshot = rule_snapshot(activated_at)
    if snapshot is not None and save_rule_snapshot(run_id, activated_at, "rule_snapshot", snapshot):
        watch_rule_dependencies(run_id, activated_at, snapshot[0])


def latest_rule_snapshot(log, run_id):
    log.seek(0)
    latest = None
    for line in log:
        if line.strip():
            record = json.loads(line)
            if (record.get("run_id") == run_id and record["event"] in {"rule_snapshot", "rule_dependencies"}
                    and record.get("reload_ts") is not None):
                latest = record
    return latest


def resume_rule_watch(run_id: str, now: float) -> None:
    with open(LOG, "rb") as log:
        fcntl.flock(log, fcntl.LOCK_SH)
        last = latest_rule_snapshot(log, run_id)
    if last is not None:
        watch_rule_dependencies(run_id, now, last["reload_ts"])


def cached_event(log, state, identity, size):
    if _observation is not None and _observation[:2] == (identity, size):
        return _observation[2]
    return observed_event(log, state)


def active_parts():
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
        on = s["start"] <= now < s["end"] and previous not in {"off", "stopped", "replaced"}
        event = None
        if on and previous is None:
            event = {"event": "on", "late_by_s": round(now - s["start"], 1)}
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
        if on and s.get("run_id") and _watched_run != s["run_id"]:
            _watched_run = s["run_id"]
            worker = record_rule_snapshot if event else resume_rule_watch
    if worker is not None:
        try:
            Thread(target=worker, args=(s["run_id"], now), daemon=True).start()
        except RuntimeError as error:
            app.logger.warning("알람 룰 기록을 시작하지 못함: %s", error)
    return s["parts"] if on else []


def injected_error(path):
    for p in active_parts():
        if p["path"] != path or random.random() >= float(p.get("rate", 1.0)):
            continue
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
