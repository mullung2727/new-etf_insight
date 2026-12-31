"""toss_order_core.py 단위 테스트 (가짜 api·시계·임시 폴더만, 네트워크·실제 알림·실제 파일 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_toss_order_core
"""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from requests.exceptions import ConnectTimeout

from scripts import market_session
from scripts import toss_order_core as mm
from scripts.toss_order_core import Mirror, Placed, TossApi

E = "20261230"
KST = market_session.KST


def _ts(E, hms):
    return market_session.at(E, hms).timestamp()


class FakeClock:
    def __init__(self, t):
        self._t = t

    def now(self):
        return datetime.fromtimestamp(self._t, tz=KST)

    def time(self):
        return self._t

    def set(self, t):
        self._t = t


def _o(oid, fq=0, px=None, status="OPEN", fee=0, tax=0):
    return {"orderId": oid, "status": status,
            "execution": {"filledQuantity": str(fq),
                          "averageFilledPrice": str(px) if px is not None else None,
                          "commission": str(fee), "tax": str(tax),
                          "filledAt": "2026-12-30T09:05:00+09:00" if fq else None}}


class FakeApi:
    def __init__(self):
        self.orders = {}
        self.calls = []
        self.place_script = []  # (kind, oid, code, ms) — 비면 ok 자동
        self.find_script = []   # (ok, order|None) — 비면 (True, None)
        self.fail_order = set()
        self.last_call = 0.0
        self._n = 0

    def place(self, symbol, side, price, cid):
        self.calls.append(("place", symbol, side, price, cid))
        if self.place_script:
            kind, oid, code, ms = self.place_script.pop(0)
        else:
            self._n += 1
            kind, oid, code, ms = "ok", f"O{self._n}", "", 12
        if kind == "ok":
            self.orders[oid] = _o(oid)
        return Placed(kind, oid if kind == "ok" else "", code, ms)

    def order(self, oid):
        self.calls.append(("order", oid))
        if oid in self.fail_order:
            return None
        return self.orders.get(oid)

    def cancel(self, oid):
        self.calls.append(("cancel", oid))
        return True

    def find(self, symbol, side, since, known, price, until_epoch=None):
        self.calls.append(("find", symbol, side, since, set(known), price,
                           until_epoch))
        if self.find_script:
            return self.find_script.pop(0)
        return True, None

    def holdings(self):
        return set()

    def buying_power(self):
        return 0

    def ping(self):
        pass

    def connect(self):
        pass

    def places(self):
        return [c for c in self.calls if c[0] == "place"]


def _sig(t="123456", src="A", limit=9000, close_D=10000.0, rng20=0.07,
         hold_s=1, ts=None, E=E):
    return {"E": E, "t": t, "limit": limit, "src": src, "close_D": close_D,
            "rng20": rng20, "hold_s": hold_s, "ts": ts}


class MirrorCase(unittest.TestCase):
    def _mirror(self, tmp, api=None, t0=None, notified=None, enabled=True,
                skip=None, E=E):
        api = api or FakeApi()
        clock = FakeClock(t0 if t0 is not None else _ts(E, "09:05:00"))
        notified = notified if notified is not None else []

        def _ct(src, E=E):
            if src not in ("A", "B"):
                raise KeyError(src)
            return _ts(E, "10:00:00")

        m = Mirror(E, api, clock, Path(tmp) / "j.jsonl", notified.append,
                   lambda: enabled, skip or set(),
                   tp_for=lambda src, px, cd, r: int(px * 1.05),
                   close_ts=_ct)
        return m, api, clock, notified

    def _to_held(self, m, api, t, t0, px=9000, **kw):
        """신호→매수→체결→HELD. 반환 buy_no."""
        fee, tax = kw.pop("fee", 0), kw.pop("tax", 0)
        m.on_signal(_sig(t, ts=t0, **kw), t0)
        oid = m.states[t]["buy_no"]
        api.orders[oid] = _o(oid, 1, px, fee=fee, tax=tax)
        m.tick(t0 + 1.1)
        self.assertEqual(m.states[t]["st"], "HELD")
        return oid


class HappyTest(MirrorCase):
    def test_buy_fill_tp_done_pnl(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0, px=9000, fee=5, tax=0)
            m.tick(t0 + 1.1)  # HELD → 지정가 매도
            st = m.states["123456"]
            self.assertEqual(st["st"], "TP_OPEN")
            tp = int(9000 * 1.05)
            sells = [c for c in api.places() if c[2] == "SELL"]
            self.assertEqual([(s[3], s[1]) for s in sells], [(tp, "123456")])
            api.orders[st["sell_no"]] = _o(st["sell_no"], 1, tp, fee=5, tax=16)
            m.tick(t0 + 5)
            self.assertEqual(m.states["123456"]["st"], "DONE")
            self.assertEqual(m._pnl(m.states["123456"]), 9450 - 9000 - 5 - 5 - 16)
            mark, result, body = m.summary(ev_paths=[Path(tmp) / "없음.jsonl"])
            self.assertEqual(mark, "✅")
            self.assertIn("신호 1 · 체결 1", result)
            self.assertIn("키움 기록 없음", body)
            self.assertIn("123456 A 매수 9,000 매도 9,450 손익 +424", body)
            # 기록 줄 모양
            for ln in (Path(tmp) / "j.jsonl").read_text(encoding="utf-8").splitlines():
                d = json.loads(ln)
                self.assertEqual(set(d) >= {"ts", "ev", "t", "st"}, True)

    def test_empty_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            mark, result, body = m.summary(ev_paths=[])
            self.assertEqual((mark, result), ("✅", "신호 없음"))

    def test_filled_at_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0, px=9000)
            self.assertEqual(m.states["123456"]["buy_filled_at"],
                             "2026-12-30T09:05:00+09:00")
            m.tick(t0 + 1.1)
            st = m.states["123456"]
            api.orders[st["sell_no"]] = _o(st["sell_no"], 1, 9450)
            m.tick(t0 + 5)
            self.assertEqual(m.states["123456"]["sell_filled_at"],
                             "2026-12-30T09:05:00+09:00")


