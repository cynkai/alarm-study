# 이 알람, 장애를 잡을 수 있을까? — 관측 설계 실습 랩

내가 설계한 지표·대시보드·알람이 **실제 장애를 잡는지** 직접 확인해 보는 실습 환경입니다.
`docker compose up` 한 번이면 연습용 앱과 관측 도구가 내 노트북에 뜨고,
원하는 시각에 장애를 걸어서 알람이 몇 분 만에 울렸는지 자동으로 잴 수 있습니다.

> 원래 클라우드클럽 10기 스터디용으로 만들었고, 지금은 혼자 실험할 수 있는 랩으로 공개해 둡니다.

## 준비물

- Docker Desktop (맥은 Apple Silicon·Intel 모두, 윈도우는 WSL2 기반)
- Git
- 브라우저

맥(Apple Silicon)과 윈도우(Docker Desktop)에서 확인했습니다.

## 처음 띄우기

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

## 내 설계를 넣는 곳

- **알람 룰**: `prometheus/rules/` 안에 `.yml` 또는 `.yaml` 파일로. 예시는 `kit.yml`
- **대시보드**: Grafana 화면에서 만들고, 대시보드 → Export → JSON 으로 저장

조립 키트(예시 알람 1개 + 예시 대시보드 1개)는 **출발점**입니다. 빈칸만 바꿔도 내 설계가 되고, 잘 아는 분은 무시해도 됩니다.

## 실험 순서

**1. 내 설계 점검**

```bash
docker compose run --rm check
```

룰 파일의 문법을 검사하고, 파일에 선언한 `alert`와 `record` 룰이 Prometheus에 로드되어 정상적으로 평가됐는지 확인합니다. `record`는 식의 결과를 새 지표로 저장하는 룰입니다. 예전에 만든 지표가 남아 있어도 지금 그 룰의 평가가 실패하면 점검은 종료 코드 1을 반환하고 Prometheus의 오류 메시지를 표시합니다.

같은 그룹에 이름이 같은 룰이 여러 개 있으면 종류별 개수와 각 룰의 평가 상태를 확인합니다. 실패한 룰은 출력의 이름과 라벨로 구분할 수 있습니다. 두 종류의 룰 모두 식에 고정 이름으로 지정한 입력 지표가 Prometheus에 있는지 점검합니다. 정규식으로 지정한 지표 이름은 이 검사에서 제외합니다. 실험에는 `alert` 룰이 하나 이상 필요합니다.

**2. 장애 걸기**

Prometheus의 `prometheus`와 `app` 타깃이 모두 `UP`이고 앱 요청이 계속 들어오는 상태에서 10분 이상 지난 뒤 첫 실험을 시작하세요. 이 기준 구간으로 장애 전부터 울리던 알람을 구분합니다.

장애 내용을 JSON 한 줄로 쓰고 `encode`에 넘기면, 실행할 명령이 나옵니다.

```bash
echo '{"at":"+60","duration_s":600,"parts":[{"type":"error","path":"/pay","rate":0.5}]}' \
  | docker compose run --rm -T fault encode
```

- `at`: 언제 시작할지. `+60`은 60초 뒤
- `duration_s`: 몇 초 동안 이어질지. 1 이상의 정수 초
- `parts`: 어떤 장애인지. 위 예시는 결제 서비스(`/pay`) 요청의 50%를 실패시킴

지연을 실험하려면 `parts`에 `{"type":"latency","path":"/stock","ms":350}`처럼 밀리초를 양수 숫자로 지정하세요. 기본 결제 서비스의 대상 경로는 `/pay`와 `/stock`입니다. `rate`를 생략하면 해당 경로의 모든 요청에 적용됩니다.

`fault encode`와 `fault start`는 장애 설정과 예약 구간을 각각 검증합니다. 지연 값이 잘못됐거나 종료 시각을 표현할 수 없으면 명령이 실패하고, 기존 실행 ID와 장애 기록이 유지됩니다.

출력 마지막의 `fault start` 명령에는 현재 Compose 프로젝트 이름이 들어갑니다. 실험을 띄운 디렉터리에서 실행하세요. 별도 Compose 파일로 실험 중이라면 같은 `-f` 옵션도 붙이세요.

상태와 결과도 같은 프로젝트에서 확인하세요. 예를 들어 `docker compose -p my-lab up`으로 띄웠다면 아래 명령에도 `-p my-lab`을 넣습니다.

```bash
docker compose run --rm fault status
```

`fault status`는 예약 시각을 기준으로 대기·진행·종료를 표시합니다. 실제 활성화 시각은 `payments`가 예약 구간에 첫 요청을 받을 때 기록합니다. 장애 도중 `payments`가 재시작돼도 같은 실행 ID의 첫 활성화 시각을 유지합니다.

