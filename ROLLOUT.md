# 충전한눈 변경분 수집과 복구

## 기본 동작

기존 Actions가 전국 자료와 상태를 수집한다. 이 PR을 병합해도 Cron과 그룹 조회는 꺼져 있다. 전국 배포 때 16개 지역, 256개 등록부와 32개 그룹을 검증하고 해당 릴리스의 그룹 표를 7일간 Actions 아티팩트로 보존한다. 신규 시군구는 수동 배정한다. 미등록 충전기나 동일 변경 시각의 상태 충돌은 최신으로 발표하지 않는다.

`GET /api/status/batch?ids=ID1,ID2`는 1~96개 충전소, 최대 8개 그룹을 읽는다. 응답에는 generation, seq, statusCoverageAt, stations가 들어간다. 충전기별 observedAt은 변경분이 비었을 때 그대로 둔다. DB 캐시는 동일 Worker 인스턴스에서만 공유한다. 묶음 API 장애 시 기존 단건 조회와 공개 자료를 유지한다. 공개 화면은 최신 확인이 600초를 넘은 충전기를 추천하지 않는다.

변경분에서 동일한 원본 갱신 시각에 서로 다른 상태가 들어오면 원본 병합 결과는 비공개로 유지하고 해당 충전기만 상태 0(미확인)으로 표시한다. 빈 변경분, 동일 시각 재관측, 캐시 재게시로 해제하지 않는다. 같은 운영사의 더 늦은 유효 상태를 실제로 관측하면 해제한다. 등록부에서 삭제되거나 운영사가 교체된 경우에는 기존 충전기의 보류를 새 장비로 이관하지 않는다. 미해결 수는 매니페스트와 수집 기록의 `statusConflicts`에 남는다. 미해결 상태로 시작한 실측은 `baseConflicts`를 기록하고 끝까지 진행하되 승인할 수 없다.

## 검증과 최초 준비

```sh
npm ci --ignore-scripts --no-fund --no-audit
python -m unittest discover -s tests
node scripts/import-pages.mjs --current
node scripts/build-pages.mjs
npm run groups:build -- --from .pages/data
npm run groups:check -- --from .pages/data
npm run check
node scripts/prepare-base.mjs .pages/data
node scripts/replay-minute.mjs 1441
node_modules/.bin/wrangler deploy --dry-run -c wrangler.collector.toml --outdir dist/collector
node scripts/check-minute.mjs
node scripts/status-rollout.mjs dry
```

시간 압축 시험은 전국 기준본과 합성 변경분을 사용한다. 24시간 실측 비교를 대체할 수 없다. 검증 후 로컬에서 다시 빌드할 때는 같은 릴리스의 매핑 3개를 함께 사용한다. 일반 작업 디렉터리가 아닌 별도 체크아웃을 권장한다.

- Cloudflare에 전용 DB `evchargingstation-status-db`를 만들고 `migrations/0001_status.sql`을 적용한다. 토큰은 Actions Secret `CLOUDFLARE_API_TOKEN`, 공공데이터 키는 `DATA_GO_KR_SERVICE_KEY`에만 둔다. 여러 계정이면 `CLOUDFLARE_ACCOUNT_ID` 변수를 지정한다.
- `cloud-check.yml`은 읽기 전용이다. `initialize-base.yml`은 빈 DB에 최초 BASE만 넣고 모든 바이트를 재검증한다. 기존 행이나 수집 Worker가 있으면 중단한다. 이 단계는 API 공개, Cron 등록, 실시간 표시에 영향을 주지 않는다.
- D1에는 그룹별 BASE 32행, 변경분 DELTA 64행과 1,440분의 원장을 둔다. 원장은 KST 날짜 단위로 호출을 먼저 차감한다. 하루 4,320건의 결과 쓰기에 분당 선점 1회, 페이지당 호출 예약 1회 및 인덱스 갱신이 추가된다. 무료 한도 판단에는 실측값을 쓴다.

## 수동 전환

`status-rollout.yml`은 main에서만 실행한다. dry가 기본값이다. 운영자의 실측 자료는 Actions 변수에 반영하고 근거가 없으면 비워 둔다.