class BuyCancelTest(MirrorCase):
    def test_nofill_cancel_idle_rebuy(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.on_signal(_sig(ts=t0), t0)
            self.assertEqual(m.states["123456"]["st"], "BUYING")
            m.tick(t0 + 1.1)  # 미체결 → 취소
            self.assertEqual(m.states["123456"]["st"], "BUY_CANCEL")
            self.assertIn(("cancel", m.states["123456"]["buy_no"]), api.calls)
            api.orders[m.states["123456"]["buy_no"]] = _o("B", 0, None, "CANCELED")
            m.tick(t0 + 1.5)
            self.assertEqual(m.states["123456"]["st"], "IDLE")
            m.on_signal(_sig(ts=t0 + 60), t0 + 60)  # 다음 신호에 다시 매수
            self.assertEqual(m.states["123456"]["st"], "BUYING")
            self.assertEqual(len(api.places()), 2)

    def test_fill_during_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.on_signal(_sig(ts=t0), t0)
            m.tick(t0 + 1.1)
            oid = m.states["123456"]["buy_no"]
            api.orders[oid] = _o(oid, 1, 9000)
            m.tick(t0 + 1.5)
            self.assertEqual(m.states["123456"]["st"], "HELD")

    def test_signal_after_fill_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            n = len(api.places())
            m.on_signal(_sig(ts=t0 + 60), t0 + 60)
            self.assertEqual(len(api.places()), n)  # 중복 — 주문 안 냄
            self.assertEqual(m.states["123456"]["st"], "HELD")


class CloseTest(MirrorCase):
    def test_close_cancels_tp_then_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m.tick(t0 + 1.1)
            s1 = m.states["123456"]["sell_no"]
            t1 = _ts(E, "10:00:01")
            m.tick(t1)  # close — 지정가 취소
            self.assertEqual(m.states["123456"]["st"], "TP_CANCEL")
            api.orders[s1] = _o(s1, 0, None, "CANCELED")
            m.tick(t1 + 0.5)
            self.assertEqual(m.states["123456"]["st"], "HELD")
            m.tick(t1 + 0.5)  # HELD → 시장가
            st = m.states["123456"]
            self.assertEqual(st["st"], "MKT_OPEN")
            self.assertIsNone(st["sell_px_plan"])
            api.orders[st["sell_no"]] = _o(st["sell_no"], 1, 8900)
            m.tick(t1 + 1.5)
            self.assertEqual(m.states["123456"]["st"], "DONE")

    def test_fill_during_tp_cancel_no_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m.tick(t0 + 1.1)
            s1 = m.states["123456"]["sell_no"]
            t1 = _ts(E, "10:00:01")
            m.tick(t1)
            api.orders[s1] = _o(s1, 1, 9450)
            m.tick(t1 + 0.5)
            self.assertEqual(m.states["123456"]["st"], "DONE")
            kinds = [(c[2], c[3]) for c in api.places()]
            self.assertEqual(len(kinds), 2)  # 매수 + 지정가만, 시장가 없음

    def test_mkt_reject_5_stuck(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            api.place_script = [("rejected", "", "부족", 5)] * 5
            t1 = _ts(E, "10:00:01")
            for i in range(5):
                m.tick(t1 + i * 11)
            self.assertEqual(m.states["123456"]["st"], "STUCK")
            self.assertTrue(m.flat())
            self.assertTrue(any("직접 팔아야 함" in n for n in notified))
            self.assertEqual(sum(1 for n in notified if "매도 거부" in n), 1)  # 첫 1회만


class UnknownTest(MirrorCase):
    def test_buy_unknown_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 5000)]
            m.on_signal(_sig(ts=t0), t0)
            self.assertEqual(m.states["123456"]["st"], "UNKNOWN")
            api.orders["B9"] = _o("B9", 0, None)
            api.find_script = [(True, {"orderId": "B9"})]
            m.tick(t0 + 2.1)
            st = m.states["123456"]
            self.assertEqual((st["st"], st["buy_no"]), ("BUYING", "B9"))
            f = [c for c in api.calls if c[0] == "find"][0]
            self.assertEqual((f[1], f[2]), ("123456", "BUY"))
            api.orders["B9"] = _o("B9", 1, 9000)
            m.tick(t0 + 2.1)
            self.assertEqual(m.states["123456"]["st"], "HELD")

    def test_buy_unknown_15miss_keeps_checking(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(True, None)] * 16 + [(True, {"orderId": "B9"})]
            m.on_signal(_sig(ts=t0), t0)
            for i in range(15):
                m.tick(t0 + 2 + i * 2)
            st = m.states["123456"]
            self.assertEqual(st["st"], "UNKNOWN")  # DONE 으로 끝내지 않음
            self.assertTrue(any("계속 확인 중, 새로 안 삼" in n for n in notified))
            self.assertEqual(st["next"], t0 + 30 + 30)  # 30초마다 계속
            n_alerts = len([n for n in notified if "매수 확인 불가" in n])
            self.assertEqual(n_alerts, 1)
            m.tick(t0 + 60)  # 16번째도 UNKNOWN, 알림 추가 없음
            self.assertEqual(m.states["123456"]["st"], "UNKNOWN")
            self.assertEqual(
                len([n for n in notified if "매수 확인 불가" in n]), 1)
            api.orders["B9"] = _o("B9", 0, None)
            m.tick(t0 + 90)  # 나중에 찾으면 이어서 처리
            st = m.states["123456"]
            self.assertEqual((st["st"], st["buy_no"]), ("BUYING", "B9"))

    def test_sell_unknown_15miss_held_resell(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(True, None)] * 15
            m.tick(t0 + 1.1)
            self.assertEqual(m.states["123456"]["st"], "UNKNOWN")
            for i in range(15):
                m.tick(t0 + 3.2 + i * 2)
            self.assertEqual(m.states["123456"]["st"], "HELD")
            n = len(api.places())
            m.tick(t0 + 40)  # 다시 판다
            self.assertEqual(len(api.places()), n + 1)

    def test_find_fail_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(False, None)]
            m.on_signal(_sig(ts=t0), t0)
            m.tick(t0 + 2.1)
            self.assertEqual(m.states["123456"]["st"], "UNKNOWN")
            self.assertEqual(m.states["123456"]["find_miss"], 0)

    def test_find_fail_60s_notify_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(False, None)] * 6
            m.on_signal(_sig(ts=t0), t0)
            m.tick(t0 + 2.1)
            m.tick(t0 + 30)
            self.assertEqual([n for n in notified if "주문 확인 안 됨" in n], [])
            m.tick(t0 + 61)
            got = [n for n in notified if "주문 확인 안 됨" in n]
            self.assertEqual(len(got), 1)
            self.assertIn("매수", got[0])
            self.assertIn("토스 앱에서 확인, 프로그램은 계속 확인 중", got[0])
            m.tick(t0 + 63)
            m.tick(t0 + 65)
            self.assertEqual(
                len([n for n in notified if "주문 확인 안 됨" in n]), 1)

    def test_rebuy_unknown_skips_old_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.on_signal(_sig(ts=t0), t0)
            old = m.states["123456"]["buy_no"]
            m.tick(t0 + 1.1)
            api.orders[old] = _o(old, 0, None, "CANCELED")
            m.tick(t0 + 1.5)
            self.assertEqual(m.states["123456"]["st"], "IDLE")
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(True, None)]
            t1 = t0 + 60
            m.on_signal(_sig(ts=t1), t1)
            self.assertIn(old, m.states["123456"]["ids"])  # st.update 에도 유지
            m.tick(t1 + 2.1)
            f = [c for c in api.calls if c[0] == "find"][0]
            self.assertIn(old, f[4])  # known 전달 — 옛 주문 제외
            self.assertIsNone(m.states["123456"]["buy_no"])


