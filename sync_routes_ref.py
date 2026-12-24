#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
노선 기준 데이터(정류장 순서·경로선) 스냅샷 동기화
=====================================================
`work/busan-bus-navi/data/`(읽기 전용!)의 291개 노선 JSON과 manifest에서
이 수집기 저장소가 혼자서도 궤적을 만들 수 있도록 최소 기준 데이터를 뽑아 쓴다.

출력(이 폴더 안):
  - manifest.json      : 노선 id·번호·유형·기점/종점 목록 (291개)
  - routes_ref.json.gz : 노선별 방향(상/하행) 경로선(path) + 정류장(stops, along 포함)

사용법:
  python3 sync_routes_ref.py [--source ../busan-bus-navi/data]
"""
import argparse
import gzip
import json
import os
import sys
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))


def sync(source_dir, out_dir):
    manifest_src = os.path.join(source_dir, "manifest.json")
    with open(manifest_src, "r", encoding="utf-8") as f:
        src = json.load(f)

    routes_meta = []
    routes_ref = {}
    missing = []
    for r in src.get("routes", []):
        rid = r["id"]
        meta = {
            "id": rid,
            "number": r.get("number", ""),
            "type": r.get("type", ""),
            "start": r.get("startPoint", ""),
            "end": r.get("endPoint", ""),
        }
        routes_meta.append(meta)

        path = os.path.join(source_dir, r.get("file") or f"routes/{rid}.json")
        if not os.path.exists(path):
            missing.append(rid)
            continue
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        dirs = []
        for d in doc.get("directions", []):
            dirs.append({
                "id": d.get("id"),
                "kind": d.get("kind"),
                "length": d.get("length"),
                "path": d.get("path", []),
                "stops": d.get("stops", []),
            })
        routes_ref[rid] = {
            "number": doc.get("number", meta["number"]),
            "type": doc.get("type", meta["type"]),
            "directions": dirs,
        }

    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    manifest = {
        "schema": 1,
        "source": "busan-bus-navi/data/manifest.json 스냅샷 (읽기 전용 복사)",
        "dataDate": src.get("dataDate", ""),
        "generatedAt": now,
        "routeCount": len(routes_meta),
        "routes": routes_meta,
    }
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")

    ref_doc = {"schema": 1, "generatedAt": now, "routeCount": len(routes_ref), "routes": routes_ref}
    ref_bytes = json.dumps(ref_doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(os.path.join(out_dir, "routes_ref.json.gz"), "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(ref_bytes)

    print(f"manifest.json — 노선 {len(routes_meta)}개")
    print(f"routes_ref.json.gz — 노선 {len(routes_ref)}개, 원본 {len(ref_bytes):,}B → 압축 {os.path.getsize(os.path.join(out_dir, 'routes_ref.json.gz')):,}B")
    if missing:
        print("누락 노선:", ", ".join(missing))
    return 0


def main():
    ap = argparse.ArgumentParser(description="노선 기준 데이터 스냅샷 동기화")
    ap.add_argument("--source", default=os.path.join(HERE, "..", "busan-bus-navi", "data"),
                    help="busan-bus-navi/data 경로 (읽기 전용)")
    ap.add_argument("--out", default=HERE)
    args = ap.parse_args()
    return sync(args.source, args.out)


if __name__ == "__main__":
    sys.exit(main())
