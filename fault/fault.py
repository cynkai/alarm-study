import base64
import hashlib
import json
import os
import shlex
import sys
import time
import uuid
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None

STATE = "/state/active.json"
LOG = "/state/fault.log"
KST = timezone(timedelta(hours=9))
TYPES = {"error", "latency"}


def kst(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%Y-%m-%d %H:%M:%S KST")


def fail(msg):
    print(f"오류: {msg}", file=sys.stderr)
    sys.exit(1)


@contextmanager
def lifecycle_update():
    """Serialize state changes with payments observations and result snapshots."""
    if fcntl is None:
        fail("start/stop은 Docker Compose에서 실행하세요.")
    with open(LOG, "ab", buffering=0) as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        checkpoint = log.seek(0, os.SEEK_END)
        try:
            yield log
        except OSError:
            # A failed state publish or unlink must not close the previous run.
            log.truncate(checkpoint)
            raise


def log_event(log, event, **fields):
    rec = {"ts": round(time.time(), 3), "event": event, **fields}
    line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    if log.write(line) != len(line):
        raise OSError("장애 기록을 모두 쓰지 못함")


def validate(s):
    parts = s.get("parts")
    if not isinstance(parts, list) or not parts:
        fail("parts가 비어 있음")
    for p in parts:
        if p.get("type") not in TYPES:
            fail(f"알 수 없는 type: {p.get('type')}")
        if not str(p.get("path", "")).startswith("/"):
            fail("path는 /로 시작해야 함")
        if not 0 < float(p.get("rate", 1.0)) <= 1:
            fail("rate는 0보다 크고 1 이하")
        if p["type"] == "latency" and not p.get("ms"):
            fail("latency에는 ms가 필요")
    if int(s.get("duration_s", 0)) <= 0:
        fail("duration_s가 필요")


def schedule(s):
    at = s.get("at", "now")
    if at == "now":
        return time.time()
    dt = datetime.fromisoformat(at)
    if dt.tzinfo is None:
        fail("at에는 +09:00 같은 시간대가 필요")
    return dt.timestamp()


def encode():
    s = json.load(sys.stdin)
    validate(s)
    at = s.get("at", "now")
    if isinstance(at, str) and at.startswith("+"):
        target = time.time() + int(at[1:])
        s["at"] = datetime.fromtimestamp(target, KST).replace(microsecond=0).isoformat()
    raw = json.dumps(s, separators=(",", ":")).encode()
    code = base64.urlsafe_b64encode(raw).decode()
    digest = hashlib.sha256(code.encode()).hexdigest()
    if s.get("at", "now") != "now":
        print(f"예약 시각: {kst(schedule(s))}")
    print(f"봉인(sha256): {digest}")
    print()
    print("아래 한 줄을 그대로 복사해서 실행:")
    command = ["docker", "compose"]
    project = os.environ.get("COMPOSE_PROJECT_NAME")
    if project:
        command.extend(["-p", project])
    print(shlex.join([*command, "run", "--rm", "fault", "start", code]))


def start(code):
    try:
        s = json.loads(base64.urlsafe_b64decode(code.encode()))
    except Exception:
        fail("시나리오 코드를 읽을 수 없음")
    validate(s)
    with lifecycle_update() as log:
        sched = schedule(s)
        end = sched + int(s["duration_s"])
        now = time.time()
        if end <= now:
            fail("이미 끝난 시나리오")
        late = max(0.0, now - sched)
        digest = hashlib.sha256(code.encode()).hexdigest()
        run_id = uuid.uuid4().hex
        state = {"parts": s["parts"], "start": sched, "end": end,
                 "sha256": digest, "run_id": run_id}
        try:
            with open(STATE) as f:
                previous = json.load(f)
        except FileNotFoundError:
            previous = None
        tmp = STATE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f)
            if previous and previous["end"] > now:
                fields = {"run_id": previous["run_id"]} if "run_id" in previous else {}
                log_event(log, "replaced", ts=round(now, 3), **fields)
            log_event(log, "armed", ts=round(now, 3), start=sched, end=end, late_by_s=round(late, 1),
                      sha256=digest[:12], run_id=run_id)
            os.replace(tmp, STATE)
        except OSError:
            with suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
    print(f"장애 예약: {kst(sched)} ~ {kst(end)}")
    print(f"실행 ID: {run_id}")
    if late > 1:
        print(f"예약 시각보다 {late:.0f}초 늦게 실행됨 (기록됨)")


def stop():
    with lifecycle_update() as log:
        try:
            with open(STATE) as f:
                state = json.load(f)
        except FileNotFoundError:
            print("켜진 장애 없음")
            return
        fields = {"run_id": state["run_id"]} if "run_id" in state else {}
        log_event(log, "stopped", **fields)
        os.remove(STATE)
    print("장애 해제")


def status():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except FileNotFoundError:
        print("켜진 장애 없음")
        return
    now = time.time()
    if now < s["start"]:
        state = "예약 대기 중"
    elif now < s["end"]:
        state = "예약 구간 진행 중"
    else:
        state = "예약 구간 종료"
    print(f"{state}: {kst(s['start'])} ~ {kst(s['end'])}")
    if "run_id" in s:
        print(f"실행 ID: {s['run_id']}")


def show_log():
    try:
        log = open(LOG)
    except FileNotFoundError:
        print("기록 없음")
        return
    with log:
        if fcntl is not None:
            fcntl.flock(log, fcntl.LOCK_SH)
        records = [json.loads(line) for line in log]
    for rec in records:
        extra = {k: v for k, v in rec.items() if k not in ("ts", "event")}
        print(kst(rec["ts"]), rec["event"], json.dumps(extra, ensure_ascii=False))


def main():
    if len(sys.argv) < 2:
        fail("사용법: fault encode | start <코드> | stop | status | log")
    cmd = sys.argv[1]
    if cmd == "encode":
        encode()
    elif cmd == "start" and len(sys.argv) == 3:
        start(sys.argv[2])
    elif cmd == "stop":
        stop()
    elif cmd == "status":
        status()
    elif cmd == "log":
        show_log()
    else:
        fail("사용법: fault encode | start <코드> | stop | status | log")


if __name__ == "__main__":
    main()