class QfailTest(MirrorCase):
    def test_qfail_keeps_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m.tick(t0 + 1.1)
            st = m.states["123456"]
            api.fail_order.add(st["sell_no"])  # TP_OPEN 조회 실패
            m.tick(t0 + 5)
            self.assertEqual(m.states["123456"]["st"], "TP_OPEN")
            api.fail_order.clear()
            api.orders[st["sell_no"]] = _o(st["sell_no"], 0, None, "OPEN")
            m.tick(t0 + 8)
            self.assertEqual(m.states["123456"]["st"], "TP_OPEN")  # 여전히 확인 중


class TickExcTest(MirrorCase):
    def test_exc_backoff_1s_notify_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.on_signal(_sig(ts=t0), t0)
            with mock.patch.object(api, "order",
                                   side_effect=RuntimeError("boom")) as mo:
                m.tick(t0 + 1.1)  # BUYING 조회에서 예외
                self.assertEqual(m.states["123456"]["next"], t0 + 1.1 + 1)
                self.assertEqual(len(notified), 1)
                self.assertIn("⚠", notified[0])
                m.tick(t0 + 1.5)  # 1초 안 — 다시 안 부름
                self.assertEqual(mo.call_count, 1)
                m.tick(t0 + 2.2)  # 1초 뒤 — 다시 부르지만 알림은 1번만
                self.assertEqual(mo.call_count, 2)
                self.assertEqual(len(notified), 1)


class FilterTest(MirrorCase):
    def test_drops(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = _ts(E, "09:05:00")
            cases = [
                ("보유", {"skip": {"123456"}}, {}),
                ("오래됨", {}, {"ts": t0 - 3}),
                ("꺼짐", {"enabled": False}, {}),
                ("날짜다름", {}, {"E": "20261229"}),
                ("티커", {}, {"t": "1234"}),
                ("limit", {}, {"limit": 0}),
                ("src모름", {}, {"src": "XXX"}),
                ("정리지남", {}, {"ts": _ts(E, "10:00:01")}),
            ]
            for why, mkw, skw in cases:
                with self.subTest(why=why):
                    m, api, clock, notified = self._mirror(tmp, **mkw)
                    ts = skw.pop("ts", t0)
                    recv = ts if why == "정리지남" else t0
                    m.on_signal(_sig(ts=ts, **skw), recv)
                    self.assertEqual(m.states.get("123456", {}).get("st", "IDLE"),
                                     "IDLE", why)
                    self.assertEqual(api.places(), [], why)
            # close 지난 신호는 drop — A close 10:00
            m, api, clock, notified = self._mirror(tmp)
            m.on_signal(_sig(ts=_ts(E, "09:59:59")), _ts(E, "09:59:59"))
            self.assertEqual(m.states["123456"]["st"], "BUYING")


class Reject3Test(MirrorCase):
    def test_reject_3_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("rejected", "", "부족", 5)] * 3
            for i in range(3):
                m.on_signal(_sig(ts=t0 + i * 60), t0 + i * 60)
            self.assertEqual(m.states["123456"]["st"], "DONE")
            m.on_signal(_sig(ts=t0 + 300), t0 + 300)
            self.assertEqual(len(api.places()), 3)  # 4번째 신호 무시


