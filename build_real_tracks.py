#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
실제 버스 GPS 점 → 실측 궤적(tracks/{routeId}.json) + 커버리지 리포트(coverage.json)
======================================================================================
입력:
  - routes_ref.json.gz : 노선별 방향(상/하행) 경로선 + 정류장 순서(along 미터)
  - data/raw/YYYY-MM-DD/HHMM.jsonl.gz : collect_gps.py 가 남긴 실제 버스 GPS 점 샤드
  - state/build_state.json : 이미 반영한 샤드 목록(ingested) + 누적 통계

처리:
  1) 아직 반영하지 않은 새 샤드만 읽는다(중복 반영 방지).
  2) 점마다 `bstopidx`(다음 정류장 순번)로 상/하행 방향을 고르고, 그 방향 경로선에 수직 투영:
       - along(경로 시작부터의 거리, m), offset(경로선에서 벗어난 거리, m)
       - offset ≤ 100m 만 유효점. 그 이상은 이탈점(offRoute)으로 카운트.
  3) `bin = along // 100m` 로 클러스터링(방향별) → 셀 [평균위도, 평균경도, 평균along, 관측수].
     기존 tracks/{routeId}.json 이 있으면 관측수 가중평균으로 누적 병합(증분).
  4) 커버리지:
       - 길이 커버리지: 실측 셀이 덮은 100m 구간 길이 / 전체 노선 길이(상+하행 합)
       - 정류장 구간 커버리지: 실측 셀이 하나라도 있는 (정류장 i → i+1) 구간 수 / 전체 구간 수
  5) `--prune-raw-days N` 이면 N일보다 오래된 원시 샤드 폴더를 삭제(이미 tracks 에 반영됨).

사용법:
  python3 build_real_tracks.py                    # 증분 빌드 + 14일 보관
  python3 build_real_tracks.py --prune-raw-days 14
  python3 build_real_tracks.py --rebuild          # tracks/ 를 비우고 원시 샤드 전체에서 다시 계산