`fault start`는 같은 시나리오 코드를 다시 실행해도 매번 새 **실행 ID**를 출력합니다. 진행 중에 다른 예약을 걸면 기존 실험은 교체 시각에 끝납니다. 새 예약이 미래 시각이라면 그때까지 장애는 꺼져 있습니다. 중간에 해제하려면 `docker compose run --rm fault stop`을 실행하세요. 이후 바로 재예약할 수 있으며, 실행 ID와 전환 시각은 `docker compose run --rm fault log`에서 확인할 수 있습니다.

**3. 결과 보기** (장애가 끝난 뒤)

```bash
docker compose run --rm check result
```

활성화 기록이 없으면 예약 시작 전인지, 요청을 기다리는 중인지, 예약이 취소됐거나 끝났는지 알려 줍니다. 활성화 기록 없이 끝난 실험은 알람 결과를 집계할 수 없습니다. 이때는 `loadgen`과 `payments`의 실행 상태를 확인하세요.

장애 시작 뒤 새로 울린 횟수와 첫 알람까지 걸린 시간을 보여 줍니다. 장애 전부터 이어진 울림도 구분해서 표시하고, 장애 중 울린 시간에는 그 겹치는 구간을 포함합니다. 장애 전 10분 동안의 Pending은 따로 표시합니다.

중간 결과는 명령을 실행한 시각까지, 조기 해제한 실험은 해제 시각까지 계산합니다. 장애 전 10분부터 집계 종료 직전까지 Prometheus 자체 수집과 `app` 수집을 확인합니다. 수집 실패, 30초를 초과한 수집 공백, 프로세스 재시작을 발견하면 알람 판정을 보류합니다. 재시작이 두 수집 사이에 끝나 `up`이 계속 1이어도 프로세스 시작 시각을 대조합니다. 새 프로세스의 시작 시각이 이전 프로세스의 마지막 수집보다 이르게 기록되면, 그 마지막 수집과 새 프로세스의 첫 수집 사이를 재시작 구간으로 봅니다.

앱이 정상이어도 `http_requests_total`이 모든 경로에서 15초 이상 증가하지 않은 구간을 수집 기록으로 확인하면 판정을 보류합니다. `/metrics` 조회는 이 카운터에 포함되지 않습니다. 요청 지표가 누락되거나 초기화된 경우에는 별도 사유를 표시합니다. 수집 사이에 부하가 잠시 끊겼다가 재개되어 카운터가 계속 증가해 보이면 그 중단은 식별할 수 없습니다.

기록 룰(`record`)이 실패하면 이를 참조하는 알람 룰(`alert`)은 평가 상태가 정상이어도 새 입력을 받지 못할 수 있습니다. `check result`는 장애 전 10분부터 집계 종료까지 Prometheus가 자체 수집한 그룹별 평가 실패 카운터를 비교합니다. 두 수집 사이에 카운터가 증가하고 그 간격이 집계 구간과 겹치면, 그룹과 두 수집 시각을 표시하고 전체 결과를 보류합니다. 룰을 복구한 뒤 같은 실행 ID를 조회해도 같은 기준을 적용합니다. 이미 누적된 실패 횟수가 집계 구간 내내 그대로면 결과를 계산합니다.

이 카운터는 그룹 단위이므로 개별 룰이나 정확한 실패 시각을 특정할 수 없습니다. 그룹이 사라지거나 카운터가 누락·초기화되어 비교할 수 없는 경우에도 판정을 보류합니다. 방금 끝난 구간은 다음 앱 수집과 Prometheus 자체 수집을 기다려 종료 경계를 확인합니다. 결과의 종료 시각은 고정되며, 그 뒤 30초 안에 확인할 수 없으면 판정을 보류합니다.

실험 결과를 보관하거나 스크립트로 비교하려면 같은 집계를 JSON으로 저장할 수 있습니다.

```bash
docker compose run --rm -T check result --json > result.json
```

`check result`는 가장 최근 예약을 선택합니다. 이전 실험을 다시 조회하려면 `RUN_ID`를 해당 예약의 실행 ID로 바꿔 실행하세요. ID를 기록한 실험은 결과 JSON에도 `run_id`가 들어갑니다.

```bash
docker compose run --rm -T check result --run RUN_ID --json
```

JSON의 `schema_version`은 1입니다. `status`는 `in_progress` 또는 `complete`이며, `observed_seconds`는 실제 집계 구간입니다. `alerts`에는 룰별 새 울림 횟수와 울린 시간, Pending 횟수와 최장 시간이 들어갑니다. 한 룰이 여러 인스턴스에서 동시에 울리면 겹친 시간은 한 번만 셉니다. `_ts`로 끝나는 필드는 Unix 타임스탬프(초)이고, 새 울림이 없으면 `first_new_firing_ts`는 `null`입니다.

