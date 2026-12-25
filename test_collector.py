#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bus-gps-collector 단위 테스트 (네트워크 없음 · 실데이터 호출 0건)
  python3 -m unittest test_collector.py -v
"""
import contextlib
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import collect_gps as C  # noqa: E402
import build_real_tracks as B  # noqa: E402

KST = timezone(timedelta(hours=9))


# --------------------------------------------------------------------------- 도우미
def make_xml(items, code="00", msg="NORMAL SERVICE"):
    parts = ['<?xml version="1.0" encoding="utf-8"?>', "<response><header>",
             f"<resultCode>{code}</resultCode><resultMsg>{msg}</resultMsg>",
             "</header><body><items>"]
    for it in items:
        parts.append("<item>")
        for k, v in it.items():
            if v is not None:
                parts.append(f"<{k}>{v}</{k}>")
        parts.append("</item>")
    parts.append("</items></body></response>")
    return "".join(parts)


def xml_root(items, code="00", msg="NORMAL SERVICE"):
    return ET.fromstring(make_xml(items, code, msg))


class FakeResp:
    def __init__(self, body_text):
        self._b = body_text.encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


VALID_ITEM = {
    "bstopidx": "32", "bstopnm": "원자력의학원", "nodeid": "500290000", "lineno": "1001",
    "direction": "1", "gpsym": "214325", "carno": "71자2808",
    "lat": "35.2051232", "lin": "129.2242176", "nodekn": "0", "avgym": "43",
    "rpoint": "0", "lowplate": "1",
}

ROUTE_ID_1001 = "5201001000"
ROUTE_ID_100 = "5200100000"
ROUTE_ID_10 = "5200010000"


# --------------------------------------------------------------------------- 파싱
class ParseTest(unittest.TestCase):
    def test_parse_fields_and_coord_filter(self):
        root = xml_root([
            {"bstopidx": "1", "bstopnm": "정류장만", "nodeid": "1", "rpoint": "0"},   # GPS 없음 → 제외
            VALID_ITEM,
            dict(VALID_ITEM, carno="70아0001", lat="36.5000000", lin="129.1"),       # 부산 범위 밖 → 제외
            dict(VALID_ITEM, carno="70아0002", lat="35.10", lin="128.10"),           # 경도 범위 밖 → 제외
            dict(VALID_ITEM, carno="70아0003", lat="abc", lin="129.1"),              # 숫자 아님 → 제외
            dict(VALID_ITEM, carno="70아0004", direction="2", lat="35.1101234", lin="128.9654321",
                 lowplate="0", bstopidx="46", gpsym="214650"),
        ])
        pts, st = C.parse_bus_points(root, ROUTE_ID_1001, 1798116421)
        self.assertEqual(st["items"], 6)
        self.assertEqual(st["withPos"], 5)
        self.assertEqual(st["invalidCoord"], 3)
        self.assertEqual(len(pts), 2)

        p = pts[0]
        self.assertEqual(p["r"], ROUTE_ID_1001)
        self.assertEqual(p["c"], "71자2808")
        self.assertEqual(p["d"], 1)
        self.assertEqual(p["la"], 35.20512)
        self.assertEqual(p["lo"], 129.22422)      # API 필드명은 lin(경도)
        self.assertEqual(p["i"], 32)
        self.assertEqual(p["g"], 214325)
        self.assertEqual(p["l"], 1)
        self.assertEqual(p["t"], 1798116421)

        self.assertEqual(pts[1]["d"], 2)
        self.assertEqual(pts[1]["i"], 46)
        self.assertEqual(pts[1]["l"], 0)

    def test_parse_dedupes_same_car_keeps_latest_gps(self):
        root = xml_root([
            dict(VALID_ITEM, gpsym="100000", lat="35.10000"),
            dict(VALID_ITEM, gpsym="100500", lat="35.20000"),
            dict(VALID_ITEM, carno="70아9999", gpsym="100400"),
        ])
        pts, st = C.parse_bus_points(root, ROUTE_ID_1001, 100)
        self.assertEqual(len(pts), 2)
        self.assertEqual(st["duplicates"], 1)
        byc = {p["c"]: p for p in pts}
        self.assertEqual(byc["71자2808"]["g"], 100500)
        self.assertEqual(byc["71자2808"]["la"], 35.2)

    def test_parse_empty(self):
        pts, st = C.parse_bus_points(xml_root([]), ROUTE_ID_1001, 1)
        self.assertEqual(pts, [])
        self.assertEqual(st["items"], 0)


# --------------------------------------------------------------------------- 시크릿 보호
class SecurityTest(unittest.TestCase):
    KEY = "AbC%2FdEf+GhI123%3D%3D"

    def test_mask_text(self):
        import urllib.parse
        enc = urllib.parse.quote(self.KEY, safe="")
        s = f"https://apis.data.go.kr/x?serviceKey={enc}&lineid=1 key={self.KEY}"
        m = C.mask_text(s, self.KEY)
        self.assertNotIn(self.KEY, m)
        self.assertNotIn(enc, m)
        self.assertNotIn("GhI123", m)
        self.assertIn("serviceKey=***", m)

    def test_log_hides_key(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            C.log(f"실패: serviceKey={self.KEY}&lineid=5200010000 ({self.KEY})", self.KEY)
        out = buf.getvalue()
        self.assertNotIn(self.KEY, out)
        self.assertNotIn("GhI123", out)
        self.assertIn("serviceKey=***", out)

    def test_network_error_retries_and_masks_key(self):
        calls = {"n": 0, "reserved": 0}

        def fake_urlopen(req, timeout=30):
            calls["n"] += 1
            # urllib 예외는 요청 URL(키 포함)을 담고 온다
            raise urllib.error.URLError(f"<urlopen error timed out: {req.full_url}>")

        def reserve():
            calls["reserved"] += 1
            return True

        with self.assertRaises(C.ApiError) as cm:
            C.fetch_route_xml(self.KEY, ROUTE_ID_10, reserve, retries=2,
                              sleep_fn=lambda s: None, urlopen_fn=fake_urlopen,
                              secret_for_log=self.KEY)
        msg = str(cm.exception)
        self.assertNotIn(self.KEY, msg)
        self.assertNotIn("GhI123", msg)
        self.assertIn("serviceKey=***", msg)
        self.assertEqual(calls["n"], 3)        # 1회 + 재시도 2회
        self.assertEqual(calls["reserved"], 3)  # 시도마다 한도 1건 예약

    def test_api_error_code_no_retry_and_masks(self):
        calls = {"n": 0}

        def fake_urlopen(req, timeout=30):
            calls["n"] += 1
            return FakeResp(make_xml([], code="99", msg=f"SERVICE ERROR {self.KEY}"))

        with self.assertRaises(C.ApiError) as cm:
            C.fetch_route_xml(self.KEY, ROUTE_ID_10, lambda: True, retries=2,
                              sleep_fn=lambda s: None, urlopen_fn=fake_urlopen,
                              secret_for_log=self.KEY)
        self.assertEqual(calls["n"], 1)  # 의미상 오류는 재시도하지 않음(한도 절약)
        self.assertNotIn(self.KEY, str(cm.exception))
        self.assertIn("resultCode=99", str(cm.exception))

    def test_success_and_key_not_in_root(self):
        seen = {}

        def fake_urlopen(req, timeout=30):
            seen["url"] = req.full_url
            return FakeResp(make_xml([VALID_ITEM]))

        root = C.fetch_route_xml(self.KEY, ROUTE_ID_1001, lambda: True,
                                 sleep_fn=lambda s: None, urlopen_fn=fake_urlopen,
                                 secret_for_log=self.KEY)
        self.assertEqual(root.findtext(".//header/resultCode"), "00")
        self.assertIn("lineid=" + ROUTE_ID_1001, seen["url"])


# --------------------------------------------------------------------------- 호출 한도
class QuotaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reserve_cap_and_persist(self):
        q = C.Quota(self.tmp, limit=2, today="2026-12-24")
        self.assertTrue(q.reserve())
        self.assertTrue(q.reserve())
        self.assertFalse(q.can_call())
        self.assertFalse(q.reserve())
        self.assertEqual(q.used, 2)
        with open(os.path.join(self.tmp, "quota.json"), encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(doc["date"], "2026-12-24")
        self.assertEqual(doc["used"], 2)
        self.assertEqual(doc["remaining"], 0)
        # 다시 읽어도 같은 카운터
        q2 = C.Quota(self.tmp, limit=2, today="2026-12-24")
        self.assertEqual(q2.used, 2)
        self.assertFalse(q2.can_call())

    def test_resets_next_day(self):
        q = C.Quota(self.tmp, limit=5, today="2026-12-24")
        for _ in range(4):
            q.reserve()
        q2 = C.Quota(self.tmp, limit=5, today="2026-12-25")
        self.assertEqual(q2.used, 0)
        self.assertTrue(q2.can_call())

    def test_default_cap_is_9500(self):
        self.assertEqual(C.DEFAULT_CAP, 9500)


# --------------------------------------------------------------------------- 수집 루프
class CollectLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="collect-test-")
        self.out = os.path.join(self.tmp, "data", "raw")
        self.state = os.path.join(self.tmp, "state")
        self.now = datetime(2026, 12, 24, 6, 0, 5, tzinfo=KST)
        self.routes = [{"id": f"R{i}", "number": str(i), "type": "일반"} for i in range(1, 6)]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_fetch_ok(self, key, rid, reserve):
        if not reserve():
            raise C.QuotaExceeded()
        return xml_root([dict(VALID_ITEM, carno=f"CAR-{rid}", lineno=rid)])

    def test_stops_at_quota_cap(self):
        q = C.Quota(self.state, limit=2, today="2026-12-24")
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None)
        self.assertEqual(s["routesOk"], 2)
        self.assertEqual(s["routesFailed"], 0)
        self.assertEqual(s["points"], 2)
        self.assertTrue(s["stoppedByQuota"])
        self.assertEqual(q.used, 2)
        self.assertEqual(s["quota"]["used"], 2)

    def test_quota_exhausted_before_start(self):
        q = C.Quota(self.state, limit=1, today="2026-12-24")
        q.reserve()
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None)
        self.assertEqual(s["routesOk"], 0)
        self.assertEqual(s["points"], 0)
        self.assertTrue(s["stoppedByQuota"])
        self.assertIsNone(s["shard"])

    def test_route_failure_does_not_stop_others(self):
        def fetch(key, rid, reserve):
            if not reserve():
                raise C.QuotaExceeded()
            if rid == "R2":
                raise C.ApiError("resultCode=99 resultMsg=ERROR")
            if rid == "R4":
                raise C.ApiError("네트워크 오류")
            return xml_root([VALID_ITEM])

        q = C.Quota(self.state, limit=100, today="2026-12-24")
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=fetch, log_fn=lambda m: None)
        self.assertEqual(s["routesOk"], 3)
        self.assertEqual(s["routesFailed"], 2)
        self.assertEqual([f["id"] for f in s["failed"]], ["R2", "R4"])
        self.assertEqual(s["points"], 3)

    def test_shard_gzip_jsonl_append_same_minute(self):
        q = C.Quota(self.state, limit=100, today="2026-12-24")
        C.collect_routes(self.routes[:2], "k", q, self.out, self.now, sleep_s=0,
                         fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None)
        C.collect_routes(self.routes[:1], "k", q, self.out, self.now, sleep_s=0,
                         fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None)
        shard = os.path.join(self.out, "2026-12-24", "0600.jsonl.gz")
        self.assertTrue(os.path.exists(shard))
        with gzip.open(shard, "rt", encoding="utf-8") as f:
            lines = [json.loads(x) for x in f if x.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual({p["r"] for p in lines}, {"R1", "R2"})
        # 같은 날 다른 분 → 새 파일
        C.collect_routes(self.routes[:1], "k", q, self.out,
                         self.now + timedelta(minutes=30), sleep_s=0,
                         fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None)
        self.assertTrue(os.path.exists(os.path.join(self.out, "2026-12-24", "0630.jsonl.gz")))

    def test_parallel_workers_respects_quota(self):
        q = C.Quota(self.state, limit=3, today="2026-12-24")
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=self._fake_fetch_ok, log_fn=lambda m: None, workers=3)
        self.assertEqual(s["routesOk"], 3)
        self.assertEqual(s["points"], 3)
        self.assertEqual(q.used, 3)
        self.assertTrue(s["stoppedByQuota"])

    def test_select_routes_by_number_and_id(self):
        manifest = C.load_manifest(os.path.join(HERE, "manifest.json"))
        self.assertEqual(len(manifest), 291)
        picked, unknown = C.select_routes(manifest, "1001,100,10")
        self.assertEqual(unknown, [])
        self.assertEqual([p["id"] for p in picked], [ROUTE_ID_1001, ROUTE_ID_100, ROUTE_ID_10])
        picked2, unknown2 = C.select_routes(manifest, f"{ROUTE_ID_10},없는번호")
        self.assertEqual([p["id"] for p in picked2], [ROUTE_ID_10])
        self.assertEqual(unknown2, ["없는번호"])


# --------------------------------------------------------------------------- 타임아웃·소프트 마감
class FetchDefaultsTest(unittest.TestCase):
    def test_fetch_defaults_are_short(self):
        import inspect
        sig = inspect.signature(C.fetch_route_xml)
        self.assertEqual(sig.parameters["timeout"].default, 12)
        self.assertEqual(sig.parameters["retries"].default, 1)
        self.assertEqual(sig.parameters["backoff"].default, 1.0)
        self.assertEqual(C.DEFAULT_MAX_ELAPSED_S, 1140)

    def test_default_retries_at_most_two_attempts_with_timeout_12(self):
        calls = {"n": 0, "timeout": None}

        def fake_urlopen(req, timeout=30):
            calls["n"] += 1
            calls["timeout"] = timeout
            raise urllib.error.URLError("<urlopen error timed out>")

        with self.assertRaises(C.ApiError):
            C.fetch_route_xml("k", ROUTE_ID_10, lambda: True,
                              sleep_fn=lambda s: None, urlopen_fn=fake_urlopen)
        self.assertEqual(calls["n"], 2)        # 1회 + 재시도 1회
        self.assertEqual(calls["timeout"], 12)


class DeadlineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="deadline-test-")
        self.out = os.path.join(self.tmp, "data", "raw")
        self.state = os.path.join(self.tmp, "state")
        self.now = datetime(2026, 12, 24, 6, 0, 5, tzinfo=KST)
        self.routes = [{"id": f"R{i}", "number": str(i), "type": "일반"} for i in range(1, 8)]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read_shard(self):
        shard = os.path.join(self.out, "2026-12-24", "0600.jsonl.gz")
        with gzip.open(shard, "rt", encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def test_deadline_sequential_saves_collected_and_skips_rest(self):
        clock = {"t": 1000.0}

        def fetch(key, rid, reserve):
            if not reserve():
                raise C.QuotaExceeded()
            clock["t"] += 4.0
            return xml_root([dict(VALID_ITEM, carno=f"CAR-{rid}", lineno=rid)])

        q = C.Quota(self.state, limit=100, today="2026-12-24")
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=fetch, log_fn=lambda m: None,
                             max_elapsed_s=10, clock_fn=lambda: clock["t"])
        self.assertTrue(s["stoppedDeadline"])
        self.assertFalse(s["stoppedByQuota"])
        self.assertEqual(s["routesOk"], 3)
        self.assertEqual(s["routesSkipped"], 4)
        self.assertEqual(s["points"], 3)
        self.assertIsNotNone(s["shard"])
        lines = self._read_shard()
        self.assertEqual(len(lines), 3)
        self.assertEqual({p["r"] for p in lines}, {"R1", "R2", "R3"})

    def test_deadline_parallel_saves_finished_and_cancels_pending(self):
        import threading
        clock = {"t": 2000.0}
        release = threading.Event()

        def fetch(key, rid, reserve):
            if not reserve():
                raise C.QuotaExceeded()
            if rid == "R1":
                clock["t"] += 60.0   # 마감(30초)을 넘김
                return xml_root([dict(VALID_ITEM, carno="CAR-R1", lineno=rid)])
            release.wait(3)          # 실행 중 스레드처럼 붙잡아 둠
            return xml_root([dict(VALID_ITEM, carno=f"CAR-{rid}", lineno=rid)])

        q = C.Quota(self.state, limit=100, today="2026-12-24")
        try:
            s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                                 fetch_fn=fetch, log_fn=lambda m: None, workers=2,
                                 max_elapsed_s=30, clock_fn=lambda: clock["t"])
        finally:
            release.set()
        self.assertTrue(s["stoppedDeadline"])
        self.assertFalse(s["stoppedByQuota"])
        self.assertEqual(s["routesOk"], 1)
        self.assertEqual(s["points"], 1)
        self.assertEqual(s["routesSkipped"], 6)
        self.assertIsNotNone(s["shard"])
        self.assertEqual([p["r"] for p in self._read_shard()], ["R1"])

    def test_deadline_zero_means_disabled(self):
        def fetch(key, rid, reserve):
            if not reserve():
                raise C.QuotaExceeded()
            return xml_root([dict(VALID_ITEM, carno=f"CAR-{rid}", lineno=rid)])

        q = C.Quota(self.state, limit=100, today="2026-12-24")
        s = C.collect_routes(self.routes, "k", q, self.out, self.now, sleep_s=0,
                             fetch_fn=fetch, log_fn=lambda m: None, max_elapsed_s=None)
        self.assertFalse(s["stoppedDeadline"])
        self.assertEqual(s["routesOk"], 7)
        self.assertEqual(s["routesSkipped"], 0)


# --------------------------------------------------------------------------- 궤적·커버리지 빌드
def _straight_ref():
    """합성 노선 R1: 상행(path 35.000→35.009, 129.000) / 하행(path 35.009→35.000, 129.001)."""
    up_len = B.hav(35.0, 129.0, 35.009, 129.0)
    dn_len = B.hav(35.009, 129.001, 35.0, 129.001)
    up = {
        "id": "R1-up", "kind": "정방향(상행)", "length": int(round(up_len)),
        "path": [[35.0, 129.0], [35.009, 129.0]],
        "stops": [
            ["A", 35.0, 129.0, "1", "N1", 0],
            ["B", 35.004, 129.0, "2", "N2", int(round(B.hav(35.0, 129.0, 35.004, 129.0)))],
            ["C", 35.009, 129.0, "3", "N3", int(round(up_len))],
        ],
    }
    dn = {
        "id": "R1-down", "kind": "반대방향(하행)", "length": int(round(dn_len)),
        "path": [[35.009, 129.001], [35.0, 129.001]],
        "stops": [
            ["D", 35.009, 129.001, "4", "N4", 0],
            ["E", 35.005, 129.001, "5", "N5", int(round(B.hav(35.009, 129.001, 35.005, 129.001)))],
            ["F", 35.0, 129.001, "6", "N6", int(round(dn_len))],
        ],
    }
    return {
        "R1": {"number": "1", "type": "일반", "directions": [up, dn]},
        "R2": {"number": "2", "type": "마을", "directions": [dict(up, id="R2-up")]},
    }


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="build-test-")
        self.raw = os.path.join(self.tmp, "data", "raw")
        self.tracks = os.path.join(self.tmp, "tracks")
        self.state = os.path.join(self.tmp, "state", "build_state.json")
        self.cov = os.path.join(self.tmp, "coverage.json")
        self.ref = os.path.join(self.tmp, "routes_ref.json.gz")
        with gzip.open(self.ref, "wt", encoding="utf-8") as f:
            json.dump({"schema": 1, "routes": _straight_ref()}, f)
        self.now = datetime(2026, 12, 24, 20, 30, tzinfo=KST)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_shard(self, day, hhmm, pts):
        d = os.path.join(self.raw, day)
        os.makedirs(d, exist_ok=True)
        with gzip.open(os.path.join(d, f"{hhmm}.jsonl.gz"), "wt", encoding="utf-8") as f:
            for p in pts:
                f.write(json.dumps(p, ensure_ascii=False) + "\n")

    def _pt(self, rid="R1", car="C1", d=1, la=35.002, lo=129.0, i=1, t=100, g=100000, l=0):
        return {"t": t, "r": rid, "c": car, "d": d, "la": round(la, 5), "lo": round(lo, 5),
                "i": i, "g": g, "l": l}

    def _build(self, **kw):
        return B.build(root=self.tmp, routes_ref_path=self.ref, raw_dir=self.raw,
                       state_path=self.state, tracks_dir=self.tracks, coverage_path=self.cov,
                       now_kst=kw.pop("now_kst", self.now), log_fn=lambda m: None, **kw)

    def test_projection_and_direction(self):
        models = {"R1": B.RouteModel("R1", _straight_ref()["R1"])}
        m = models["R1"]
        # 상행: i=1(<= 상행 정류장 3개) → dir 0. lat 35.002 → along ≈ 222m
        di, along, off = B.project_point(m, self._pt(la=35.002, i=1))
        self.assertEqual(di, 0)
        self.assertAlmostEqual(along, B.hav(35.0, 129.0, 35.002, 129.0), delta=5)
        self.assertLess(off, 2.0)
        # 하행: i=4(> 3) → dir 1. lon 129.001, lat 35.005 → along ≈ 444m
        di, along, off = B.project_point(m, self._pt(la=35.005, lo=129.001, i=4, d=2))
        self.assertEqual(di, 1)
        self.assertAlmostEqual(along, B.hav(35.009, 129.001, 35.005, 129.001), delta=5)
        self.assertLess(off, 2.0)
        # 반대 차선(경도 129.001)인데 상행 index 라고 하면 상행 차선에서 ~90m 이탈
        di, along, off = B.project_point(m, self._pt(la=35.005, lo=129.001, i=1), max_offset=100)
        self.assertEqual(di, 0)
        self.assertGreater(off, 50)

    def test_window_fallback_accepts_stop_anchor_mismatch(self):
        m = B.RouteModel("R1", _straight_ref()["R1"])
        # i=1 (B 정류장 기준 창은 along ~0..850m) 이지만 실제 점은 along ~889m 지점 → 전체 경로 재검색으로 유효
        di, along, off = B.project_point(m, self._pt(la=35.008, lo=129.0, i=1), max_offset=100)
        self.assertEqual(di, 0)
        self.assertLess(off, 2.0)
        self.assertAlmostEqual(along, B.hav(35.0, 129.0, 35.008, 129.0), delta=5)

    def test_build_creates_tracks_and_coverage(self):
        pts = [
            self._pt(la=35.002, i=1),                             # 상행 +222m
            self._pt(car="C2", la=35.006, i=2),                   # 상행 +667m
            self._pt(car="C3", d=2, la=35.005, lo=129.001, i=4),  # 하행 +444m
            self._pt(car="C4", la=35.004, lo=129.05, i=1),        # 이탈(수 km) → 버림
        ]
        self._write_shard("2026-12-24", "0600", pts)
        s = self._build(prune_raw_days=0)
        self.assertEqual(s["newShards"], 1)
        self.assertEqual(s["routesUpdated"], 1)
        self.assertEqual(s["pointsValid"], 3)
        self.assertEqual(s["pointsOffRoute"], 1)

        with open(os.path.join(self.tracks, "R1.json"), encoding="utf-8") as f:
            t = json.load(f)
        self.assertEqual(t["points"], 3)
        self.assertEqual(sorted(t["vehicles"]), ["C1", "C2", "C3"])
        up_cells = t["directions"][0]["cells"]
        dn_cells = t["directions"][1]["cells"]
        self.assertEqual(len(up_cells), 2)
        self.assertEqual(len(dn_cells), 1)
        self.assertEqual(up_cells[0][2] // 100, 2)   # bin 2
        self.assertEqual(up_cells[1][2] // 100, 6)   # bin 6
        self.assertEqual(dn_cells[0][2] // 100, 4)   # bin 4
        self.assertAlmostEqual(up_cells[0][0], 35.002, places=4)
        self.assertAlmostEqual(dn_cells[0][1], 129.001, places=4)

        with open(self.cov, encoding="utf-8") as f:
            c = json.load(f)
        self.assertEqual(c["routeCount"], 2)
        self.assertEqual(c["routesWithData"], 1)
        self.assertEqual(c["points"]["valid"], 3)
        self.assertEqual(c["points"]["offRoute"], 1)
        r1 = c["routes"]["R1"]
        self.assertEqual(r1["points"], 3)
        up_len = B.hav(35.0, 129.0, 35.009, 129.0)
        dn_len = B.hav(35.009, 129.001, 35.0, 129.001)
        self.assertAlmostEqual(r1["lengthM"], int(round(up_len + dn_len)), delta=2)
        # 상행 2칸(200m) + 하행 1칸(100m) ≈ 300m 커버
        self.assertAlmostEqual(r1["coveredM"], 300, delta=2)
        self.assertAlmostEqual(r1["coveragePct"], round(100 * 300 / (up_len + dn_len), 2), delta=0.1)
        # 상행 구간 2개(A-B, B-C) 중 2개, 하행 구간 2개 중 1개 → 3/4
        self.assertEqual(r1["segments"], 4)
        self.assertEqual(r1["coveredSegments"], 3)
        self.assertEqual(c["routes"]["R2"]["points"], 0)
        self.assertIn("일반", c["byType"])
        self.assertAlmostEqual(c["byType"]["일반"]["coveragePct"], r1["coveragePct"], delta=0.01)

    def test_incremental_merge_no_double_count(self):
        self._write_shard("2026-12-24", "0600", [self._pt(la=35.002, i=1)])
        self._build(prune_raw_days=0)
        s2 = self._build(prune_raw_days=0)          # 같은 샤드 재빌드 → 중복 반영 없음
        self.assertEqual(s2["newShards"], 0)
        self.assertEqual(s2["pointsValid"], 1)
        with open(os.path.join(self.tracks, "R1.json"), encoding="utf-8") as f:
            t = json.load(f)
        self.assertEqual(t["points"], 1)
        self.assertEqual(t["directions"][0]["cells"][0][3], 1)

        # 새 샤드 추가 → 같은 bin 이면 관측수 가중평균으로 합쳐진다
        self._write_shard("2026-12-24", "0630", [
            self._pt(car="C9", la=35.0023, i=1, t=200),
            self._pt(car="C9", la=35.003, i=1, t=300),
        ])
        s3 = self._build(prune_raw_days=0)
        self.assertEqual(s3["newShards"], 1)
        self.assertEqual(s3["pointsValid"], 3)
        with open(os.path.join(self.tracks, "R1.json"), encoding="utf-8") as f:
            t = json.load(f)
        up_cells = t["directions"][0]["cells"]
        self.assertEqual(len(up_cells), 2)
        c0 = up_cells[0]
        self.assertEqual(c0[3], 2)                        # bin2 에 2개(C1 + C9)
        self.assertAlmostEqual(c0[0], round((35.002 + 35.0023) / 2, 5), places=5)
        self.assertEqual(t["points"], 3)

    def test_prune_old_raw_keeps_tracks_and_stats(self):
        self._write_shard("2026-12-20", "0600", [self._pt(la=35.002, i=1)])
        self._write_shard("2026-12-24", "0600", [self._pt(car="C2", la=35.006, i=2)])
        s = self._build(prune_raw_days=3, now_kst=datetime(2026, 12, 24, 21, 0, tzinfo=KST))
        self.assertEqual(s["prunedDays"], ["2026-12-20"])
        self.assertFalse(os.path.exists(os.path.join(self.raw, "2026-12-20")))
        self.assertTrue(os.path.exists(os.path.join(self.raw, "2026-12-24")))
        with open(self.state, encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["ingested"], ["2026-12-24/0600"])
        self.assertEqual(st["stats"]["pointsValid"], 2)
        with open(os.path.join(self.tracks, "R1.json"), encoding="utf-8") as f:
            t = json.load(f)
        self.assertEqual(t["points"], 2)           # 오래된 원시 샤드가 지워져도 궤적은 남는다
        self.assertEqual(len(t["directions"][0]["cells"]), 2)

    def test_rebuild_recomputes_from_raw(self):
        self._write_shard("2026-12-24", "0600", [self._pt(la=35.002, i=1)])
        self._build(prune_raw_days=0)
        with open(os.path.join(self.tracks, "R1.json"), "w", encoding="utf-8") as f:
            f.write('{"bogus": true}')
        s = self._build(prune_raw_days=0, rebuild=True)
        self.assertEqual(s["newShards"], 1)
        with open(os.path.join(self.tracks, "R1.json"), encoding="utf-8") as f:
            t = json.load(f)
        self.assertEqual(t["points"], 1)

    def test_unknown_route_point_counted(self):
        self._write_shard("2026-12-24", "0600", [self._pt(rid="NOPE", la=35.002, i=1)])
        s = self._build(prune_raw_days=0)
        self.assertEqual(s["pointsValid"], 0)
        with open(self.cov, encoding="utf-8") as f:
            c = json.load(f)
        self.assertEqual(c["points"]["unknownRoute"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
