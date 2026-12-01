import fcntl
import json
import logging
import math
import os
import random
import time
import urllib.request
from http.client import HTTPException
from threading import Lock, Thread

from flask import Flask, jsonify, request

STATE = "/state/active.json"
LOG = "/state/fault.log"
PROM = os.environ.get("PROM_URL", "http://prometheus:9090")

app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

_lock = Lock()
_observation = None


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


def rule_snapshot(activated_at: float) -> list[dict] | None:
    """Read the loaded definitions once, when the first request activates a run."""
    try:
        with urllib.request.urlopen(PROM + "/api/v1/rules?type=alert&exclude_alerts=true", timeout=1) as response:
            answer = json.load(response)
        groups = answer["data"]["groups"]
        if answer["status"] != "success" or not isinstance(groups, list) or answer["data"].get("groupNextToken"):
            raise ValueError("incomplete rule inventory")
        snapshot = []
        for group in groups:
            file = os.path.basename(group["file"])
            group_name = group["name"]
            if not file or not isinstance(group_name, str) or not group_name or not isinstance(group["rules"], list):
                raise ValueError("invalid rule group")
            for rule in group["rules"]:
                name, duration = rule["name"], rule["duration"]
                labels = rule.get("labels", {})
                if rule["type"] != "alerting" or not isinstance(name, str) or not name:
                    raise ValueError("invalid alerting rule")
                if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
                    raise ValueError("invalid rule duration")
                if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
                    raise ValueError("invalid rule labels")
                snapshot.append({"file": file, "group": group_name, "name": name, "labels": labels, "duration": duration})
        # A delayed worker may already be seeing the next rule configuration.
        if last_successful_reload() > activated_at:
            raise ValueError("configuration reloaded after activation")
        return snapshot
    except (OSError, HTTPException, KeyError, TypeError, ValueError, OverflowError) as error:
        app.logger.warning("장애 활성화 시점의 알람 룰을 기록하지 못함: %s", error)
        return None


def record_rule_snapshot(run_id: str, activated_at: float) -> None:
    rules = rule_snapshot(activated_at)
    if rules is None:
        return
    captured_at = time.time()
    try:
        with open(LOG, "a+b", buffering=0) as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            state = load_state()
            if not state or state.get("run_id") != run_id:
                return
            if not activated_at <= captured_at <= time.time() < state["end"] or observed_event(log, state) != "on":
                return
            record = {"event": "rule_snapshot", "run_id": run_id, "ts": captured_at, "rules": rules}
            line = (json.dumps(record) + "\n").encode()
            checkpoint = log.seek(0, os.SEEK_END)
            try:
                if log.write(line) != len(line):
                    raise OSError("incomplete rule snapshot write")
            except OSError:
                log.truncate(checkpoint)
                raise
    except OSError as error:
        app.logger.warning("알람 룰 기록을 저장하지 못함: %s", error)


def active_parts():
    global _observation
    with _lock, open(LOG, "a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        s = load_state()
        if not s:
            _observation = None
            return []
        identity = s.get("run_id") or (s["start"], s["end"], s.get("sha256"))
        size = os.fstat(log.fileno()).st_size
        if _observation is None or _observation[:2] != (identity, size):
            previous = observed_event(log, s)
        else:
            previous = _observation[2]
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
    if event is not None and event["event"] == "on" and s.get("run_id"):
        try:
            Thread(target=record_rule_snapshot, args=(s["run_id"], now), daemon=True).start()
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
