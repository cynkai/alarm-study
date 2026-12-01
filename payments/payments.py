import fcntl
import json
import logging
import os
import random
import threading
import time

from flask import Flask, jsonify, request

STATE = "/state/active.json"
LOG = "/state/fault.log"

app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

_lock = threading.Lock()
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