| 조건 | 확인 방법 |
| --- | --- |
| 이전 수집 진행 | 정기 수집 3회에서 호출 증가와 공개 파일 대조에 성공해야 한다. 병합과 수동 실행도 비교를 시작할 수 있지만 정기 수집 3건으로 집계하지 않는다. 단순 재게시는 비교에서 제외한다. |
| 공공데이터포털 | 현재 키의 상태·기본정보 일 승인량을 각각 EV_STATUS_APPROVED_DAILY, EV_INFO_APPROVED_DAILY에 입력한다. EV_STATUS_DAY_BUDGET에 Cron만의 몫, EV_DIRECT_RESERVE에 직접 조회 여유분을 설정한다. Actions 일 한도 MAX_API_CALLS_PER_DAY를 별도 확보한다. |
| 운영 비용 | EV_ACCOUNT_READS_DAILY, EV_ACCOUNT_WRITES_DAILY는 다른 서비스까지 포함한 계정 일일 합계다. EV_CLOUD_PEAK_CPU_MS는 실제 Worker의 대량 변경과 조회에서 측정한 최댓값이다. 각각 500만 미만, 10만 미만, 10ms 이하여야 한다. |
| 동일 입력 비교 | 병합·수동·정기 실행 중 실제 원본을 수집한 경우에만 기존 Python 수집기와 Worker에 동일한 응답 행을 넣어 충전기별 상태와 변경 시각을 대조한다. 비교 실패, 변경분 미수신이나 10분 초과 공백은 비교 시작 시각을 초기화한다. 원본 입력은 실행 중에만 쓰고 아티팩트에는 집계만 남긴다. 비교 기록이 실제 24시간 이상 쌓여야 한다. EV_COMPARISON_HOURS와 EV_COMPARISON_RESULT=pass는 실제 확인한 뒤에만 기록한다. |

1. 정상 웹과 조회 Worker 버전, 매핑, manifest, 호출 원장 및 D1 복구 시각을 기록한다. 최근 수집 완료 직후 EV_STATUS_OWNER=hold로 바꾸고 실행 중인 기존 수집이 없는지 확인한다.
2. activate를 실행한다. 동일 릴리스의 매핑과 BASE를 새로 만들고 최신성, 이전 세대, 원장을 확인한다. 6분 이상 지난 자료나 역행하는 시각은 거부한다. 이전 DELTA는 새 기준본을 확정할 때만 교체하고 호출 원장은 보존한다.
3. 매분 수집의 첫 성공 후 모든 그룹에 대해 조회를 시험한다. 실패 시 트리거와 그룹 조회를 끈다. 정상일 때만 EV_STATUS_OWNER=cron으로 바꾼다. Actions는 기존 5분 예약 시각에 하루 한 번의 기본정보 수집이 필요한지만 판단한다.
4. 웹에서 `?status-preview=1`로 지도·목록·상세와 Android를 점검한다. 이상이 없을 때만 웹 변수 PUBLIC_EV_GROUP_READS=true를 적용해 재배포한다. observe를 now, 1h, 24h, 48h에 각각 실행한다. 기록은 최근 24시간만 보관하므로 각 실행 로그를 남긴다. CPU·계정 총량과 화면 오류는 별도 대조한다.

## 복구

- 오표시는 웹 PUBLIC_EV_GROUP_READS를 해제해 배포하고 stop으로 신규 트리거와 묶음 조회를 끈다. Cloudflare의 기존 조회 Worker 버전도 보관한다.
- stop 완료, 예약 0건, 진행 중 수집 종료와 최종 호출량을 확인한 뒤 EV_STATUS_OWNER=actions로 돌린다. 변경분 공백이 10분 이상이면 전체 수집본을 새로 만든다. 확인 범위를 수동으로 연장하지 않는다.
- 새 충전기나 행정구역 변경은 수집 실패 원인과 해당 시점의 등록부를 대조하고 시군구 배정을 수정한다. 동일 릴리스의 매핑과 카탈로그로 재적재한다. 확인 구간의 공백이 10분 미만이면 중첩 조회로 보강한다. 그 외에는 전체 수집부터 재시작한다.
- 운영 수집과 별도로 설정된 감시 작업은 읽기 전용으로 유지한다. 관찰 중에는 추가 수집이나 외부 키 검사 호출을 하지 않는다.

## 무료 한도와 상태 비교 재현

같은 수집본으로 `groups:build`, `groups:check`, `npm run build`, `prepare-base.mjs`를 끝낸 뒤 실행한다.

```sh
node scripts/compare-published.mjs .pages/data
node scripts/d1-usage.mjs 2
```

