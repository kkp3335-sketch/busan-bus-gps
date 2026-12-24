# 📡 부산 실제 버스 GPS 궤적 수집기 (0원 · GitHub Actions)

부산광역시 부산버스정보시스템(BIMS) OpenAPI `busInfoByRouteId`를 하루 30번 자동 호출해서
**실제 운행 중인 부산 버스 ~2,400대의 실시간 GPS 점을 매일 약 7만 점씩** 모으는 자동 수집기입니다.
서버·비용 없이 **GitHub Actions 무료**로만 돌아갑니다.

---

## 🚀 3줄 시작 (주환님용)

1. GitHub에 **새 저장소**를 만들고, 이 폴더(`work/bus-gps-collector/`) **안의 내용 전부**를 저장소 루트에 그대로 올립니다.
   *(새 저장소 루트에 `collect_gps.py`, `.github/workflows/collect-bus-gps.yml` 이 바로 오게)*
2. 저장소 **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `BUSAN_BIMS_SERVICE_KEY`
   - Secret: 부산 버스 공공데이터 **일반 인증키(Decoding)** 값 붙여넣기 → Add secret
3. 저장소 **Actions 탭 → `collect-bus-gps` → Run workflow** 한 번 누르면 끝.
   *(이후로는 아무것도 안 해도 매일 06:00~20:30 KST, 30분마다 자동으로 돕니다.)*

> ✅ 처음 한 번 수동 실행하면 `data/raw/...` 샤드 1개 + `tracks/...` + `coverage.json` 이 생기고 자동 커밋됩니다.
> ✅ **저장소는 Public 으로 만드는 걸 추천합니다** — Public 은 Actions 시간 무제한. Private 면 무료 한도가 월 2,000분이라 30회/일 실행(월 약 900회)에 빠듯/초과할 수 있습니다.
> ✅ 모으는 데이터는 공개 공공데이터(부산 버스 위치)뿐이고 비밀번호·키는 Secret 에만 있으니 Public 이어도 안전합니다.
> ⚠️ 자동 커밋 푸시가 `403` 으로 실패하면: 저장소 **Settings → Actions → General → Workflow permissions** 를 **Read and write permissions** 로 바꿔 주세요.

---

## 💰 0원 · 한도 계산

| 항목 | 값 |
|---|---|
| 호출 1회 | 노선 1개 → 응답 1개에 **정류소 순번표 + 지금 달리는 버스들의 GPS** 가 함께 옴 |
| 하루 수집 횟수 | **30회** (KST 06:00~20:30, 30분 간격) |
| 하루 API 호출 | 291개 노선 × 30회 = **8,730건** |
| 공공데이터포털 무료 한도 | **10,000건/일** (개발계정) |
| 안전 상한 (`state/quota.json`) | **9,500건/일** — 닿으면 남은 노선을 건너뛰고 자동 중단 |
| 하루 모으는 GPS 점 | 1회 약 2,400점 × 30회 ≈ **71,640점/일** |
| 저장 용량 | 샤드 1개 gzip 약 45KB → **하루 약 1.3MB** (원시 샤드는 14일 뒤 폴더에서 정리하고 궤적·커버리지는 누적 유지) |

- GitHub Actions `schedule` 은 무료 러너 사정으로 **몇 분~십몇 분 늦게** 돌거나 드물게 한 번 건너뛸 수 있습니다.
  그럴 때는 Actions 탭에서 **Run workflow** 로 한 번 보충하면 됩니다. (한도 9,500건 상한이 있어서 여러 번 눌러도 무료 한도는 절대 안 넘어갑니다.)
- 한도는 **KST 날짜 기준**(`state/quota.json`의 `date`)으로 자동 리셋됩니다.
- 용량 참고: git 이력에는 커밋된 샤드가 남으므로 한 달 약 40MB, 일 년이면 약 450MB까지 커질 수 있습니다. 궤적(`tracks/`)·커버리지는 몇 MB 수준으로 유지됩니다. 한참 뒤에는 저장소를 새로 파거나 `data/raw` 이력을 정리해도 됩니다.

---

## 📁 쌓이는 파일

```
data/raw/YYYY-MM-DD/HHMM.jsonl.gz   실행 1회 = 샤드 1개(신규 파일만 추가 → git 이력 가벼움)
   각 줄: {"t":1798116421,"r":"5201001000","c":"71자2808","d":1,
           "la":35.19434,"lo":129.2204,"i":3,"g":214650,"l":0}
     t  = 수집 시각(epoch초, KST 기준 시각)   r = 노선ID   c = 차량번호
     d  = BIMS 방향(1·3=상행, 2·0=하행)      la/lo = 위도/경도(부산 범위만 저장)
     i  = 다음 정류장 순번(bstopidx)          g = 버스 GPS 시각(HHMMSS KST)   l = 저상(0/1)

tracks/{routeId}.json               노선별 "실제 버스가 밟은 궤적" (방향별 100m 셀 클러스터)
   cells: [[평균위도, 평균경도, 평균 along(m), 관측수], ...]  ← along 순 정렬
   vehicles: 이 노선에서 목격된 차량번호 목록

coverage.json                       커버리지 리포트 (291개 노선 중 몇 %가 실측점으로 덮였나)
   - coveragePct              : 길이 기준 커버리지 (실측 100m 셀이 덮은 길이 / 전체 노선 길이)
   - segmentsCoveragePct      : 정류장 구간(i→i+1) 기준 커버리지
   - routesWithData / routesCoverage50Pct / routesCoverage90Pct
   - byType(급행·일반·좌석·마을·심야), routes(노선별 상세)

state/quota.json                    오늘 호출 카운터 (date, used, limit, remaining)
state/last_run.json                 마지막 실행 요약 (노선 성공/실패·점 수·시간)
state/build_state.json              궤적 빌드에 이미 반영한 샤드 목록 + 누적 통계
```

