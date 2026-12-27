# 충전한눈 Worker

충전한눈 상태 조회 API와 충전소 ID별 지역 그룹 매핑을 관리합니다.
웹과 전국 충전소 원본 수집은 [evchargingstation](https://github.com/softm/evchargingstation)에서 관리합니다.

운영 Worker 이름은 `evchargingstation-status`입니다. 공공데이터 인증키는 Worker Secret으로 관리하며 저장소에 넣지 않습니다.

## 범위

- 웹의 `services/status-api`와 서버 테스트를 [웹 기준 커밋 8f174f8](https://github.com/softm/evchargingstation/commit/8f174f86ae4dc7403a284944fc86b5f0c08c1c3c)에서 분리했다. Worker 진입점은 `index.js`, 요청 처리는 `worker.js`, 직접 조회와 검증은 `lib/`가 담당한다.
- 웹이 만드는 기존 `status-v1/00.json`부터 `ff.json` 파일은 충전소 검증과 정기 수집 상태 제공에 계속 사용한다. 파일 이름은 충전소 ID로 계산하며 지역 그룹과 별개다.
- [상태 API](STATUS_API.md)의 기존 주소와 필드를 유지한다. 매핑이 있는 충전소의 성공 응답은 `stationGroup`도 제공한다. 신규 충전소가 아직 매핑에 없으면 이 필드를 생략한다. 매핑은 운영사, 시도, 충전소 등록 여부 검증을 대체하지 않는다.
- 이 저장소에는 매분 Cron 및 D1 쓰기 작업이 설정되어 있지 않다. 웹의 정기 수집 일정도 유지한다.

## 검증과 갱신

Node.js 24로 아래 명령을 실행한다. 기존 배포본이나 실제 공공데이터 인증키가 필요하지 않다.

```sh
npm ci --ignore-scripts
npm run check
```

검사는 저장된 압축 파일과 시군구 배정표의 무결성, 전체 ID 역조회, 상태 API 테스트, Wrangler 배포 모의 실행, 로컬 workerd 구동을 포함한다. 로컬 테스트는 고정된 모의 응답을 사용한다. 실제 배포와 외부 API 수집을 실행하지 않는다.

| 명령 | 동작 |
|---|---|
| `npm run groups:build` | 공개된 웹 manifest와 전국 지역별 gzip을 읽어 고정 배정표로 매핑을 갱신한다. |
| `npm run groups:check` | 현재 공개 자료로 매핑을 재계산하고 저장된 매핑과 비교한다. |
| `npm run groups:build -- --from /path/to/data` | 로컬에 보관한 동일한 구조의 manifest와 releases 디렉터리로 다시 생성한다. |
| `npm run groups:check -- --from /path/to/data` | 로컬 수집본과 매핑을 비교한다. |
| `npm run build:registry` | 선택 사항인 서버 미리보기용 등록부를 생성한다. 웹 기본 빌드에는 필요 없다. |

웹 수집본이 갱신되면 매핑 생성과 검증을 실행한다. `git diff --stat -- data`에서 크기와 건수 변화를 검토한 후 압축 파일과 메타데이터를 같은 커밋에 포함한다. 자동 재게시 작업은 없다. 배포된 Worker는 배포 시점의 매핑을 사용한다.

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