"""
import argparse
import bisect
import glob
import gzip
import json
import math
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))

BIN_M = 100.0          # 궤적 클러스터링 구간 길이(m)
MAX_OFFSET_M = 100.0   # 경로선 이탈 허용 거리(m) — 이보다 멀면 GPS 이상치로 보고 버림
SCHEMA = 1


def hav(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


class Polyline:
    """방향 경로선 → 로컬 평면(m) + 누적거리. 수직 투영으로 (along, offset) 계산."""

    def __init__(self, path, origin):
        self.lat0, self.lon0 = origin
        self.kx = 111320.0 * math.cos(math.radians(origin[0]))
        self.ky = 110540.0
        self.pts = [((lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky) for lat, lon in path]
        self.cum = [0.0]
        for i in range(1, len(path)):
            self.cum.append(self.cum[-1] + hav(path[i - 1][0], path[i - 1][1], path[i][0], path[i][1]))
        self.length = self.cum[-1] if self.cum else 0.0

    def project(self, lat, lon, window=None):
        """가장 가까운 구간에 투영 → (along_m, offset_m). 점/경로가 없으면 (None, None)."""
        n = len(self.pts)
        if n == 0:
            return None, None
        if n == 1:
            px, py = (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky
            return 0.0, math.hypot(px - self.pts[0][0], py - self.pts[0][1])
        i0, i1 = 0, n - 2  # segment index range
        if window is not None:
            lo, hi = window
            i0 = max(0, min(n - 2, bisect.bisect_left(self.cum, lo) - 1))
            i1 = max(i0, min(n - 2, bisect.bisect_right(self.cum, hi)))
        px, py = (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky
        pts, cum = self.pts, self.cum
        best_d2 = float("inf")
        best_along = None
        for i in range(i0, i1 + 1):
            x1, y1 = pts[i]
            x2, y2 = pts[i + 1]
            dx, dy = x2 - x1, y2 - y1
            l2 = dx * dx + dy * dy
            if l2 <= 1e-12:
                t = 0.0
            else:
                t = ((px - x1) * dx + (py - y1) * dy) / l2
                if t < 0.0:
                    t = 0.0
                elif t > 1.0:
                    t = 1.0
            nx, ny = x1 + t * dx, y1 + t * dy
            d2 = (px - nx) ** 2 + (py - ny) ** 2
            if d2 < best_d2:
                best_d2 = d2
                best_along = cum[i] + t * (cum[i + 1] - cum[i])
        return best_along, math.sqrt(best_d2)


class RouteModel:
    """routes_ref.json.gz 의 노선 하나. Polyline 은 실제 투영이 필요할 때만 만든다(지연 초기화)."""

    def __init__(self, rid, ref):
        self.id = rid
        self.number = ref.get("number", "")
        self.type = ref.get("type", "")
        self.dirs = []
        allpts = [p for d in ref.get("directions", []) for p in d.get("path", [])]
        if allpts:
            o_lat = sum(p[0] for p in allpts) / len(allpts)
            o_lon = sum(p[1] for p in allpts) / len(allpts)
        else:
            o_lat, o_lon = 35.15, 129.05
        self._origin = (o_lat, o_lon)
        for d in ref.get("directions", []):
            stops = d.get("stops", [])
            alongs = []
            for s in stops:
                try:
                    alongs.append(float(s[5]))
                except (IndexError, TypeError, ValueError):
                    alongs.append(0.0)
            self.dirs.append({
                "id": d.get("id", f"{rid}-{len(self.dirs)}"),
                "kind": d.get("kind", ""),
                "length": float(d.get("length") or 0.0),
                "_path": d.get("path", []),
                "_pl": None,
                "stops": stops,
                "stop_along": alongs,
            })

    def polyline(self, di):
        d = self.dirs[di]
        if d["_pl"] is None:
            d["_pl"] = Polyline(d["_path"], self._origin)
            if d["length"] <= 0:
                d["length"] = d["_pl"].length
        return d["_pl"]


def load_routes_ref(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        doc = json.load(f)
    return doc.get("routes", {})


def load_manifest(path):
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    return doc.get("routes", [])


# --------------------------------------------------------------------------- 방향 판정·투영
def direction_index_for_point(model, pt):
    """bstopidx(1부터 시작하는 API 정류소 순번) → 방향 인덱스.

    busInfoByRouteId 의 정류소 목록은 [정방향(상행) 정류장들] + [반대방향(하행) 정류장들] 순서다.
    """
    if not model.dirs:
        return None
    idx = pt.get("i")
    if idx is None or idx < 1:
        return None
    if len(model.dirs) == 1:
        return 0
    n0 = len(model.dirs[0]["stops"])
    return 0 if idx <= n0 else 1


def project_point(model, pt, max_offset=MAX_OFFSET_M):
    """점 하나를 노선 방향 경로선에 투영 → (dir_idx, along_m, offset_m)."""
    lat, lon = pt.get("la"), pt.get("lo")
    if lat is None or lon is None:
        return None, None, None
    di = direction_index_for_point(model, pt)
    cands = [di] if (di is not None and di < len(model.dirs)) else list(range(len(model.dirs)))
    best = None
    for cand in cands:
        d = model.dirs[cand]
        pl = model.polyline(cand)
        window = None
        if di is not None and d["stops"]:
            offset_base = len(model.dirs[0]["stops"]) if (cand == 1 and len(model.dirs) > 1) else 0
            local = int(pt.get("i") or 0) - 1 - offset_base
            if 0 <= local < len(d["stops"]):
                cur = d["stop_along"][local]
                prev = d["stop_along"][local - 1] if local > 0 else 0.0
                lo = max(0.0, min(prev, cur) - 400.0)
                hi = max(prev, cur) + 400.0
                window = (lo, hi)
        along, off = pl.project(lat, lon, window)
        if along is None:
            continue
        if window is not None and off is not None and off > max_offset * 0.75:
            # 창 안에서 멀면 전체 경로에서 다시 찾는다(정류장 순번 이상·GPS 튐 대비)
            a2, o2 = pl.project(lat, lon)
            if o2 is not None and o2 < off:
                along, off = a2, o2
        if best is None or off < best[2]:
            best = (cand, along, off)
    if best is None:
        return None, None, None
    return best


# --------------------------------------------------------------------------- 샤드 읽기
def list_shards(raw_dir):
    out = []
    for p in glob.glob(os.path.join(raw_dir, "*", "*.jsonl.gz")):
        day = os.path.basename(os.path.dirname(p))
        hhmm = os.path.basename(p).split(".")[0]
        out.append((f"{day}/{hhmm}", p, day))
    out.sort()
    return out


def load_shard(path):
    pts = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                pts.append(json.loads(line))
            except ValueError:
                continue
    return pts


# --------------------------------------------------------------------------- 커버리지 계산
def _bin_overlap(bin_idx, bin_m, length):
    a = bin_idx * bin_m
    if a >= length:
        return 0.0
    return max(0.0, min(a + bin_m, length) - a)


def direction_coverage(d, cells, bin_m=BIN_M):
    length = float(d["length"])
    nbins = int(math.ceil(length / bin_m)) if length > 0 else 0
    covered_bins = set()
    covered_m = 0.0
    for c in cells:
        try:
            along = float(c[2])
        except (IndexError, TypeError, ValueError):
            continue
        b = int(along // bin_m)
        if 0 <= b < nbins and b not in covered_bins:
            covered_bins.add(b)
            covered_m += _bin_overlap(b, bin_m, length)
    stops = d["stops"]
    stop_along = d["stop_along"]
    alongs = []
    for c in cells:
        try:
            alongs.append(float(c[2]))
        except (IndexError, TypeError, ValueError):
            pass
    alongs.sort()
    total_seg = 0
    covered_seg = 0
    for i in range(len(stops) - 1):
        a = stop_along[i]
        b = stop_along[i + 1]
        if b <= a:
            continue
        total_seg += 1
        # 셀 평균 along 이 [정류장 i, 정류장 i+1) 구간 안에 하나라도 있으면 덮인 구간
        k = bisect.bisect_left(alongs, a)
        if k < len(alongs) and alongs[k] < b:
            covered_seg += 1
    pts = 0
    for c in cells:
        try:
            pts += int(c[3])
        except (IndexError, TypeError, ValueError):
            pass
    return {
        "lengthM": int(round(length)),
        "coveredM": int(round(covered_m)),
        "coveragePct": round(100.0 * covered_m / length, 2) if length > 0 else 0.0,
        "segments": total_seg,
        "coveredSegments": covered_seg,
        "segmentsPct": round(100.0 * covered_seg / total_seg, 2) if total_seg > 0 else 0.0,
        "cells": len(cells),
        "points": pts,
    }


def _empty_stats():
    return {"pointsTotal": 0, "pointsValid": 0, "offRoute": 0, "unknownRoute": 0, "shardsProcessed": 0}


# --------------------------------------------------------------------------- 빌드 본체
def build(root=HERE, routes_ref_path=None, raw_dir=None, state_path=None, tracks_dir=None,
          coverage_path=None, bin_m=BIN_M, max_offset=MAX_OFFSET_M, prune_raw_days=0,
          rebuild=False, now_kst=None, log_fn=print):
    root = os.path.abspath(root)
    routes_ref_path = routes_ref_path or os.path.join(root, "routes_ref.json.gz")
    raw_dir = raw_dir or os.path.join(root, "data", "raw")
    state_path = state_path or os.path.join(root, "state", "build_state.json")
    tracks_dir = tracks_dir or os.path.join(root, "tracks")
    coverage_path = coverage_path or os.path.join(root, "coverage.json")
    now_kst = now_kst or datetime.now(KST)
    now_str = now_kst.strftime("%Y-%m-%d %H:%M:%S KST")

    refs = load_routes_ref(routes_ref_path)
    models = {rid: RouteModel(rid, ref) for rid, ref in refs.items()}

    # 상태 읽기
    state = {"schema": SCHEMA, "ingested": [], "stats": _empty_stats()}
    if not rebuild:
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            state["ingested"] = list(loaded.get("ingested", []))
            st = _empty_stats()
            st.update(loaded.get("stats", {}))
            state["stats"] = st
        except (OSError, ValueError):
            pass
    else:
        if os.path.isdir(tracks_dir):
            for fn in glob.glob(os.path.join(tracks_dir, "*.json")):
                try:
                    os.remove(fn)
                except OSError:
                    pass
    os.makedirs(tracks_dir, exist_ok=True)
    os.makedirs(os.path.dirname(state_path), exist_ok=True)

    ingested = set(state["ingested"])
    shards = list_shards(raw_dir) if os.path.isdir(raw_dir) else []
    pending = [(sid, p) for sid, p, _ in shards if sid not in ingested]

    # 새 샤드 처리: route -> dir -> bin -> [count, sumLat, sumLon, sumAlong]
    acc = {}
    vehicles = {}
    stats = state["stats"]
    for sid, path in pending:
        pts = load_shard(path)
        stats["shardsProcessed"] += 1
        for pt in pts:
            stats["pointsTotal"] += 1
            rid = pt.get("r")
            model = models.get(rid)
            if model is None:
                stats["unknownRoute"] += 1
                continue
            di, along, off = project_point(model, pt, max_offset=max_offset)
            if di is None or along is None or off is None or off > max_offset:
                stats["offRoute"] += 1
                continue
            stats["pointsValid"] += 1
            d = model.dirs[di]
            b = int(along // bin_m)
            rd = acc.setdefault(rid, {}).setdefault(di, {})
            cell = rd.get(b)
            if cell is None:
                rd[b] = [1, float(pt["la"]), float(pt["lo"]), float(along)]
            else:
                cell[0] += 1
                cell[1] += float(pt["la"])
                cell[2] += float(pt["lo"])
                cell[3] += float(along)
            car = (pt.get("c") or "").strip()
            if car:
                vehicles.setdefault(rid, set()).add(car)
        ingested.add(sid)

    # 기존 tracks 와 병합해 쓰기
    touched = sorted(acc.keys())
    for rid in touched:
        model = models[rid]
        tpath = os.path.join(tracks_dir, f"{rid}.json")
        old = None
        if os.path.exists(tpath):
            try:
                with open(tpath, "r", encoding="utf-8") as f:
                    old = json.load(f)
            except (OSError, ValueError):
                old = None
        old_dirs = {}
        old_vehicles = set()
        if old:
            old_vehicles.update(old.get("vehicles", []))
            for od in old.get("directions", []):
                old_dirs[od.get("id")] = od.get("cells", [])

        out_dirs = []
        for di, d in enumerate(model.dirs):
            old_cells = old_dirs.get(d["id"], [])
            merged = {}
            for c in old_cells:
                # 기존 셀 [lat, lon, along, count] → 합산용 [count, sumLat, sumLon, sumAlong]
                try:
                    n = int(c[3])
                    b = int(float(c[2]) // bin_m)
                    merged[b] = [n, float(c[0]) * n, float(c[1]) * n, float(c[2]) * n]
                except (IndexError, TypeError, ValueError):
                    continue
            for b, cell in acc.get(rid, {}).get(di, {}).items():
                cnt, slat, slon, salong = cell
                if b in merged:
                    m = merged[b]
                    m[0] += cnt
                    m[1] += slat
                    m[2] += slon
                    m[3] += salong
                else:
                    merged[b] = [cnt, slat, slon, salong]
            cells = []
            for b in sorted(merged):
                n, slat, slon, salong = merged[b]
                cells.append([round(slat / n, 5), round(slon / n, 5), int(round(salong / n)), n])
            out_dirs.append({
                "id": d["id"],
                "kind": d["kind"],
                "length": int(round(d["length"])),
                "cells": cells,
            })
        all_veh = sorted(old_vehicles | vehicles.get(rid, set()))
        doc = {
            "schema": SCHEMA,
            "id": rid,
            "number": model.number,
            "type": model.type,
            "binM": int(bin_m),
            "updatedAt": now_str,
            "points": sum(int(c[3]) for dd in out_dirs for c in dd["cells"]),
            "vehicles": all_veh,
            "directions": out_dirs,
        }
        tmp = tpath + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        os.replace(tmp, tpath)

    # ---- 커버리지 리포트 (tracks 전체 기준)
    routes_cov = {}
    tot_len = 0.0
    cov_len = 0.0
    tot_seg = 0
    cov_seg = 0
    routes_with_data = 0
    routes_over50 = 0
    routes_over90 = 0
    by_type = {}
    total_cells = 0
    total_points = 0
    total_vehicles = 0
    for rid, model in models.items():
        tpath = os.path.join(tracks_dir, f"{rid}.json")
        tdoc = None
        if os.path.exists(tpath):
            try:
                with open(tpath, "r", encoding="utf-8") as f:
                    tdoc = json.load(f)
            except (OSError, ValueError):
                tdoc = None
        cells_by_dir = {}
        if tdoc:
            for od in tdoc.get("directions", []):
                cells_by_dir[od.get("id")] = od.get("cells", [])
        r_len = 0.0
        r_cov = 0.0
        r_seg = 0
        r_cseg = 0
        r_pts = 0
        dir_summaries = []
        for d in model.dirs:
            cells = cells_by_dir.get(d["id"], [])
            dc = direction_coverage(d, cells, bin_m)
            r_len += dc["lengthM"]
            r_cov += dc["coveredM"]
            r_seg += dc["segments"]
            r_cseg += dc["coveredSegments"]
            r_pts += dc["points"]
            dir_summaries.append({
                "id": d["id"], "kind": d["kind"], "lengthM": dc["lengthM"],
                "coveredM": dc["coveredM"], "coveragePct": dc["coveragePct"],
                "segments": dc["segments"], "coveredSegments": dc["coveredSegments"],
                "segmentsPct": dc["segmentsPct"], "cells": dc["cells"], "points": dc["points"],
            })
        cov_pct = round(100.0 * r_cov / r_len, 2) if r_len > 0 else 0.0
        seg_pct = round(100.0 * r_cseg / r_seg, 2) if r_seg > 0 else 0.0
        veh_n = len(tdoc.get("vehicles", [])) if tdoc else 0
        has_data = r_pts > 0
        if has_data:
            routes_with_data += 1
        if cov_pct >= 50.0:
            routes_over50 += 1
        if cov_pct >= 90.0:
            routes_over90 += 1
        tot_len += r_len
        cov_len += r_cov
        tot_seg += r_seg
        cov_seg += r_cseg
        total_cells += sum(x["cells"] for x in dir_summaries)
        total_points += r_pts
        total_vehicles += veh_n
        routes_cov[rid] = {
            "number": model.number,
            "type": model.type,
            "lengthM": int(round(r_len)),
            "coveredM": int(round(r_cov)),
            "coveragePct": cov_pct,
            "segments": r_seg,
            "coveredSegments": r_cseg,
            "segmentsPct": seg_pct,
            "cells": sum(x["cells"] for x in dir_summaries),
            "points": r_pts,
            "vehicles": veh_n,
            "directions": dir_summaries,
        }
        bt = by_type.setdefault(model.type or "기타", {"routes": 0, "routesWithData": 0,
                                                         "lengthM": 0.0, "coveredM": 0.0})
        bt["routes"] += 1
        if has_data:
            bt["routesWithData"] += 1
        bt["lengthM"] += r_len
        bt["coveredM"] += r_cov

    for t, bt in by_type.items():
        bt["lengthM"] = int(round(bt["lengthM"]))
        bt["coveredM"] = int(round(bt["coveredM"]))
        bt["coveragePct"] = round(100.0 * bt["coveredM"] / bt["lengthM"], 2) if bt["lengthM"] > 0 else 0.0

    raw_days = sorted({day for _, _, day in shards})
    coverage = {
        "schema": SCHEMA,
        "generatedAt": now_str,
        "binM": int(bin_m),
        "routeCount": len(models),
        "routesWithData": routes_with_data,
        "routesCoverage50Pct": routes_over50,
        "routesCoverage90Pct": routes_over90,
        "lengthM": int(round(tot_len)),
        "coveredM": int(round(cov_len)),
        "coveragePct": round(100.0 * cov_len / tot_len, 2) if tot_len > 0 else 0.0,
        "segments": tot_seg,
        "coveredSegments": cov_seg,
        "segmentsCoveragePct": round(100.0 * cov_seg / tot_seg, 2) if tot_seg > 0 else 0.0,
        "points": {
            "storedInTracks": total_points,
            "observedTotal": stats["pointsTotal"],
            "valid": stats["pointsValid"],
            "offRoute": stats["offRoute"],
            "unknownRoute": stats["unknownRoute"],
        },
        "cells": total_cells,
        "vehicles": total_vehicles,
        "rawDays": raw_days,
        "rawShardsOnDisk": len(shards),
        "shardsProcessedTotal": stats["shardsProcessed"],
        "byType": by_type,
        "routes": routes_cov,
    }
    tmp = coverage_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(coverage, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, coverage_path)

    # ---- 오래된 원시 샤드 정리(이미 tracks 에 반영됨)
    pruned = []
    if prune_raw_days and prune_raw_days > 0 and os.path.isdir(raw_dir):
        cutoff = (now_kst.date() - timedelta(days=int(prune_raw_days)))
        for day in sorted({d for _, _, d in shards}):
            try:
                day_date = datetime.strptime(day, "%Y-%m-%d").date()
            except ValueError:
                continue
            if day_date < cutoff:
                shutil.rmtree(os.path.join(raw_dir, day), ignore_errors=True)
                pruned.append(day)

    # ingested 는 현재 디스크에 남아 있는 샤드만 유지(지운 샤드 id 제거)
    remaining_sids = {sid for sid, _, _ in list_shards(raw_dir)} if os.path.isdir(raw_dir) else set()
    state = {
        "schema": SCHEMA,
        "updatedAt": now_str,
        "ingested": sorted(sid for sid in ingested if sid in remaining_sids),
        "stats": stats,
    }
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, state_path)

    summary = {
        "generatedAt": now_str,
        "newShards": len(pending),
        "routesUpdated": len(touched),
        "routesWithData": routes_with_data,
        "routeCount": len(models),
        "coveragePct": coverage["coveragePct"],
        "segmentsCoveragePct": coverage["segmentsCoveragePct"],
        "pointsValid": stats["pointsValid"],
        "pointsOffRoute": stats["offRoute"],
        "prunedDays": pruned,
        "coveragePath": coverage_path,
    }
    log_fn(f"트랙 빌드 완료 — 새 샤드 {len(pending)}개, 갱신 노선 {len(touched)}개,"
           f" 데이터 있는 노선 {routes_with_data}/{len(models)},"
           f" 길이 커버리지 {coverage['coveragePct']}%, 구간 커버리지 {coverage['segmentsCoveragePct']}%,"
           f" 유효점 {stats['pointsValid']:,} (이탈 {stats['offRoute']:,})"
           + (f", 정리한 날짜 {', '.join(pruned)}" if pruned else ""))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="실제 버스 GPS 점 → 실측 궤적·커버리지 리포트")
    ap.add_argument("--root", default=HERE)
    ap.add_argument("--routes-ref", default=None, help="기본 <root>/routes_ref.json.gz")
    ap.add_argument("--raw-dir", default=None, help="기본 <root>/data/raw")
    ap.add_argument("--state", default=None, help="기본 <root>/state/build_state.json")
    ap.add_argument("--tracks-dir", default=None, help="기본 <root>/tracks")
    ap.add_argument("--coverage", default=None, help="기본 <root>/coverage.json")
    ap.add_argument("--bin-m", type=float, default=BIN_M)
    ap.add_argument("--max-offset", type=float, default=MAX_OFFSET_M)
    ap.add_argument("--prune-raw-days", type=int, default=14, help="이 일수보다 오래된 원시 샤드 삭제(0=안 함)")
    ap.add_argument("--rebuild", action="store_true", help="tracks 를 비우고 원시 샤드 전체에서 다시 계산")
    args = ap.parse_args(argv)

    build(root=args.root, routes_ref_path=args.routes_ref, raw_dir=args.raw_dir,
          state_path=args.state, tracks_dir=args.tracks_dir, coverage_path=args.coverage,
          bin_m=args.bin_m, max_offset=args.max_offset, prune_raw_days=args.prune_raw_days,
          rebuild=args.rebuild)
    return 0


if __name__ == "__main__":
    sys.exit(main())