- `collect_gps.py` 는 돌 때마다 새 샤드 1개(약 2,400점)만 추가합니다. (같은 분에 두 번 돌면 그 샤드에 합칩니다.)
- `build_real_tracks.py` 는 **아직 반영 안 된 샤드만** 읽어서 `tracks/*.json` 에 **관측수 가중평균으로 누적 병합**합니다.
  원시 샤드가 14일 뒤 지워져도 궤적·커버리지·누적 통계는 그대로 남습니다.
- GitHub Actions 는 **KST 20시 이후 실행(하루 1회) 또는 수동 실행** 때만 궤적 빌드·정리를 합니다.
  (매 30분마다 291개 트랙 파일을 다시 쓰지 않아 저장소가 가볍습니다.)

---

## ⏰ 자동 실행 시간표

`.github/workflows/collect-bus-gps.yml`

```yaml
on:
  schedule:
    - cron: "0,30 21,22,23,0,1,2,3,4,5,6,7,8,9,10,11 * * *"   # UTC → KST 06:00~20:30 (30회)
  workflow_dispatch:
```

| KST | 06:00 ~ 08:30 | 09:00 ~ 20:30 |
|---|---|---|
| UTC | 21:00 ~ 23:30 (전날) | 00:00 ~ 11:30 |

- 매 실행: 단위 테스트(0.03초) → 291개 노선 수집(병렬 4, 약 1.5~2분) → (20시 이후/수동이면) 궤적 빌드 → 변경분만 커밋·푸시
- `workflow_dispatch` 로 수동 실행하면 그 즉시 수집 + 궤적 빌드까지 합니다.

---

## 🛠 로컬에서 돌려보기

```bash
cd work/bus-gps-collector

# 1) 단위 테스트 (네트워크 0건)
python3 -m unittest test_collector.py -v

# 2) 스모크: 3개 노선만 호출 (3건 사용)
export BUSAN_BIMS_SERVICE_KEY='...'      # 볼트 시크릿 그대로

python3 collect_gps.py --routes 1001,100,10

# 3) 궤적·커버리지 빌드
python3 build_real_tracks.py

# 전체 291개 노선 수집 (291건 사용, 약 1.5~2분)
python3 collect_gps.py
```

- `--cap 9500` (하루 상한), `--workers 4` (병렬), `--sleep 0.05`, `--out-dir`, `--state-dir`, `--now` 옵션 지원.
- 노선 기준 데이터(정류장 순서·경로선)를 `busan-bus-navi` 최신본으로 다시 맞추려면:

```bash
python3 sync_routes_ref.py        # ../busan-bus-navi/data 를 읽기만 해서 manifest.json · routes_ref.json.gz 갱신
```

---

## 🔐 보안

- 서비스 키는 **환경변수 `BUSAN_BIMS_SERVICE_KEY` 에서만** 읽습니다. 코드·스크립트·상태 파일 어디에도 저장하지 않습니다.
- 로그·예외 메시지·`state/*.json` 에는 키 원문, URL 인코딩본, `serviceKey=...` 파라미터가 **절대 찍히지 않게 마스킹**합니다. (`mask_text`, 단위 테스트 5종으로 검증)
- GitHub 에서는 **저장소 Secret** 으로만 키를 넣습니다. `.smoke/`, `__pycache__/` 는 `.gitignore`.
- 수집 대상은 공개 공공데이터 API(부산 버스 실시간 위치)뿐이며, 차량번호·좌표·방향·저상 여부만 저장합니다.

---

## 📊 실제로 모인 데이터를 버스네비에 반영하려면 (다음 단계)

1. 며칠~2주 돌리면 `coverage.json` 의 `coveragePct` · `segmentsCoveragePct` 가 올라갑니다.
2. `tracks/{routeId}.json` 의 방향별 `cells`(평균 위경도, along 순)를 이어 붙여 노선 `path` 후보로 삼고,
   기존 `busan-bus-navi/data/routes/{routeId}.json` 의 `path` 와 비교해 **실제 버스가 더 많이 밟은 차로**
   (예: 중앙차로·버스 전용 유턴)만 교체합니다.
3. `coveragePct` 가 낮은 노선/구간은 `segmentsPct` 로 먼저 찾아 추가 수집하거나 기존 경로를 유지합니다.

---

## 📂 파일 목록

| 파일 | 역할 |
|---|---|
| `collect_gps.py` | 291개 노선 `busInfoByRouteId` 호출 → GPS 점 추출 → gzip 샤드 저장 + 호출 한도 관리 |
| `build_real_tracks.py` | 샤드 증분 반영 → 방향·along·100m 셀 클러스터링 → `tracks/*.json`, `coverage.json`, 14일 정리 |
| `sync_routes_ref.py` | `../busan-bus-navi/data` 에서 `manifest.json` · `routes_ref.json.gz` 스냅샷 생성(읽기 전용) |
| `test_collector.py` | 단위 테스트 24개 (파싱·마스킹·한도·병렬·샤드·투영·커버리지·증분·정리) |
| `.github/workflows/collect-bus-gps.yml` | 하루 30회 cron + 수동 실행, 테스트→수집→빌드→자동 커밋 |
| `manifest.json` | 노선 291개 목록(id·번호·유형·기점/종점) |
| `routes_ref.json.gz` | 노선별 방향 경로선 + 정류장 순서(along) — 궤적 정렬 기준 |
| `SMOKE_TEST.md` | 실데이터 3개 노선(1001·100·10) 스모크 테스트 결과 기록 |
| `data/`, `state/`, `tracks/`, `coverage.json` | 위에서 설명한 산출물 (처음엔 비어 있음) |
