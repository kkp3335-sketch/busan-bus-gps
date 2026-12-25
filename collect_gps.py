#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
부산 실제 버스 GPS 궤적 수집기 (0원 · GitHub Actions)
=======================================================
부산광역시 부산버스정보시스템(BIMS) OpenAPI `busInfoByRouteId`(노선 정류소 조회)는
노선의 정류소 순번표와 함께, 지금 운행 중인 버스의 실시간 GPS(lat/lin·방향·저상·차량번호)를
같은 응답의 `<item>`에 실어 내려준다. (GPS가 붙은 item에만 lat/lin/carno/direction/lowplate/gpsym 존재)

흐름:
  1) manifest.json 에서 291개 노선 목록을 읽는다.
  2) 노선마다 `busInfoByRouteId?lineid=<노선ID>` 1회 호출 → 응답에서 GPS 점 추출.
     - 좌표 정상 범위(부산 34.9~35.5 / 128.7~129.4)만 저장
     - 좌표 무효·item 누락 등 이상치는 버리고 카운트만 남김
  3) 하루 호출 한도(기본 9,500건 / 공공데이터포털 무료 10,000건)를 `state/quota.json`에
     매 호출 전에 예약 기록 → 한도에 닿으면 즉시 중단.
  4) 결과는 실행 1회 = 파일 1개 샤드: `data/raw/YYYY-MM-DD/HHMM.jsonl.gz` (KST)
     - 각 줄: {"t": epoch초, "r": 노선ID, "c": 차량번호, "d": 방향(1/3=상행, 2/0=하행),
               "la": 위도, "lo": 경도, "i": 다음 정류장 순번(bstopidx), "g": GPS시각 HHMMSS, "l": 저상(0/1)}
     - 30분마다 새 샤드 파일만 추가(기존 파일 재작성 없음 → git 이력 용량 최소화)

시크릿 보호:
  - 서비스 키는 환경변수 BUSAN_BIMS_SERVICE_KEY 에서만 읽는다.
  - 로그·예외 메시지·상태 파일 어디에도 키(원문·URL 인코딩·serviceKey= 파라미터)를 남기지 않는다.

사용법:
  export BUSAN_BIMS_SERVICE_KEY='...'
  python3 collect_gps.py                      # 291개 전 노선
  python3 collect_gps.py --routes 1001,100,10 # 스모크 테스트용 일부 노선(3회 호출)