- 첫 명령은 해당 수집본의 기준 시각으로 로컬 SQLite에 BASE를 불러온다. 실제 묶음 조회 코드로 충전소와 충전기의 ID, 지역, 상태, 변경·관측 시각을 전수 비교한다. CI도 이 검사를 실행한다.
- 두 번째 명령은 격리된 Miniflare D1에서 매분 128건, 360분마다 12,800건으로 가정해 이틀을 재생한다. 둘째 날은 원장 슬롯까지 순환한다. 분 단위 수집의 읽기·쓰기에는 인덱스와 중복 방지가 포함된다. 기준본 생성과 사용자 조회는 별도다. 그룹별 조회는 96곳을 1·2·4·8개 그룹에 나누고 첫 그룹을 바꾸어 32회 측정한다. 같은 버전과 순번의 캐시 적중 비용도 확인한다.
- 계정의 다른 사용량에 수집량, 조회 요청 수와 캐시 적중률을 반영한 읽기, 점검 비용을 더한다. 384곳을 한 번에 표시하면 96곳씩 최소 네 요청이 발생한다. 캐시는 인스턴스별로 유지된다. 로컬 측정값과 단축 재생 결과는 운영 계정 실측치 또는 24시간 비교 운전 증빙으로 등록하지 않는다.

## CPU 검증 및 호출량

- 매분 수집은 Worker 내부의 StatusPage로 분리한다. 한 페이지당 1,024건이며 페이지별로 호출 예산을 먼저 확보한다. 16페이지를 넘기거나, 페이지별 합계가 바뀌거나, 페이지 사이의 충전기가 중복되면 해당 분의 상태를 게시하지 않는다. 마지막 병합만 D1 배치를 원자적으로 확정한다. 공개 트리거와 수집 담당자는 한 개씩 유지한다.
- 조회 대상이 명시된 경우 동일 릴리스에 포함된 고정 길이 레코드의 위치를 이용해 BASE의 필요한 구간만 읽는다. 조회 Worker는 그룹마다 최대 32개소씩 조회하고, 최대 4분 단위로 변경분을 걸러낸다. 수집 Worker는 기준본을 최대 네 부분으로 나눠 반영한 후 하나의 분 단위 트랜잭션에서 확정한다. DELTA 순번, 기준 세대, 충전기 시각 검사는 유지한다. 캐시 키에는 선택한 ID의 순서도 포함된다.
- 격리 시험은 [실행 기록](https://github.com/softm/evchargingstation-worker/actions/runs/52167820252)에서 확인한다. 2026-12-28 05시 36분 KST에 별도 DB와 임시 Worker에서 공개 기준본과 합성 변경분을 사용했다. 128~12,800건의 8회 수집과 96개소 조회 7회, 시작 확인 1회, 내부 호출 44회를 Cloudflare 대시보드에서 대조했다. 성공 60회, 오류 0회였고 CPU 최고치는 수집 8ms, 조회 10ms, 내부 호출 8ms였다. API 토큰으로는 로그 조회가 허용되지 않아 대시보드의 각 호출별 CPU 필드를 확인했다. 임시 자원은 제거했다. 이 수치는 운영 원본을 사용하는 Cron의 24시간 측정값으로 등록하지 않는다.
- [확장 시험](https://github.com/softm/evchargingstation-worker/actions/runs/52168535343)에서 누적 구간의 CPU 최고치가 28ms로 확인되어 이전 단기 시험만으로 전환하지 않는다. 구간 분할과 중복 검사 개선 후 [같은 33분 분량의 재시험](https://github.com/softm/evchargingstation-worker/actions/runs/52169571051)을 진행했다. 2026-12-28 05시 51~52분 KST에 실제 Workers Free와 별도 D1에서 합성 입력 128~12,800건으로 수집 33회, 96개소 조회 10회, 준비 확인 1회, 내부 호출 391회를 실행했다. 임시 서비스 ev-cpu-f0867d11c436의 대시보드에서 CPU 필드가 있는 435건, 오류 0건, 10ms 초과 0건을 확인했다. 최고치는 수집 요청 6ms, 조회 요청 7ms, 내부 호출 10ms다. 임시 Worker와 DB를 삭제했다. HTTP로 수집 함수를 호출한 부하 시험이며 공공 API와 연결된 매분 Cron의 실측은 별도로 확인한다.
- 분할 적용 후 로컬 D1 재생 둘째 날에 수집기가 읽은 행은 128,237개, 쓴 행은 13,008개다. 운영 D1의 실제 계정 사용량과 조회 요청 부하는 따로 확인한다.
- 운영 전 전체 호출량을 새 페이지 크기로 산정한다. 하루 1,440분 중 4분에 12,800건씩, 나머지 분에 128건씩 처리한다면 총 1,488회다. 실제 데이터의 페이지 수와 장애 복구 여유를 포함한다. Node 재생의 CPU는 한 프로세스에서 모든 처리 단계를 합친 값이다. Cloudflare 실행별 CPU 한도는 각 요청과 내부 호출의 로그로 확인한다.
