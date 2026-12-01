import fcntl
import json
import logging
import random
import threading
import time

from flask import Flask, jsonify, request

STATE = "/state/active.json"
LOG = "/state/fault.log"

app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)

_lock = threading.Lock()
_active = None


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def active_parts():
    global _active
    with _lock, open(LOG, "a") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        s = load_state()
        now = time.time()
        identity = None
        if s:
            identity = s.get("run_id") or (s["start"], s["end"], s.get("sha256"))
        on = bool(s) and s["start"] <= now < s["end"]
        event = None
        if on and identity != _active:
            event = {"event": "on", "late_by_s": round(now - s["start"], 1)}
        elif not on and _active is not None and identity == _active:
            # stop and replacement already record their own terminal event.
            event = {"event": "off"}
        if event is not None:
            event["ts"] = round(now, 3)
            if "run_id" in s:
                event["run_id"] = s["run_id"]
            log.write(json.dumps(event) + "\n")
            log.flush()
        _active = identity if on else None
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
