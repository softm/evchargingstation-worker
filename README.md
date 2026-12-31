# 충전한눈 Worker

충전한눈 상태 조회 API와 충전소 ID별 지역 그룹 매핑을 관리합니다.
웹 화면은 [evchargingstation](https://github.com/softm/evchargingstation)에서 관리합니다.

운영 Worker 이름은 `evchargingstation-status`입니다. 공공데이터 인증키는 Worker Secret으로 관리하며 저장소에 넣지 않습니다.

[Worker 매분 수집·BASE/DELTA·복구 설계](WORKER-MINUTE.md) · [GitHub Actions 30초·1분 비교 결과](ACTIONS-CADENCE.md)

## 전국 수집과 GitHub Pages

[데이터 목록](https://softm.github.io/evchargingstation-worker/data/manifest.json) · [수집 현황](https://ev.softm.net/data-status.html) · [실행 내역](https://github.com/softm/evchargingstation-worker/actions/workflows/collect-and-deploy.yml)

- 이 저장소의 Actions가 전국 자료, 요금, 수집 시각, 검색 인덱스와 256개 등록부를 만든다. Pages 아티팩트는 .pages 디렉터리만 포함한다. 인증키와 요청 원장, 원본 상태 캐시는 포함하지 않는다.
- 첫 게시에서는 기존 정상 스냅샷만 검증해 옮긴다. 웹 저장소의 수집을 중지하고 마지막 KST 일일 원장 날짜와 횟수를 확인한 다음 이 저장소의 Actions 변수 EV_COLLECTION_HANDOFF에 YYYY-MM-DD:횟수 형식으로 설정한다. 이 값이 있어야 예약 수집이 켜지고 이전 주소로부터 가져오기는 닫힌다. 이후에도 값을 유지한다. 새 원장에서 더 큰 횟수를 줄이지 않는다.
- 한국환경공단 키는 이 저장소의 DATA_GO_KR_SERVICE_KEY Secret에 등록한다. PAUSE_EV_COLLECTION=true는 예약 일시 중지다. 기존 담당이 actions일 때 전국 충전기 상태 변경분(getChargerStatus)을 5분마다 수집한다. 직전 수집 기준 시각에 5분을 더해 다음 실행 한 건을 workflow_dispatch로 요청한다. GitHub 자체 schedule은 유지하며 이미 대기 중인 실행이 있으면 추가 요청을 생략한다. GitHub 상황에 따라 실행이 지연될 수 있다. 통신 장애로 3회 요청이 실패하면 원장을 저장하고 기본적으로 실패 1분 후를 목표로 재시도한다. 자동 변경분 수집 첫 페이지에서 연결 시간 초과만 이어지면 연결 제한을 8초, 4초, 4초로 적용한다. 응답 대기 시간은 유지한다. 세 번 모두 연결 시간 초과이고 직전 기준시각에서 5분 이상 9분 미만에 처음 실패하면 원장 저장과 준비 후 추가 대기 없이 다음 러너를 요청한다. 이 재시도에서 상태 첫 페이지 연결이 세 번 모두 시간 초과된 경우에는 직전 기준시각에서 5분 이상 7분 45초 미만에 실패하면 7분 45초에, 8분 초과 9분 미만에 실패하면 9분에 기존 후속 작업 한 건을 요청한다. 준비가 늦으면 각각 8분 35초와 9분 10초까지만 즉시 요청할 수 있다. 같은 기준시각에서 각 구간은 한 번만 사용하며 대기 중인 예약에 양보한다. 7분 45초부터 8분까지는 기존 8분 35초 요청을 유지한다. 일반 상태 통신 오류는 5~8분 사이에 실패하고 준비가 8분 35초 이내에 끝났을 때 9분을 목표로 한다. 마지막 1분에 실패하면 만료 후 전체 복구 절차를 따른다. 그 외 연속 통신 장애에는 5분 간격으로 돌아가며, 일일 예산 소진과 다른 오류에는 후속 요청을 중지한다. 직전 검증 시각부터 10분 안에 변경분을 모두 받을 수 있는 경우에만 기존 기준본을 재사용한다. 자동 요청과 자체 예약의 증빙은 구분한다. 전체 정보(getChargerInfo)는 하루 간격 또는 누락 복구 시 수집한다. Worker로 이전하면 후속 요청을 중지한다. 운영 Actions의 내부 예산은 실행당 100회, KST 하루 30,000회다. 5분 간격 하루 288회 × 실행당 최대 100회에 복구 여유 1,200회를 둔다. 실제 요청만 차감한다. MAX_API_CALLS_PER_DAY 저장소 변수가 우선하며 수집과 전환 검사에서 동일하게 적용한다. 잔여량이 한 번의 최대 실행량보다 적으면 Actions 경고를 남긴다. 로컬 기본값은 하루 1,000회다. 공공데이터 승인량과 별개이며 전환 전 다른 용도의 여유분을 재검증한다. 승인된 요금표 수집만 CHARGEINFO_REUSE_APPROVED로 활성화한다.
- Pages 검증에서 등록부 00·ff가 불일치하면 게시 성공을 기록하지 않는다. 직전 정상 게시에서 저장한 같은 경로의 SHA-256과 공개 응답이 일치하고, 직전 기준시각이 더 이르며 현재 매니페스트가 재검사에서도 일치할 때만 기존 5분 인계를 허용한다. 이전 해시가 없거나 원인 불명인 불일치는 인계 근거로 쓰지 않는다. 이 검사는 원본 API를 호출하지 않는다.
- GitHub가 후속 실행 생성 실패를 명시한 HTTP 500 응답에 한해 10초 후와 추가 15초 후에 활성 상태, 실행 목록과 main을 확인한다. 도착한 정기 실행, 대기 작업, 더 새로운 실행 또는 커밋이 없을 때만 같은 기준시각과 입력으로 한 번 더 요청한다. 시간 초과 등 전달 결과가 불분명한 경우에는 재전송하지 않는다. 이 과정에서 공공 API를 호출하거나 정기 수집 증빙을 만들지 않는다.
- 전국 기본정보 병렬 수집에서 서로 다른 두 페이지의 응답 헤더 수신 중 연결이 초기화되면 해당 수집의 새 페이지 동시 처리를 최대 2개로 제한한다. 이미 시작한 페이지는 중단하지 않으며 다음 전국 수집에서는 원래 설정으로 시작한다. 페이지 크기와 재시도 횟수는 그대로 유지한다.
- 전국 기본정보 병렬 수집 중 같은 페이지에서 응답 헤더 수신 전 연결이 두 번 연속 초기화되면 진행 중인 다른 페이지가 끝난 뒤 기존 세 번째 요청만 단독으로 보낸다. 대기 중 다른 페이지가 최종 실패하면 요청을 취소한다. 원장 차감, 페이지 번호·총계·건수 검사와 전체 실패 판정을 유지한다. 상태 변경분과 1분 실측의 요청 간격은 변경하지 않는다.
- Actions가 수집을 담당하고 정상 작동 중일 때 일반 코드 push 시점에 직전 정상 자료가 210~300초 지났으면 같은 자료를 재게시하지 않는다. 대기 중인 정기 실행을 우선하며, 없으면 기존 5분 시점의 후속 실행에서 새 코드로 수집·게시한다. 이때 대기한 push는 정기 수집 실적에 포함하지 않는다.
- auto는 24시간 주기 또는 상태 확인 공백이 10분을 넘으면 전체 수집을 수행한다. full은 전체 수집, status는 변경분을 우선하며 상태 공백은 전체 수집으로 복구한다. skip은 기존 캐시를 다시 게시한다. 실패한 수집은 이전 정상 게시본을 유지하고 Actions에서 실패로 보고한다. Pages 게시와 Cloudflare 코드 배포는 별도 작업이다.
- 로컬 검증은 python -m unittest discover -s tests, npm run check, node scripts/import-pages.mjs --current, node scripts/build-pages.mjs 순서로 진행한다.

## 범위

- 웹의 `services/status-api`와 서버 테스트를 [웹 기준 커밋 8f174f8](https://github.com/softm/evchargingstation/commit/8f174f86ae4dc7403a284944fc86b5f0c08c1c3c)에서 분리했다. Worker 진입점은 `index.js`, 요청 처리는 `worker.js`, 직접 조회와 검증은 `lib/`가 담당한다.
- 이 저장소가 게시하는 `status-v1/00.json`부터 `ff.json` 파일은 충전소 검증과 정기 수집 상태 제공에 계속 사용한다. 파일 이름은 충전소 ID로 계산하며 지역 그룹과 별개다.
- [상태 API](STATUS_API.md)의 기존 주소와 필드를 유지한다. 매핑이 있는 충전소의 성공 응답은 `stationGroup`도 제공한다. 신규 충전소가 아직 매핑에 없으면 이 필드를 생략한다. 매핑은 운영사, 시도, 충전소 등록 여부 검증을 대체하지 않는다.
- 전국 수집은 기본적으로 GitHub Actions가 담당한다. [매분 수집과 D1 운영 절차](ROLLOUT.md)를 따를 때만 별도 Cron과 그룹 조회가 켜진다.

## 검증과 갱신

Node.js 24로 아래 명령을 실행한다. 기존 배포본이나 실제 공공데이터 인증키가 필요하지 않다.

```sh
npm ci --ignore-scripts
npm run check
```

검사는 저장된 압축 파일과 시군구 배정표의 무결성, 전체 ID 역조회, 상태 API 테스트, Wrangler 배포 모의 실행, 로컬 workerd 구동을 포함한다. 로컬 테스트는 고정된 모의 응답을 사용한다. 실제 배포와 외부 API 수집을 실행하지 않는다.

| 명령 | 동작 |
|---|---|
| `npm run groups:build` | 공개된 데이터 manifest와 전국 지역별 gzip을 읽어 고정 배정표로 매핑을 갱신한다. |
| `npm run groups:check` | 현재 공개 자료로 매핑을 재계산하고 저장된 매핑과 비교한다. |
| `npm run groups:build -- --from /path/to/data` | 로컬에 보관한 동일한 구조의 manifest와 releases 디렉터리로 다시 생성한다. |
| `npm run groups:check -- --from /path/to/data` | 로컬 수집본과 매핑을 비교한다. |
| `npm run build:registry` | 선택 사항인 서버 미리보기용 등록부를 생성한다. 웹 기본 빌드에는 필요 없다. |

공개 수집본이 갱신되면 매핑 생성과 검증을 실행한다. `git diff --stat -- data`에서 크기와 건수 변화를 검토한 후 압축 파일과 메타데이터를 같은 커밋에 포함한다. 전국 수집과 게시 과정에서 동일 릴리스의 매핑을 재생성하고 검증한다. 배포된 Worker는 배포 시점의 매핑을 사용한다.

## 매핑 계약

| 파일 | 역할 |
|---|---|
| [district-groups.json](data/district-groups.json) | 시군구 코드별 그룹 번호 1~32를 고정한다. |
| [station-groups.json.gz](data/station-groups.json.gz) | 충전소 ID 문자열을 숫자 그룹으로 변환하는 JSON 객체다. |
| [station-groups.meta.json](data/station-groups.meta.json) | 출처, 기준 시각, 원본 릴리스, 파일 크기, SHA-256, 그룹별 충전소 및 충전기 수를 보관한다. |

첫 배정은 시군구별 충전소 좌표의 중앙값을 사용한다. 위도 및 경도 방향으로 자른 후보들 중 충전기 수의 편차와 각 그룹에 속한 시군구 중심점의 분포를 함께 고려해 32개 그룹을 잡았다. 행정구역 경계가 맞닿는지까지 보장하지 않는다. 한 시군구는 한 그룹에만 속한다. 일상 갱신에서는 이 배정표를 유지하며 같은 시군구의 신규 충전소는 기존 그룹을 따른다.

신규 시군구가 있으면 임의로 배정하지 않고 생성을 중단한다. 인접 지역과 그룹별 대수를 검토한 뒤 `district-groups.json`에 해당 코드만 보완하고 다시 실행한다. 누락된 지역 파일, 수량 불일치, 중복 ID, 불완전한 자료, 더 오래된 원본도 거부한다. 최초 배정 알고리즘을 재현할 때만 별도의 빈 출력 경로를 지정한다.

```sh
npm run groups:build -- --from /path/to/data --out .cache/recreated --bootstrap
```

빌드 단계에서 gzip을 풀어 검증한 다음 ID 순서의 고정 폭 인덱스를 생성한다. Wrangler가 인덱스를 데이터 모듈로 포함한다. 조회 시 별도 매핑 저장소 요청이나 전국 JSON 재해석은 발생하지 않는다.

```js
import { stationGroups } from './lib/station-groups.js';
import bytes from './.compiled/station-groups.bin';

const groups = stationGroups(bytes);
const column = groups.column(statId);
const {byGroup, unmatched} = groups.groupChanges(statusRows);
```

`column`은 `g01`~`g32` 또는 `null`을 반환한다. 변경분 분류는 각 충전기의 원본 행을 보존한다. 알 수 없는 ID는 `unmatched`에서 확인하고 매핑 갱신 후 재처리해야 한다. 동일 ID의 상태 시각 비교, 중복 제거와 DB 저장은 후속 수집기의 역할이다.

## 운영과 복구

배포 전 `DATA_GO_KR_SERVICE_KEY`를 기존 Worker Secret으로 유지하고 Wrangler 계정과 프로젝트 이름을 확인한다. 비밀값은 코드, 로그, 압축 파일, 웹 설정에 넣지 않는다. 배포 승인이 있을 때만 이 저장소에서 Worker를 배포한다. 기존 웹 빌드 순서 및 API URL은 그대로 둔다. 이상이 생기면 이전 Cloudflare Worker 버전으로 복원한다. 매핑 관련 커밋을 되돌릴 때는 세 데이터 파일과 코드 버전을 함께 맞춘다.