같은 이름의 룰을 비교할 때는 각 룰에 `variant: fast`, `variant: slow`처럼 값이 다른 고정 라벨을 지정하세요. 텍스트와 JSON 모두 룰마다 한 행을 표시하며, JSON에서는 `labels`, `rule_file`, `rule_group`으로 구분합니다. 관측 라벨로 활성화 당시의 동명 룰 중 하나를 특정할 수 없으면 판정을 보류합니다. 판정을 보류한 JSON 조회는 표준 오류에 사유를 출력하고 종료 코드 1을 반환합니다.

`payments`는 장애가 처음 활성화될 때 Prometheus에 로드된 룰의 이름·파일·그룹·라벨·`for`를 실행 ID와 함께 기록합니다. JSON의 `rule_snapshot_status`가 `captured`이면 `configured_for_seconds`는 그때의 `for`입니다. 실험 종료 후 룰을 리로드하고 처음으로 `check result --run RUN_ID`를 실행해도 당시 설정으로 조회됩니다. 실험 중에 룰을 바꾸면 이미 기록된 설정은 활성화 시점 값을 유지합니다. Pending과 울림은 Prometheus가 해당 기간의 시계열을 보존하는 동안 다시 집계할 수 있습니다.

이전 버전의 실행이나 활성화 당시 설정을 확인할 수 없는 실행은 `rule_snapshot_status`가 `unavailable`입니다. 설정을 읽는 도중 리로드되거나 장애가 먼저 끝난 경우도 여기에 해당합니다. 이때는 관측된 라벨 조합별로 Pending과 울림을 표시하고 `configured_for_seconds`는 `null`로 둡니다. 당시 어떤 룰이 한 번도 Pending에 진입하지 않았는지는 확인할 수 없습니다.

결과 계산을 로컬에서 검증하려면 Python 3.12에서 `python3 -m unittest discover -s tests`를 실행하세요. 결제 서비스의 활성화·교체 테스트까지 모두 실행하려면 저장소 루트에서 다음 명령을 사용하세요.

```bash
docker compose run --rm --no-deps -v .:/src:ro -w /src --entrypoint python payments -m unittest discover -s tests
```

## 실험 팁

- **장애를 연달아 걸면** 앞 실험에서 울리던 알람이 다음 실험 시작 시점에도 이어질 수 있습니다. 이 경우 새 울림 횟수는 늘지 않고, 다음 실험과 겹친 시간만 울림 시간에 포함됩니다. 새 울림도 관측 시각으로 집계하므로, 원인을 비교할 때는 룰의 조회 구간과 `for` 시간에 남은 이전 장애의 영향을 고려하세요.
- **독립적인 기준선을 확보하려면** 이전 장애의 영향이 룰에서 사라지고 알람이 해소된 뒤 10분 이상 기다리세요.
- 앱 재시작이나 부하 중지를 실험했다면 `check result --run RUN_ID`로 해당 실행의 보류 사유를 확인하세요. 다음 실험은 앱 수집과 요청이 회복되고 기준 구간이 다시 쌓인 뒤 시작하세요.

## 해볼 만한 실험

키트 알람 `AppErrorRateHigh`(앱 전체 에러율 > 5%, `for: 5m`)에
전체 에러율 약 7.5%짜리 장애를 20분 동안 걸면, 알람은 **5분 50초에 울리지만 20분 중 7분 정도만 울려 있습니다.**
장애는 계속되는데 알람은 왜 꺼졌다 켜졌다 할까요? 어떻게 고치면 계속 울릴까요?

## 자주 막히는 곳

- **윈도우 PowerShell에서 `curl`**: 다른 명령으로 바뀝니다. `curl.exe`로 쓰세요
- **실행 후 `What's next: Debug this Compose error with Gordon`이 보여도** 고장이 아닙니다. 점검 실패 등으로 끝났을 때 Docker Desktop이 붙이는 안내 문구예요. 그 위의 출력을 보세요
- **그래프는 색이 아니라 범례 글자로 읽으세요.** 같은 Pending이라도 함께 보이는 선이 몇 개냐에 따라 색이 바뀝니다
- **Grafana에서 고친 대시보드는 Export로 꼭 저장하세요.** 컨테이너가 새로 만들어지면 화면에서 고친 내용은 사라질 수 있습니다
- **포트가 이미 쓰이고 있다**는 에러: 3000, 8000, 9090, 9093을 다른 프로그램이 쓰고 있는지 확인하세요

## 정리하기

```bash
docker compose down        # 멈춤. 지표 기록은 남음
docker compose down -v     # 멈추고 기록까지 삭제
```

---

Grafana, Prometheus, Alertmanager, Docker, GitHub는 각 소유자의 상표이며, 이 프로젝트는 이들과 제휴 관계가 아닙니다.