class ReviveTest(MirrorCase):
    def test_revive_keeps_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m2, api2, clock2, notified2 = self._mirror(tmp, t0=t0 + 100,
                                                      skip={"123456", "999999"})
            m2.revive()
            self.assertEqual(m2.states["123456"]["st"], "HELD")
            self.assertEqual(m2.skip, {"123456", "999999"})  # 되살려도 skip 유지 — 남의 보유면 사지 않음
            self.assertEqual(m2.signals, {"123456"})
            self.assertEqual(m2.filled, {"123456"})

    def test_revive_no_order_no_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            jp = Path(tmp) / "j.jsonl"
            st = {"st": "BUYING", "src": "A", "buy_no": None, "buy_cid": "x",
                  "buy_at": _ts(E, "09:05:00"), "limit": 9000, "hold_s": 1}
            jp.write_text(json.dumps({"ts": 0, "ev": "signal", "t": "123456",
                                      "st": st}, ensure_ascii=False) + "\n{깨짐\n",
                            encoding="utf-8")
            m, api, clock, notified = self._mirror(tmp)
            m.revive()  # 깨진 마지막 줄 무시
            st2 = m.states["123456"]
            self.assertEqual(st2["st"], "UNKNOWN")
            self.assertEqual(st2["unknown_of"]["to"], "BUYING")

    def test_revive_sell_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = _ts(E, "09:05:00")
            sat = _ts(E, "09:06:00")
            st = {"st": "TP_OPEN", "src": "A", "buy_no": "B1", "buy_at": t0,
                  "buy_px": 9000, "limit": 9000, "hold_s": 1, "ids": ["B1"],
                  "sell_kind": "tp", "sell_cid": "x", "sell_px_plan": 9450,
                  "sell_no": None, "sell_at": sat}
            (Path(tmp) / "j.jsonl").write_text(
                json.dumps({"ts": sat, "ev": "sell_intent", "t": "123456",
                            "st": st}, ensure_ascii=False) + "\n", encoding="utf-8")
            m, api, clock, notified = self._mirror(tmp, t0=sat + 100)
            m.revive()
            st2 = m.states["123456"]
            self.assertEqual(st2["st"], "UNKNOWN")
            self.assertEqual(st2["unknown_of"]["to"], "TP_OPEN")
            self.assertEqual(st2["unknown_of"]["since"], sat)
            api.find_script = [(True, None)]
            m.tick(sat + 100)
            self.assertTrue(any(c[0] == "find" for c in api.calls))  # find 먼저
            self.assertEqual(api.places(), [])  # 다시 팔지 않음


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class FakeSess:
    def __init__(self, script, get_script=None):
        self.script = list(script)
        self.get_script = list(get_script or [])
        self.posts = []
        self.gets = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append({"url": url, "headers": dict(headers or {}),
                           "json": dict(json or {})})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, headers=None, params=None, timeout=None):
        self.gets.append({"url": url, "headers": dict(headers or {}),
                          "params": dict(params or {})})
        item = self.get_script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class PlaceTest(unittest.TestCase):
    def test_retry_same_cid(self):
        sess = FakeSess([ConnectTimeout("boom"),
                         FakeResp(409, {"error": {"code": "DUP", "message": "d"}}),
                         FakeResp(200, {"result": {"orderId": "O1"}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"), \
                mock.patch("time.sleep"):
            p = api.place("123456", "BUY", 9000, "CID1")
        self.assertEqual((p.kind, p.order_id), ("ok", "O1"))
        self.assertEqual(len(sess.posts), 3)
        for q in sess.posts:
            b = q["json"]
            self.assertEqual(b["clientOrderId"], "CID1")
            self.assertEqual((b["symbol"], b["side"], b["orderType"],
                              b["timeInForce"], b["quantity"], b["price"]),
                             ("123456", "BUY", "LIMIT", "DAY", "1", "9000"))

    def test_409_stays_unknown(self):
        sess = FakeSess([FakeResp(409, {"error": {"code": "D", "message": "m"}})] * 3)
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"), \
                mock.patch("time.sleep"):
            p = api.place("123456", "BUY", 9000, "CID1")
        self.assertEqual(p.kind, "unknown")

    def test_rejected_no_retry(self):
        sess = FakeSess([FakeResp(400, {"error": {"code": "X", "message": "거부"}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"), \
                mock.patch("time.sleep"):
            p = api.place("123456", "BUY", 9000, "CID1")
        self.assertEqual(p.kind, "rejected")
        self.assertEqual(len(sess.posts), 1)

    def test_retry_reject_is_unknown(self):
        sess = FakeSess([ConnectTimeout("boom"),
                         FakeResp(422, {"error": {"code": "X", "message": "거부"}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"), \
                mock.patch("time.sleep"):
            p = api.place("123456", "BUY", 9000, "CID1")
        self.assertEqual(p.kind, "unknown")
        self.assertEqual(len(sess.posts), 2)

    def test_401_refreshes_token(self):
        sess = FakeSess([FakeResp(401, {"error": {"code": "A", "message": "e"}}),
                         FakeResp(200, {"result": {"orderId": "O2"}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T1") as mg, \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  return_value="T2") as mr:
            p = api.place("123456", "BUY", 9000, "CID1")
        self.assertEqual((p.kind, p.order_id), ("ok", "O2"))
        mr.assert_called_once_with("c", "s", "T1")
        self.assertEqual(sess.posts[1]["headers"]["Authorization"], "Bearer " + "T2")
        self.assertEqual(mg.call_count, 1)


class RefreshBlockTest(unittest.TestCase):
    def _401(self):
        return FakeResp(401, {"error": {"code": "A", "message": "e"}})

    def test_repeated_401_refreshes_once(self):
        sess = FakeSess([], get_script=[self._401()] * 4)
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get",
                                return_value="T1"), \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  return_value="T2") as mr, \
                mock.patch.object(mm.toss_feed, "_read_file",
                                  return_value=("T2", 9e9, False)):
            st1, _, _ = api._call("GET", "/accounts")
            st2, _, _ = api._call("GET", "/accounts")
            st3, _, _ = api._call("GET", "/accounts")
        self.assertEqual((st1, st2, st3), (401, 401, 401))
        mr.assert_called_once_with("c", "s", "T1")

    def test_post_401_get_200_keeps_block(self):
        sess = FakeSess([self._401()] * 4, get_script=[
            FakeResp(200, {"result": {"n": 1}}),
            FakeResp(200, {"result": {"n": 2}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get",
                                return_value="T1"), \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  return_value="T2") as mr, \
                mock.patch.object(mm.toss_feed, "_read_file",
                                  return_value=("T2", 9e9, False)):
            st1, _, _ = api._call("POST", "/orders", body={})
            st2, _, _ = api._call("GET", "/accounts")
            st3, _, _ = api._call("POST", "/orders", body={})
            st4, _, _ = api._call("GET", "/accounts")
            st5, _, _ = api._call("POST", "/orders", body={})
        self.assertEqual((st1, st2, st3, st4, st5), (401, 200, 401, 200, 401))
        mr.assert_called_once_with("c", "s", "T1")

    def test_blocked_uses_file_token_without_refresh(self):
        sess = FakeSess([], get_script=[
            self._401(), self._401(), self._401(),
            FakeResp(200, {"result": {"n": 1}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get",
                                return_value="T1"), \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  return_value="T2") as mr, \
                mock.patch.object(mm.toss_feed, "_read_file",
                                  return_value=("T3", 9e9, False)):
            st1, _, _ = api._call("GET", "/accounts")
            st2, res2, _ = api._call("GET", "/accounts")
        self.assertEqual(st1, 401)
        self.assertEqual(st2, 200)
        self.assertEqual(res2, {"n": 1})
        mr.assert_called_once_with("c", "s", "T1")
        self.assertEqual(sess.gets[3]["headers"]["Authorization"],
                         "Bearer " + "T3")
        self.assertGreater(api._no_refresh_until, 0.0)

    def test_refresh_retry_after_block_window(self):
        sess = FakeSess([], get_script=[self._401()] * 4)
        api = TossApi("c", "s", session=sess)
        t0 = 1000000.0
        with mock.patch.object(mm.toss_feed, "_token_get",
                                return_value="T1"), \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  side_effect=["T2", "T3"]) as mr:
            with mock.patch("time.time", return_value=t0):
                st1, _, _ = api._call("GET", "/accounts")
            self.assertEqual(mr.call_count, 1)
            with mock.patch("time.time",
                             return_value=t0 + mm.REFRESH_BLOCK_S + 1):
                st2, _, _ = api._call("GET", "/accounts")
        self.assertEqual((st1, st2), (401, 401))
        self.assertEqual(mr.call_count, 2)
        self.assertEqual(mr.call_args_list[1], mock.call("c", "s", "T2"))

    def test_normal_expiry_not_blocked(self):
        sess = FakeSess([], get_script=[
            self._401(), FakeResp(200, {"result": {"n": 1}}),
            self._401(), FakeResp(200, {"result": {"n": 2}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get",
                                return_value="T1"), \
                mock.patch.object(mm.toss_feed, "_token_refresh",
                                  side_effect=["T2", "T3"]) as mr:
            st1, res1, _ = api._call("GET", "/accounts")
            st2, res2, _ = api._call("GET", "/accounts")
        self.assertEqual((st1, st2), (200, 200))
        self.assertEqual((res1, res2), ({"n": 1}, {"n": 2}))
        self.assertEqual(mr.call_count, 2)
        self.assertEqual(api._no_refresh_until, 0.0)


def _find_o(oid, symbol="123456", side="BUY",
            at="2026-12-14T15:16:51.407+09:00", status="OPEN",
            otype="LIMIT", price="9000"):
    return {"orderId": oid, "symbol": symbol, "side": side, "quantity": "1",
            "orderedAt": at, "status": status, "orderType": otype,
            "price": price,
            "execution": {"filledQuantity": "0", "averageFilledPrice": None,
                          "commission": "0", "tax": "0", "filledAt": None}}


class FindTest(unittest.TestCase):
    def test_real_shape_and_params(self):
        sess = FakeSess([], get_script=[
            FakeResp(200, {"result": {"orders": [_find_o("O9")],
                                     "nextCursor": None, "hasNext": False}}),
            FakeResp(200, {"result": {"orders": [], "hasNext": False}})])
        api = TossApi("c", "s", session=sess)
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            ok, o = api.find("123456", "BUY", since, set(), 9000)
        self.assertTrue(ok)
        self.assertEqual(o["orderId"], "O9")
        self.assertEqual([g["params"]["status"] for g in sess.gets],
                         ["OPEN", "CLOSED"])
        for g in sess.gets:
            self.assertEqual(g["params"]["symbol"], "123456")
            self.assertEqual((g["params"]["from"], g["params"]["to"]),
                             ("2026-12-14", "2026-12-14"))

    def test_closed_has_next_is_fail(self):
        sess = FakeSess([], get_script=[
            FakeResp(200, {"result": {"orders": [], "hasNext": False}}),
            FakeResp(200, {"result": {"orders": [], "hasNext": True}})])
        api = TossApi("c", "s", session=sess)
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            self.assertEqual(api.find("123456", "BUY", _ts(E, "09:05:00"),
                                        set(), 9000),
                             (False, None))

    def test_known_skips_in_window_order(self):
        sess = FakeSess([], get_script=[
            FakeResp(200, {"result": {"orders": [], "hasNext": False}}),
            FakeResp(200, {"result": {"orders": [_find_o("OLD1", status="CANCELED")],
                                     "hasNext": False}})])
        api = TossApi("c", "s", session=sess)
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            ok, o = api.find("123456", "BUY", since, {"OLD1"}, 9000)
        self.assertEqual((ok, o), (True, None))  # 5초 안 옛 주문도 known 이면 제외


class FindFilterTest(unittest.TestCase):
    def _api(self, responses):
        sess = FakeSess([], get_script=responses)
        return sess, TossApi("c", "s", session=sess)

    def _resp(self, orders, has_next=False):
        return FakeResp(200, {"result": {"orders": orders,
                                        "hasNext": has_next}})

    def test_time_upper_bound(self):
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        late = _find_o("L1", at="2026-12-14T15:17:51.000+09:00")
        edge = _find_o("E1", at="2026-12-14T15:17:50.000+09:00")
        _, api = self._api([self._resp([late]), self._resp([]),
                            self._resp([edge]), self._resp([])])
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            self.assertEqual(api.find("123456", "BUY", since, set(), 9000),
                             (True, None))  # +61초 — 제외
            ok, o = api.find("123456", "BUY", since, set(), 9000)
        self.assertTrue(ok)
        self.assertEqual(o["orderId"], "E1")  # +60초 — 포함

    def test_price_filter(self):
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        wrong_px = _find_o("W1", price="9001")
        limit_o = _find_o("L2")
        market_o = _find_o("M1", otype="MARKET", price=None)
        _, api = self._api([self._resp([wrong_px]), self._resp([]),
                            self._resp([limit_o]), self._resp([]),
                            self._resp([market_o]), self._resp([])])
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            self.assertEqual(api.find("123456", "BUY", since, set(), 9000),
                             (True, None))  # 지정가 다름 — 제외
            self.assertEqual(api.find("123456", "BUY", since, set(), None),
                             (True, None))  # 시장가인데 LIMIT — 제외
            ok, o = api.find("123456", "BUY", since, set(), None)
        self.assertTrue(ok)
        self.assertEqual(o["orderId"], "M1")

    def test_two_matches_is_fail(self):
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        o1 = _find_o("O1")
        o2 = _find_o("O2", at="2026-12-14T15:16:52.000+09:00")
        _, api = self._api([self._resp([o1, o2]), self._resp([])])
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            self.assertEqual(api.find("123456", "BUY", since, set(), 9000),
                             (False, None))

    def test_dup_id_open_closed_uses_closed(self):
        since = datetime(2026, 12, 14, 15, 16, 50, tzinfo=KST).timestamp()
        o_open = _find_o("O1", at="2026-12-14T15:16:51.000+09:00")
        o_closed = _find_o("O1", at="2026-12-14T15:16:52.000+09:00",
                           status="FILLED")
        _, api = self._api([self._resp([o_open]), self._resp([o_closed])])
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            ok, o = api.find("123456", "BUY", since, set(), 9000)
        self.assertTrue(ok)
        self.assertEqual(o["orderedAt"], "2026-12-14T15:16:52.000+09:00")

    def test_since_zero_is_fail(self):
        sess, api = self._api([])
        with mock.patch.object(mm.toss_feed, "_token_get", return_value="T"):
            self.assertEqual(api.find("123456", "BUY", 0, set(), 9000),
                             (False, None))
        self.assertEqual(sess.gets, [])  # 조회 안 함


class UnknownPriceTest(MirrorCase):
    def test_unknown_passes_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 5000)]
            api.find_script = [(True, None)]
            m.on_signal(_sig(ts=t0), t0)
            m.tick(t0 + 2.1)
            f = [c for c in api.calls if c[0] == "find"][0]
            self.assertEqual(f[5], 9000)  # 매수 — limit
            m2, api2, _, _ = self._mirror(tmp)
            self._to_held(m2, api2, "123456", t0)
            api2.place_script = [("unknown", "", "timeout", 5000)]
            api2.find_script = [(True, None)]
            m2.tick(t0 + 1.1)
            self.assertEqual(m2.states["123456"]["st"], "UNKNOWN")
            m2.tick(t0 + 3.2)
            f2 = [c for c in api2.calls if c[0] == "find"][0]
            self.assertEqual(f2[5], int(9000 * 1.05))  # 지정가 매도
            m3, api3, _, _ = self._mirror(tmp)
            self._to_held(m3, api3, "123456", t0)
            api3.place_script = [("unknown", "", "timeout", 5000)]
            api3.find_script = [(True, None)]
            t1 = _ts(E, "10:00:01")
            m3.tick(t1)
            self.assertEqual(m3.states["123456"]["st"], "UNKNOWN")
            m3.tick(t1 + 2.1)
            f3 = [c for c in api3.calls if c[0] == "find"][0]
            self.assertIsNone(f3[5])  # 시장가 매도

    def test_since_zero_alert_uses_first_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.states["123456"] = {"st": "UNKNOWN",
                                  "unknown_of": {"to": "BUYING", "since": 0},
                                  "limit": 9000, "ids": [], "find_miss": 0,
                                  "next": 0.0}
            api.find_script = [(False, None)] * 3
            m.tick(t0)
            m.tick(t0 + 30)
            self.assertEqual([n for n in notified if "주문 확인 안 됨" in n],
                             [])
            m.tick(t0 + 61)
            got = [n for n in notified if "주문 확인 안 됨" in n]
            self.assertEqual(len(got), 1)
            self.assertEqual(m.states["123456"]["unknown_of"]["first"], t0)


class UntilTest(MirrorCase):
    def test_slow_place_unknown_finds_late_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            api.place_script = [("unknown", "", "timeout", 70000)]
            orig_place = api.place

            def _slow_place(symbol, side, price, cid):
                p = orig_place(symbol, side, price, cid)
                clock.set(t0 + 70)  # place 가 70초 걸림
                return p

            api.place = _slow_place
            m.on_signal(_sig(ts=t0), t0)
            st = m.states["123456"]
            self.assertEqual(st["st"], "UNKNOWN")
            self.assertEqual(st["unknown_of"]["until"], t0 + 70)
            api.find_script = [(True, {"orderId": "B9"})]
            m.tick(t0 + 72)
            f = [c for c in api.calls if c[0] == "find"][0]
            self.assertEqual((f[3], f[6]), (t0, t0 + 70))
            self.assertEqual(m.states["123456"]["buy_no"], "B9")
            # 매도 unknown 도 until 기록
            m2, api2, clock2, _ = self._mirror(tmp)
            t1 = clock2.time()
            self._to_held(m2, api2, "123456", t1)
            api2.place_script = [("unknown", "", "timeout", 70000)]
            orig2 = api2.place

            def _slow2(symbol, side, price, cid):
                p = orig2(symbol, side, price, cid)
                clock2.set(t1 + 71)
                return p

            api2.place = _slow2
            m2.tick(t1 + 1.1)
            self.assertEqual(m2.states["123456"]["unknown_of"]["until"],
                             t1 + 71)
            # 창 끝 = until + 60 → +65초 접수분 찾음, until 없음 → 못 찾음
            at65 = datetime.fromtimestamp(t0 + 65, tz=KST).isoformat()
            sess = FakeSess([], get_script=[
                FakeResp(200, {"result": {"orders": [_find_o("L1", at=at65)],
                                         "hasNext": False}}),
                FakeResp(200, {"result": {"orders": [], "hasNext": False}}),
                FakeResp(200, {"result": {"orders": [_find_o("L1", at=at65)],
                                         "hasNext": False}}),
                FakeResp(200, {"result": {"orders": [], "hasNext": False}})])
            rapi = TossApi("c", "s", session=sess)
            with mock.patch.object(mm.toss_feed, "_token_get",
                                    return_value="T"):
                ok1, o1 = rapi.find("123456", "BUY", t0, set(), 9000,
                                      t0 + 70)
                ok2, o2 = rapi.find("123456", "BUY", t0, set(), 9000)
            self.assertTrue(ok1)
            self.assertEqual(o1["orderId"], "L1")
            self.assertEqual((ok2, o2), (True, None))


class ParseErrTest(unittest.TestCase):
    def test_non_dict_error(self):
        _, err1 = mm._parse(FakeResp(400, {"error": "boom"}))
        self.assertIn("HTTP 400", err1)
        self.assertIn("boom", err1)
        _, err2 = mm._parse(FakeResp(422, {"error": [{"code": "X"}]}))
        self.assertIn("HTTP 422", err2)


class LogNlTest(MirrorCase):
    def test_newline_prefix_first_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            jp = Path(tmp) / "j.jsonl"
            jp.write_bytes(b'{"a":1}')
            self.assertTrue(m._log("x", "123456"))
            lines = jp.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0], '{"a":1}')
            self.assertEqual(json.loads(lines[1])["ev"], "x")
            self.assertFalse(m._log_need_nl_check)
            self.assertTrue(m._log("y", "123456"))
            self.assertEqual(len(jp.read_text(encoding="utf-8").splitlines()),
                             3)

    def test_fail_returns_false_and_rechecks(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            m.journal_path = Path(tmp)  # 디렉터리 — 쓰기 실패
            self.assertFalse(m._log("x", "123456"))
            self.assertTrue(m._log_need_nl_check)
            m.journal_path = Path(tmp) / "j2.jsonl"
            m.journal_path.write_bytes(b'{"a":1}')
            self.assertTrue(m._log("y", "123456"))
            lines = m.journal_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual((len(lines), lines[0]), (2, '{"a":1}'))


class LogFailOrderTest(MirrorCase):
    def test_signal_log_fail_no_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            with mock.patch.object(m, "_log", return_value=False):
                m.on_signal(_sig(ts=t0), t0)
                m.on_signal(_sig(t="654321", ts=t0), t0)
            self.assertEqual(api.places(), [])
            self.assertEqual(m.states["123456"]["st"], "IDLE")
            self.assertEqual(m.states["654321"]["st"], "IDLE")
            self.assertEqual(len(notified), 1)  # 같은 날 1회
            self.assertIn("매수 안 함", notified[0])

    def test_sell_intent_log_fail_still_sells(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m.states["123456"]["next"] = t0 + 100
            self._to_held(m, api, "654321", t0 + 10)
            m.states["123456"]["next"] = 0.0
            n_before = len(api.places())
            with mock.patch.object(m, "_log", return_value=False):
                m.tick(t0 + 20)
            sells = [c for c in api.places()[n_before:] if c[2] == "SELL"]
            self.assertEqual(len(sells), 2)  # 기록 실패해도 판다
            self.assertEqual(len(notified), 1)
            self.assertIn("매도는 계속", notified[0])


class SignalTsTest(MirrorCase):
    def test_string_ts(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            m.on_signal(_sig(ts=str(t0)), t0)
            st = m.states["123456"]
            self.assertEqual(st["st"], "BUYING")
            self.assertEqual(st["sig_ts"], t0)
            self.assertEqual(st["sig_age_ms"], 0)


class SellReorderTest(MirrorCase):
    def test_mkt_final_backoff_then_stuck(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            t = _ts(E, "10:00:01")
            for expect in range(1, 6):
                m.tick(t)  # HELD → 시장가
                self.assertEqual(m.states["123456"]["st"], "MKT_OPEN")
                s = m.states["123456"]["sell_no"]
                api.orders[s] = _o(s, 0, None, "CANCELED")
                m.tick(t + 1)
                if expect < 5:
                    self.assertEqual(m.states["123456"]["st"], "HELD")
                    self.assertEqual(m.states["123456"]["next"], t + 11)
                    t += 11
                else:
                    self.assertEqual(m.states["123456"]["st"], "STUCK")
            self.assertTrue(any("직접 팔아야 함" in n for n in notified))

    def test_tp_final_backoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            t0 = clock.time()
            self._to_held(m, api, "123456", t0)
            m.tick(t0 + 1.1)
            s = m.states["123456"]["sell_no"]
            api.orders[s] = _o(s, 0, None, "CANCELED")
            m.tick(t0 + 5)
            self.assertEqual(m.states["123456"]["st"], "HELD")
            self.assertEqual(m.states["123456"]["next"], t0 + 15)
            # 정리 시각이 10초보다 먼저면 정리 시각
            m2, api2, _, _ = self._mirror(tmp)
            t2 = _ts(E, "10:00:00") - 10
            self._to_held(m2, api2, "123456", t2)
            m2.tick(t2 + 1.1)
            s2 = m2.states["123456"]["sell_no"]
            api2.orders[s2] = _o(s2, 0, None, "CANCELED")
            m2.tick(t2 + 6)
            self.assertEqual(m2.states["123456"]["st"], "HELD")
            self.assertEqual(m2.states["123456"]["next"], _ts(E, "10:00:00"))

    def test_tp_reject_near_close_market_at_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            close = _ts(E, "10:00:00")
            self._to_held(m, api, "123456", close - 60)
            api.place_script = [("rejected", "", "거부", 5)]
            m.tick(close - 3)  # 정리 3초 전 익절 시도 → 거부
            self.assertEqual(m.states["123456"]["st"], "HELD")
            self.assertEqual(m.states["123456"]["next"], close)
            m.tick(close)  # 정리 시각 → 시장가
            st = m.states["123456"]
            self.assertEqual(st["st"], "MKT_OPEN")
            self.assertIsNone(st["sell_px_plan"])
            sells = [c for c in api.places() if c[2] == "SELL"]
            self.assertIsNone(sells[-1][3])


class ReviveBytesTest(MirrorCase):
    def test_skips_bad_utf8_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            jp = Path(tmp) / "j.jsonl"
            l1 = json.dumps({"ts": 1, "ev": "buy_fill", "t": "123456",
                             "st": {"st": "HELD", "src": "A", "buy_px": 9000}},
                            ensure_ascii=False) + "\n"
            l3 = json.dumps({"ts": 2, "ev": "buy_fill", "t": "999999",
                             "st": {"st": "HELD", "src": "A", "buy_px": 8000}},
                            ensure_ascii=False) + "\n"
            jp.write_bytes(l1.encode("utf-8") + b"\xff\xff\n"
                           + l3.encode("utf-8"))
            m, api, clock, notified = self._mirror(tmp)
            m.revive()
            self.assertEqual(m.states["123456"]["st"], "HELD")
            self.assertEqual(m.states["999999"]["st"], "HELD")
            self.assertEqual(m.signals, {"123456", "999999"})

    def test_missing_file_is_new_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            m.revive()
            self.assertEqual(m.states, {})

    def test_unreadable_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            m, api, clock, notified = self._mirror(tmp)
            m.journal_path = Path(tmp)
            with self.assertRaises(OSError):
                m.revive()


class ReviveIdleSkipTest(MirrorCase):
    def test_idle_in_skip_not_bought(self):
        with tempfile.TemporaryDirectory() as tmp:
            jp = Path(tmp) / "j.jsonl"
            jp.write_text(json.dumps({"ts": 1, "ev": "buy_cancelled",
                                      "t": "123456",
                                      "st": {"st": "IDLE", "src": "A"}},
                                     ensure_ascii=False) + "\n",
                          encoding="utf-8")
            m, api, clock, notified = self._mirror(tmp, skip={"123456"})
            m.revive()
            self.assertEqual(m.states["123456"]["st"], "IDLE")
            self.assertEqual(m.skip, {"123456"})
            t0 = clock.time()
            m.on_signal(_sig(ts=t0), t0)
            self.assertEqual(api.places(), [])
            self.assertEqual(m.states["123456"]["st"], "IDLE")


if __name__ == "__main__":
    unittest.main()
