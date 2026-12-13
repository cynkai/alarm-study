import base64
import hashlib
import json
import os
import shlex
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta, timezone

try:
    import fcntl
except ModuleNotFoundError:
    fcntl = None

STATE = "/state/active.json"
LOG = "/state/fault.log"
KST = timezone(timedelta(hours=9))
TYPES = ("error", "latency")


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
    if not isinstance(s, dict):
        fail("시나리오는 JSON 객체여야 함")
    parts = s.get("parts")
    if not isinstance(parts, list) or not parts:
        fail("parts에는 장애를 하나 이상 지정해야 함")
    for p in parts:
        if not isinstance(p, dict):
            fail("parts 항목은 JSON 객체여야 함")
        if p.get("type") not in TYPES:
            fail(f"알 수 없는 type: {p.get('type')}")
        if not isinstance(p.get("path"), str) or not p["path"].startswith("/"):
            fail("path는 /로 시작해야 함")
        rate = p.get("rate", 1.0)
        try:
            valid_rate = not isinstance(rate, bool) and 0 < float(rate) <= 1
        except (TypeError, ValueError, OverflowError):
            valid_rate = False
        if not valid_rate:
            fail("rate는 0보다 크고 1 이하인 숫자여야 함")
        if p["type"] == "latency":
            ms = p.get("ms")
            # Python's time.sleep converts the delay to signed 64-bit nanoseconds.
            if type(ms) not in (int, float) or not (ms > 0 and ms * 1_000_000 < 2**63):
                fail("ms는 지연 시간으로 표현할 수 있는 양수여야 함")
    raw_duration = s.get("duration_s")
    try:
        duration = int(raw_duration)
    except (TypeError, ValueError, OverflowError):
        fail("duration_s는 양의 정수여야 함")
    if isinstance(raw_duration, bool) or duration <= 0 or (isinstance(raw_duration, float) and raw_duration != duration):
        fail("duration_s는 양의 정수여야 함")
    return duration


def schedule_window(s, duration):
    at = s.get("at", "now")
    try:
        if at == "now":
            start = time.time()
        else:
            dt = datetime.fromisoformat(at)
            if dt.tzinfo is None:
                fail("at에는 +09:00 같은 시간대가 필요함")
            start = dt.timestamp()
        kst(start)
    except (TypeError, ValueError, OverflowError, OSError):
        fail("at를 KST 시각으로 표현할 수 없음")
    try:
        end = start + duration
        kst(end)
    except (ValueError, OverflowError, OSError):
        fail("duration_s에 따른 종료 시각을 KST로 표현할 수 없음")
    return start, end


def encode():
    try:
        s = json.load(sys.stdin)
    except ValueError:
        fail("시나리오 JSON을 읽을 수 없음")
    duration = validate(s)
    at = s.get("at", "now")
    if isinstance(at, str) and at.startswith("+"):
        if not at[1:].isdecimal():
            fail("상대 시각은 +초 형식이어야 함")
        try:
            target = time.time() + int(at[1:])
            s["at"] = datetime.fromtimestamp(target, KST).replace(microsecond=0).isoformat()
        except (ValueError, OverflowError, OSError):
            fail("at를 KST 시각으로 표현할 수 없음")
    sched, _ = schedule_window(s, duration)
    raw = json.dumps(s, separators=(",", ":")).encode()
    code = base64.urlsafe_b64encode(raw).decode()
    digest = hashlib.sha256(code.encode()).hexdigest()
    if s.get("at", "now") != "now":
        print(f"예약 시각: {kst(sched)}")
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
    duration = validate(s)
    with lifecycle_update() as log:
        sched, end = schedule_window(s, duration)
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


def activation_status(log, run_id, expired):
    armed = False
    for line in log:
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("run_id") != run_id:
            continue
        if record["event"] == "armed":
            armed = True
        elif armed and record["event"] == "on":
            return f"최초 활성화: {kst(record.get('activated_at', record['ts']))}"
    if not armed:
        return "활성화 여부를 확인할 수 없음"
    return "활성화 기록 없이 종료" if expired else "첫 장애 적용 대기 중"


def status():
    with ExitStack() as stack:
        try:
            log = stack.enter_context(open(LOG))
            if fcntl is not None:
                fcntl.flock(log, fcntl.LOCK_SH)
        except FileNotFoundError:
            log = ()
        try:
            with open(STATE) as f:
                s = json.load(f)
        except FileNotFoundError:
            print("켜진 장애 없음")
            return
        now = time.time()
        activation = None
        if s.get("run_id") and now >= s["start"]:
            activation = activation_status(log, s["run_id"], now >= s["end"])
    if now < s["start"]:
        state = "예약 대기 중"
    elif now < s["end"]:
        state = "예약 구간 진행 중"
    else:
        state = "예약 구간 종료"
    print(f"{state}: {kst(s['start'])} ~ {kst(s['end'])}")
    if "run_id" in s:
        print(f"실행 ID: {s['run_id']}")
    if activation:
        print(activation)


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