"""
import argparse
import concurrent.futures as futures
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))

API_BASE = "https://apis.data.go.kr/6260000/BusanBIMS"
ENDPOINT = "busInfoByRouteId"
UA = "SalguBusGpsCollector/1.0 (+https://github.com/kkp3335-sketch)"

# 부산광역시 정상 GPS 범위(넉넉한 경계)
LAT_MIN, LAT_MAX = 34.9, 35.5
LON_MIN, LON_MAX = 128.7, 129.4

DEFAULT_CAP = 9500  # 공공데이터포털 개발계정 무료 10,000건/일 안전 상한
DEFAULT_MAX_ELAPSED_S = 1140  # 소프트 마감 19분 — 잡 타임아웃(25분) 전에 멈춰 수집분을 커밋하기 위함

# 노선 1개 호출 기본값: 느린/죽은 노선이 전체를 붙잡지 않도록 짧게
FETCH_TIMEOUT_S = 12
FETCH_RETRIES = 1
FETCH_BACKOFF_S = 1.0


# --------------------------------------------------------------------------- 보안(마스킹)
def mask_text(text, secret=None):
    """로그·예외 문자열에서 서비스 키와 serviceKey 파라미터를 지운다."""
    s = "" if text is None else str(text)
    if secret:
        variants = {secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}
        for v in sorted(variants, key=len, reverse=True):
            if v:
                s = s.replace(v, "***")
    s = re.sub(r"(serviceKey=)[^&\s\"'<>]+", r"\1***", s, flags=re.IGNORECASE)
    return s


def log(msg, secret=None):
    stamp = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    print(f"[{stamp}] {mask_text(msg, secret)}", flush=True)


# --------------------------------------------------------------------------- 호출 한도
class QuotaExceeded(Exception):
    pass


class ApiError(Exception):
    pass


class Quota:
    """state/quota.json — KST 날짜별 호출 카운터. 매 호출 직전에 1건 예약(저장)한다."""

    def __init__(self, state_dir, limit=DEFAULT_CAP, today=None, now_fn=None):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, "quota.json")
        self.limit = int(limit)
        self._now_fn = now_fn or (lambda: datetime.now(KST))
        self.date = today or self._now_fn().strftime("%Y-%m-%d")
        self.used = 0
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            return
        if doc.get("date") == self.date:
            try:
                self.used = int(doc.get("used", 0))
            except (TypeError, ValueError):
                self.used = 0

    def remaining(self):
        return max(0, self.limit - self.used)

    def can_call(self):
        return self.used < self.limit

    def reserve(self):
        """한도 안이면 1건 사용 예약 후 True. 한도 도달이면 False. (스레드 안전)"""
        with self._lock:
            if self.used >= self.limit:
                return False
            self.used += 1
            self._save()
            return True

    def _save(self):
        os.makedirs(self.state_dir, exist_ok=True)
        doc = {
            "date": self.date,
            "used": self.used,
            "limit": self.limit,
            "remaining": max(0, self.limit - self.used),
            "updatedAt": self._now_fn().strftime("%Y-%m-%d %H:%M:%S KST"),
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        os.replace(tmp, self.path)

    def snapshot(self):
        return {"date": self.date, "used": self.used, "limit": self.limit,
                "remaining": self.remaining()}


# --------------------------------------------------------------------------- API 호출·파싱
def fetch_route_xml(key, lineid, reserve, timeout=FETCH_TIMEOUT_S, retries=FETCH_RETRIES,
                    backoff=FETCH_BACKOFF_S, sleep_fn=time.sleep, urlopen_fn=None,
                    secret_for_log=None):
    """노선 1개 호출 → XML root. 호출 시도 1회마다 reserve()로 한도 1건 예약."""
    if urlopen_fn is None:
        urlopen_fn = urllib.request.urlopen
    last_err = None
    for attempt in range(retries + 1):
        if not reserve():
            raise QuotaExceeded()
        q = urllib.parse.urlencode({"serviceKey": key, "lineid": lineid})
        url = f"{API_BASE}/{ENDPOINT}?{q}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urlopen_fn(req, timeout=timeout) as r:
                body = r.read()
            text = body.decode("utf-8", "replace")
            root = ET.fromstring(text)
            code = (root.findtext(".//header/resultCode") or "").strip()
            if code != "00":
                msg = (root.findtext(".//header/resultMsg") or "").strip()
                raise ApiError(f"resultCode={code} resultMsg={mask_text(msg, secret_for_log or key)}")
            return root
        except ApiError as e:
            last_err = e
            # 의미상 오류(잘못된 lineid 등)는 같은 요청을 다시 보내도 같으므로 즉시 중단
            raise ApiError(mask_text(str(e), secret_for_log or key))
        except QuotaExceeded:
            raise
        except Exception as e:  # noqa: BLE001 - 네트워크 오류는 재시도
            last_err = e
            if attempt < retries:
                sleep_fn(backoff * (attempt + 1))
    raise ApiError(mask_text(f"네트워크 오류: {type(last_err).__name__}: {last_err}", secret_for_log or key))


def _to_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def parse_bus_points(root, route_id, captured_epoch,
                     lat_min=LAT_MIN, lat_max=LAT_MAX, lon_min=LON_MIN, lon_max=LON_MAX):
    """busInfoByRouteId 응답에서 GPS가 붙은 item만 뽑아 표준 점 레코드 목록으로 변환.

    한 응답 안에서 같은 차량(carno)이 두 item에 중복 등장하면 GPS시각(gpsym)이 더 늦은 것을 남긴다.
    """
    stats = {"items": 0, "withPos": 0, "invalidCoord": 0, "missingCarno": 0, "duplicates": 0}
    by_car = {}
    order = []
    for it in root.findall(".//items/item"):
        stats["items"] += 1
        lat_s = (it.findtext("lat") or "").strip()
        lon_s = (it.findtext("lin") or "").strip()
        if not lat_s or not lon_s:
            continue
        stats["withPos"] += 1
        try:
            lat = float(lat_s)
            lon = float(lon_s)
        except ValueError:
            stats["invalidCoord"] += 1
            continue
        if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
            stats["invalidCoord"] += 1
            continue
        carno = (it.findtext("carno") or "").strip()
        if not carno:
            stats["missingCarno"] += 1
        rec = {
            "t": int(captured_epoch),
            "r": route_id,
            "c": carno,
            "d": _to_int(it.findtext("direction")),
            "la": round(lat, 5),
            "lo": round(lon, 5),
            "i": _to_int(it.findtext("bstopidx")),
            "g": _to_int(it.findtext("gpsym")),
            "l": _to_int(it.findtext("lowplate")),
        }
        if not carno:
            order.append(rec)
            continue
        prev = by_car.get(carno)
        if prev is None:
            by_car[carno] = len(order)
            order.append(rec)
        else:
            stats["duplicates"] += 1
            idx = by_car[carno]
            # gpsym(시:분:초 HHMMSS)이 더 늦은(=값이 큰) 기록을 남긴다. 같으면 먼저 온 것 유지.
            if (rec["g"] or 0) > (order[idx]["g"] or 0):
                order[idx] = rec
    return order, stats


# --------------------------------------------------------------------------- 샤드 저장
def shard_path_for(out_dir, now_kst):
    day = now_kst.strftime("%Y-%m-%d")
    hhmm = now_kst.strftime("%H%M")
    return os.path.join(out_dir, day, f"{hhmm}.jsonl.gz"), f"{day}/{hhmm}"


def write_shard(path, points):
    """기존 샤드(같은 분 재실행)가 있으면 줄을 합쳐 원자적으로 다시 쓴다."""
    lines = []
    if os.path.exists(path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(line)
    for p in points:
        lines.append(json.dumps(p, ensure_ascii=False, separators=(",", ":")))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    with open(tmp, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(payload)
    os.replace(tmp, path)
    return len(lines)


# --------------------------------------------------------------------------- 노선 목록·수집 루프
def load_manifest(path):
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    return doc.get("routes", [])


def select_routes(routes, spec):
    """--routes 스펙("1001,100,10" 또는 노선ID)을 manifest 항목으로 선택."""
    if not spec:
        return list(routes), []
    tokens = [t.strip().lower() for t in spec.split(",") if t.strip()]
    picked, unknown = [], []
    for t in tokens:
        hit = [r for r in routes if str(r.get("number", "")).lower() == t or str(r.get("id", "")).lower() == t]
        if hit:
            for r in hit:
                if r not in picked:
                    picked.append(r)
        else:
            unknown.append(t)
    return picked, unknown


def collect_routes(routes, key, quota, out_dir, now_kst, sleep_s=0.1,
                   fetch_fn=None, log_fn=None, workers=1,
                   max_elapsed_s=DEFAULT_MAX_ELAPSED_S, clock_fn=None):
    """routes 목록을 호출해 GPS 점을 모으고 샤드에 저장. 요약 dict 반환.

    workers>1 이면 스레드로 병렬 호출(한도 예약은 Quota 가 스레드 안전하게 처리).
    max_elapsed_s(기본 1140초=19분) 소프트 마감에 닿으면 아직 시작하지 않은 노선은
    건너뛰고, 이미 모은 점만 샤드에 저장한 뒤 stoppedDeadline=True 로 정상 반환한다.
    """
    if fetch_fn is None:
        fetch_fn = fetch_route_xml
    if log_fn is None:
        log_fn = lambda m: log(m, key)
    if clock_fn is None:
        clock_fn = time.time
    started = clock_fn()
    deadline = (started + max_elapsed_s) if max_elapsed_s is not None else None
    stop_event = threading.Event()

    def past_deadline():
        return deadline is not None and clock_fn() >= deadline

    captured = int(now_kst.timestamp())
    all_points = []
    stats_sum = {"items": 0, "withPos": 0, "invalidCoord": 0, "missingCarno": 0, "duplicates": 0}
    failed_by_idx = {}
    ok = 0
    stopped = {"quota": False, "deadline": False}

    def handle(idx, route):
        if stop_event.is_set():
            return None
        rid = route["id"]
        if not quota.can_call():
            stopped["quota"] = True
            return None

        def reserve():
            # 마감 플래그가 서면 재시도 예약을 거부해 스레드가 빨리 빠져나오게 한다
            if stop_event.is_set():
                return False
            return quota.reserve()

        try:
            root = fetch_fn(key, rid, reserve)
        except QuotaExceeded:
            if not stop_event.is_set():
                stopped["quota"] = True
            return None
        except Exception as e:  # noqa: BLE001 - 노선 하나 실패는 나머지 계속
            return (idx, route, None, None, mask_text(e, key)[:200])
        try:
            pts, st = parse_bus_points(root, rid, captured)
        except Exception as e:  # noqa: BLE001 - 응답 형식 이상은 그 노선만 실패 처리
            return (idx, route, None, None, mask_text(e, key)[:200])
        if sleep_s and not stop_event.is_set():
            time.sleep(sleep_s)
        return (idx, route, pts, st, None)

    results = []
    if workers and workers > 1:
        ex = futures.ThreadPoolExecutor(max_workers=int(workers))
        try:
            fut_map = {ex.submit(handle, i, r): (i, r) for i, r in enumerate(routes)}

            def collect_done(done_futs):
                for f in done_futs:
                    idx, route = fut_map[f]
                    try:
                        res = f.result()
                    except futures.CancelledError:
                        continue
                    except Exception as e:  # noqa: BLE001
                        results.append((idx, route, None, None, mask_text(e, key)[:200]))
                        continue
                    if res is not None:
                        results.append(res)

            pending = set(fut_map)
            while pending:
                wait_s = None
                if deadline is not None:
                    remaining = deadline - clock_fn()
                    if remaining <= 0:
                        stopped["deadline"] = True
                        stop_event.set()
                        done = {f for f in pending if f.done()}
                        pending = pending - done
                        collect_done(done)
                        break
                    wait_s = min(remaining, 1.0)
                done, pending = futures.wait(pending, timeout=wait_s,
                                             return_when=futures.FIRST_COMPLETED)
                collect_done(done)
                if past_deadline():
                    stopped["deadline"] = True
                    stop_event.set()
                    done = {f for f in pending if f.done()}
                    pending = pending - done
                    collect_done(done)
                    break
        finally:
            # 대기 중인 노선은 취소하고, 실행 중인 소수 스레드는 기다리지 않고 빠져나온다
            ex.shutdown(wait=False, cancel_futures=True)
    else:
        for i, r in enumerate(routes):
            if past_deadline():
                stopped["deadline"] = True
                stop_event.set()
                break
            if not quota.can_call():
                stopped["quota"] = True
                break
            res = handle(i, r)
            if res is not None:
                results.append(res)
                whole_fail = res[4] is not None
                # 순차 실행은 한도 소진 시 다음 반복에서 멈춘다
                if not whole_fail and not quota.can_call():
                    stopped["quota"] = True
                    break
            if past_deadline():
                stopped["deadline"] = True
                stop_event.set()
                break

    results.sort(key=lambda x: x[0])
    for idx, route, pts, st, err in results:
        if err is not None:
            failed_by_idx[idx] = {"id": route["id"], "number": route.get("number", ""), "error": err}
            continue
        for k in stats_sum:
            stats_sum[k] += st.get(k, 0)
        all_points.extend(pts)
        ok += 1
    failed = [failed_by_idx[k] for k in sorted(failed_by_idx)]
    skipped = max(0, len(routes) - ok - len(failed))

    shard_rel = None
    total_lines = 0
    if all_points:
        path, sid = shard_path_for(out_dir, now_kst)
        total_lines = write_shard(path, all_points)
        try:
            shard_rel = os.path.relpath(path, os.path.dirname(os.path.dirname(out_dir)))
        except ValueError:
            shard_rel = path

    summary = {
        "at": now_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
        "routesRequested": len(routes),
        "routesOk": ok,
        "routesFailed": len(failed),
        "failed": failed[:20],
        "points": len(all_points),
        "shardLines": total_lines,
        "stats": stats_sum,
        "quota": quota.snapshot(),
        "stoppedByQuota": stopped["quota"],
        "stoppedDeadline": stopped["deadline"],
        "routesSkipped": skipped,
        "shard": shard_rel,
        "durationS": round(clock_fn() - started, 1),
    }
    return summary


def write_last_run(state_dir, summary):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "last_run.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description="부산 실제 버스 GPS 궤적 수집기 (BIMS busInfoByRouteId)")
    ap.add_argument("--root", default=HERE, help="기본 폴더 (manifest/기본 출력 경로 기준)")
    ap.add_argument("--manifest", default=None, help="노선 목록 manifest.json 경로")
    ap.add_argument("--routes", default=None,
                    help="일부 노선만 수집 (버스 번호 또는 노선ID, 쉼표 구분. 예: 1001,100,10)")
    ap.add_argument("--cap", type=int, default=DEFAULT_CAP, help="하루 호출 상한 (기본 9500)")
    ap.add_argument("--sleep", type=float, default=0.05, help="호출 사이 대기초 (기본 0.05)")
    ap.add_argument("--workers", type=int, default=4, help="병렬 호출 스레드 수 (기본 4, 1=순차)")
    ap.add_argument("--max-elapsed", type=float, default=DEFAULT_MAX_ELAPSED_S,
                    help="소프트 마감 초 (기본 1140 = 19분, 0=끄기)")
    ap.add_argument("--out-dir", default=None, help="샤드 출력 폴더 (기본 <root>/data/raw)")
    ap.add_argument("--state-dir", default=None, help="상태 폴더 (기본 <root>/state)")
    ap.add_argument("--key-env", default="BUSAN_BIMS_SERVICE_KEY", help="서비스 키 환경변수 이름")
    ap.add_argument("--now", default=None,
                    help="(시험용) 기준 시각 ISO8601 KST. 예: 2026-12-24T06:00:00+09:00")
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    manifest_path = args.manifest or os.path.join(root, "manifest.json")
    out_dir = args.out_dir or os.path.join(root, "data", "raw")
    state_dir = args.state_dir or os.path.join(root, "state")

    key = os.environ.get(args.key_env, "").strip()
    if not key:
        print(f"오류: 환경변수 {args.key_env} 가 없습니다. (GitHub Actions: secrets.{args.key_env})",
              file=sys.stderr)
        return 2

    try:
        routes = load_manifest(manifest_path)
    except OSError as e:
        print(mask_text(f"오류: manifest 를 읽지 못했습니다: {e}", key), file=sys.stderr)
        return 2

    picked, unknown = select_routes(routes, args.routes)
    if unknown:
        print(f"오류: manifest 에 없는 노선: {', '.join(unknown)}", file=sys.stderr)
        return 2
    if not picked:
        print("오류: 수집할 노선이 없습니다.", file=sys.stderr)
        return 2

    if args.now:
        now_kst = datetime.fromisoformat(args.now).astimezone(KST)
    else:
        now_kst = datetime.now(KST)

    quota = Quota(state_dir, limit=args.cap, today=now_kst.strftime("%Y-%m-%d"))
    if not quota.can_call():
        log(f"오늘 호출 한도 도달 ({quota.used}/{quota.limit}) — 수집 건너뜀", key)
        summary = {
            "at": now_kst.strftime("%Y-%m-%d %H:%M:%S KST"), "routesRequested": len(picked),
            "routesOk": 0, "routesFailed": 0, "failed": [], "points": 0, "shardLines": 0,
            "stats": {"items": 0, "withPos": 0, "invalidCoord": 0, "missingCarno": 0, "duplicates": 0},
            "quota": quota.snapshot(), "stoppedByQuota": True, "stoppedDeadline": False,
            "routesSkipped": len(picked), "shard": None, "durationS": 0.0,
        }
        write_last_run(state_dir, summary)
        return 0

    log(f"수집 시작 — 노선 {len(picked)}개, 오늘 사용 {quota.used}/{quota.limit}, 병렬 {args.workers}", key)
    summary = collect_routes(picked, key, quota, out_dir, now_kst, sleep_s=args.sleep,
                             workers=args.workers,
                             max_elapsed_s=args.max_elapsed or None)
    write_last_run(state_dir, summary)

    q = summary["quota"]
    log(f"수집 완료 — 노선 {summary['routesOk']}/{summary['routesRequested']} 성공"
        f"(실패 {summary['routesFailed']}), GPS 점 {summary['points']:,}개"
        f"(좌표무효 {summary['stats']['invalidCoord']}, 중복제거 {summary['stats']['duplicates']}),"
        f" 호출 {q['used']}/{q['limit']} (남은 {q['remaining']}), {summary['durationS']}초", key)
    if summary["stoppedByQuota"]:
        log(f"한도 상한 도달로 중단 — 남은 노선 {summary['routesSkipped']}개는 다음 실행에서", key)
    if summary["stoppedDeadline"]:
        log(f"소프트 마감 도달로 중단 — stopped_deadline: true, 미수집 노선 {summary['routesSkipped']}개는 다음 실행에서", key)
    for f in summary["failed"][:5]:
        log(f"  실패 노선 {f['number']}({f['id']}): {f['error']}", key)
    if summary["shard"]:
        log(f"샤드 저장: {summary['shard']} (누적 {summary['shardLines']:,}줄)", key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
