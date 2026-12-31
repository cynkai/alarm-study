# 이 알람, 장애를 잡을 수 있을까? — 관측 설계 실습 랩

내가 설계한 지표·대시보드·알람이 **실제 장애를 잡는지** 직접 확인해 보는 실습 환경입니다.
`docker compose up` 한 번이면 연습용 앱과 관측 도구가 내 노트북에 뜨고,
원하는 시각에 장애를 걸어서 알람이 몇 분 만에 울렸는지 자동으로 잴 수 있습니다.

> 원래 클라우드클럽 10기 스터디용으로 만들었고, 지금은 혼자 실험할 수 있는 랩으로 공개해 둡니다.

## 처음 띄우기

Docker Desktop(맥은 Apple Silicon·Intel 모두, 윈도우는 WSL2 기반)과 Git이 필요합니다. 맥(Apple Silicon)과 윈도우에서 확인했습니다.

```bash
git clone https://github.com/cynkai/alarm-study.git
cd alarm-study
docker compose up -d --build
docker compose ps
```

서비스 6개가 모두 `Up`이면 성공입니다. 처음엔 이미지를 받느라 몇 분 걸려요.

| 주소 | 무엇 | 확인할 것 |
| --- | --- | --- |
| http://localhost:3000 | Grafana | Dashboards → 조립 키트 → 조립 키트 대시보드 |
| http://localhost:9090 | Prometheus | Status → Target health 에서 `app`, `prometheus`가 UP |
| http://localhost:9093 | Alertmanager | 화면이 뜨면 됨 |

모든 포트는 내 노트북(127.0.0.1)에서만 열립니다. 같은 와이파이의 다른 사람은 접속할 수 없어요.

## 알람 하나 실험해 보기

예시 알람과 대시보드가 하나씩 들어 있어서 바로 해 볼 수 있습니다. 내 알람은 `prometheus/rules/`에 `.yml` 파일로 넣으세요.

**1. 룰 점검.** 문법과 지표 이름을 확인하고, Prometheus가 룰을 제대로 평가하는지 봅니다.

```bash
docker compose run --rm check
```

**2. 장애 걸기.** 띄운 지 10분이 지난 뒤 시작하세요. 이 예시는 60초 뒤부터 10분 동안 결제 요청의 절반을 실패시킵니다. 출력 마지막에 나오는 `fault start` 명령을 실행하면 예약됩니다.

```bash
echo '{"at":"+60","duration_s":600,"parts":[{"type":"error","path":"/pay","rate":0.5}]}' \
  | docker compose run --rm -T fault encode
```

**3. 결과 보기.** 장애가 끝난 뒤, 새로 울린 횟수와 첫 알람까지 걸린 시간을 봅니다.

```bash
docker compose run --rm check result
```

수집이 끊기거나 룰이 도중에 바뀌어서 믿을 수 없는 결과는 숫자 대신 보류한 이유를 보여 줍니다.

## 해볼 만한 실험

키트 알람 `AppErrorRateHigh`(앱 전체 에러율 > 5%, `for: 5m`)에
전체 에러율 약 7.5%짜리 장애를 20분 동안 걸면, 알람은 **5분 50초에 울리지만 20분 중 7분 정도만 울려 있습니다.**
장애는 계속되는데 알람은 왜 꺼졌다 켜졌다 할까요? 어떻게 고치면 계속 울릴까요?

## 구성

| 서비스 | 하는 일 |
| --- | --- |
| `app` | 연습용 앱. 엔드포인트 `/`, `/products`, `/checkout` |
| `payments` | 앱이 부르는 외부 결제·재고 서비스 (남의 서비스라 내부 지표는 없음) |
| `loadgen` | 가짜 사용자. 초당 약 5건 |
| `prometheus` | 지표 수집과 알람 룰 평가 |
| `alertmanager` | 울린 알람을 받음 |
| `grafana` | 대시보드 |
| `fault` | 장애를 거는 도구 |
| `check` | 내 설계 점검과 결과 계산 도구 |

## 정리하기

```bash
docker compose down        # 멈춤. 지표 기록은 남음
docker compose down -v     # 멈추고 기록까지 삭제
```

## 문서

- [실험하기](docs/experiments.md): 룰과 대시보드 넣기, 지연 장애, 예약과 해제, 자주 막히는 곳
- [결과 읽기](docs/results.md): Pending과 울림을 세는 방법, 판정을 보류하는 경우, JSON 출력, 테스트 실행

---

Grafana, Prometheus, Alertmanager, Docker, GitHub는 각 소유자의 상표이며, 이 프로젝트는 이들과 제휴 관계가 아닙니다.
