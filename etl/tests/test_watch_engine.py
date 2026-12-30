"""공용 감시 엔진 단위 테스트 (가짜 IO·합성 데이터만, DB·broker 접근 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_watch_engine
"""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from scripts import watch_engine as we
from scripts import watch_events

E = "20261207"
URL = "http://fake:8001"


def norm(no):
    return str(no or "").strip().lstrip("0")


class FakeClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def sleep(self, s):
        self._now += timedelta(seconds=s)

    def set(self, now):
        self._now = now


class FakeIO:
    """엔진 io 프로토콜 가짜. fills/unfilled 키는 정규화된 주문번호."""

    def __init__(self, rows=None, bf=None, sf=None, ub=None, us=None, trad=None):
        self.rows = [dict(r) for r in (rows or [])]
        self.bf = dict(bf or {})
        self.sf = dict(sf or {})
        self.ub = dict(ub or {})
        self.us = dict(us or {})
        self.trad = dict(trad or {})
        self.calls = []
        self.buy_res = {}
        self.sell_fail = set()
        self._n = 0

    def fills(self, side):
        return self.bf if side == "buy" else self.sf

    def unfilled(self, side):
        return self.ub if side == "buy" else self.us

    def tradable(self):
        return self.trad

    def buy(self, t, qty, price):
        self.calls.append(("buy", t, qty, price))
        return dict(self.buy_res.get(t) or
                    {"order_no": f"B_{t}", "status": "submitted", "message": ""})

    def sell(self, t, qty, price):
        self.calls.append(("sell", t, qty, price))
        if t in self.sell_fail:
            return ""
        self._n += 1
        return f"S{self._n}_{t}"

    def cancel(self, no, t):
        self.calls.append(("cancel", no, t))
        for d in (self.ub, self.us):
            d.pop(norm(no), None)
        return True

    def subscribe(self, codes):
        self.calls.append(("subscribe", tuple(codes)))

    def unsubscribe_all(self):
        self.calls.append(("unsubscribe",))

    def day_rows(self):
        return [dict(r) for r in self.rows]

    def record(self, rows):
        self.calls.append(("record", [r["ticker"] for r in rows]))
        base = {"fq1": 0, "fp1": None, "sell_ord": None, "sell_status": "",
                "sell_qty": 0, "sell_px": None, "reason": None, "name": None}
        for r in rows:
            rec = dict(base)
            rec.update(r)
            for i, old in enumerate(self.rows):
                if old["ticker"] == r["ticker"]:
                    self.rows[i] = rec
                    break
            else:
                self.rows.append(rec)

    def update(self, t, **fields):
        self.calls.append(("update", t, dict(fields)))
        for r in self.rows:
            if r["ticker"] == t:
                r.update(fields)


def _cand(t, src="A", **kw):
    c = {"ticker": t, "name": "종목", "src": src, "close_D": 7900.0,
         "open": 8000.0, "limit": 5000, "qty": 10, "amt": 2_500_000}
    c.update(kw)
    return c


def _row(t, src="A", **kw):
    r = {"date": E, "ticker": t, "name": "종목", "src": src,
         "prev_close": 7900.0, "open_price": 8000.0, "slot": 2_500_000,
         "e1": 5000, "q1": 10, "ord1": f"B_{t}", "st1": "submitted",
         "fq1": 0, "fp1": None, "sell_ord": None, "sell_status": "",
         "sell_qty": 0, "sell_px": None, "reason": None}
    r.update(kw)
    return r


def _tp(fp, close_D, mult):
    return int(float(fp) * float(mult))


def _pol(**kw):
    p = {"start": "13:00:00", "end": "14:00:00"}
    p.update(kw)
    return we.SrcPolicy(**p)


def _at(h, m, s=0):
    return datetime(2026, 12, 7, h, m, s)


class PriorityTest(unittest.TestCase):
    def test_same_wheel_one_slot_left_buys_first_only(self):
        io = FakeIO(rows=[_row("999999", ord1="X1")],
                    bf={"X1": {"qty": 5, "price": 4900}})
        policies = {"A": _pol(priority=0), "B": _pol(priority=1)}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B", limit=7000, qty=20)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=2, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.state.update_px("222222", 7000)
        eng.step(_at(13, 5))
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", 10, 5000)])  # A 만
        self.assertIn("222222", eng.watching)


class MaxOrdersTest(unittest.TestCase):
    def test_third_touch_blocked(self):
        io = FakeIO()
        policies = {"A": _pol(max_orders=2)}
        cands = [_cand(f"11111{i}") for i in range(1, 4)]
        eng = we.Engine(E, URL, cands, policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        for c in cands:
            eng.state.update_px(c["ticker"], 5000)
        eng.step(_at(13, 5))
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(len(buys), 2)
        rest = [c["ticker"] for c in cands if c["ticker"] not in {b[1] for b in buys}]
        self.assertEqual(len(rest), 1)
        self.assertIn(rest[0], eng.watching)  # 상한에 막힌 건 감시 유지


class PreBuyTest(unittest.TestCase):
    def test_false_ends_today_error_goes_to_stats(self):
        io = FakeIO()
        policies = {"A": _pol(pre_buy=lambda c, now: (
            False, "m_" + c["ticker"], c["ticker"] == "222222"))}
        eng = we.Engine(E, URL, [_cand("111111"), _cand("222222")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertNotIn("111111", eng.watching)
        self.assertNotIn("222222", eng.watching)
        self.assertEqual(eng.stats["errors"], ["m_222222"])


class WindowTest(unittest.TestCase):
    def test_touch_after_end_no_order(self):
        io = FakeIO()
        policies = {"A": _pol(end="13:30:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 30)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 30))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertNotIn("111111", eng.watching)

    def test_cancel_unfilled_frees_slot(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}})
        policies = {"A": _pol(cancel_unfilled_at="13:15:00"), "B": _pol()}
        eng = we.Engine(E, URL, [_cand("222222", src="B", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 14)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 14))  # used 1 → 주문 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        eng.step(_at(13, 15))  # 미체결 취소 (이 바퀴 매수는 취소 전이라 자리 막힘)
        by_t = {r["ticker"]: r for r in io.day_rows()}
        self.assertEqual(by_t["111111"]["st1"], "cancelled")
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        eng.step(_at(13, 16))  # 자리 풀림 → 주문
        self.assertEqual(
            [c for c in io.calls if c[0] == "buy"], [("buy", "222222", 10, 5000)])


class TpCloseTest(unittest.TestCase):
    def test_tp_then_close_cancels_tp_and_markets(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00"),
                    "B": _pol()}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 50, 8320)])  # 8000×1.04
        r = io.day_rows()[0]
        self.assertEqual((r["tp_price"], r["sell_status"]), (8320, "tp_open"))
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 45))
        kinds = [(c[0], c[1] if c[0] == "cancel" else c[3]) for c in io.calls
                 if c[0] in ("cancel", "sell")]
        self.assertEqual(kinds, [("sell", 8320), ("cancel", r["sell_ord"]),
                                 ("sell", None)])
        mkt = [c for c in io.calls if c[0] == "sell"][-1]
        self.assertEqual((mkt[1], mkt[2], mkt[3]), ("111111", 50, None))
        self.assertEqual(io.day_rows()[0]["sell_status"], "close_ordered")

    def test_no_tp_src_never_sells(self):
        io = FakeIO(rows=[_row("222222", src="B", q1=30)],
                    bf={"B_222222": {"qty": 30, "price": 8000}},
                    trad={"222222": 30})
        policies = {"B": _pol()}
        eng = we.Engine(E, URL, [_cand("222222", src="B")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00")
        eng.step(_at(13, 5))
        eng.step(_at(13, 50))
        self.assertEqual([c for c in io.calls if c[0] == "sell"], [])


class SlotsTest(unittest.TestCase):
    def test_filled_plus_unfilled_blocks_new_order(self):
        io = FakeIO(rows=[_row("111111", ord1="F1"), _row("222222", ord1="U1")],
                    bf={"F1": {"qty": 5, "price": 4900}},
                    ub={"U1": {"ticker": "222222", "oso_qty": 10}})
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("333333")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=2, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("333333", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertIn("333333", eng.watching)

    def test_sent_pruned_after_ttl(self):
        io = FakeIO()
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual(eng._sent, {norm("B_111111"): _at(13, 5)})
        self.assertEqual(eng._sent_info, {norm("B_111111"): ("111111", "A", "B_111111")})
        eng.step(_at(13, 6, 10))  # 70초 뒤 refresh, ub·bf 모두 없음
        self.assertEqual(eng._sent, {})
        self.assertEqual(eng._sent_info, {})


class DoneTest(unittest.TestCase):
    def test_late_end_src_delays_done(self):
        io = FakeIO()
        policies = {"A": _pol(end="14:30:00"), "B": _pol(end="13:30:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B")],
                        policies, io, FakeClock(_at(13, 50)),
                        max_slots=5, finish_at="13:50:00")
        eng.step(_at(13, 50))
        self.assertNotIn("222222", eng.watching)  # 끝난 src 는 감시에서 뺌
        self.assertIn("111111", eng.watching)
        self.assertFalse(eng.done)
        eng.step(_at(14, 29, 59))
        self.assertFalse(eng.done)
        eng.step(_at(14, 30))
        self.assertTrue(eng.done)


class ValidationTest(unittest.TestCase):
    def test_tp_without_tp_price_raises(self):
        io = FakeIO()
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        with self.assertRaises(ValueError):
            we.Engine(E, URL, [_cand("111111")], policies, io,
                      FakeClock(_at(13, 5)),
                      max_slots=5, finish_at="13:50:00", tp_price=None)


class SummarizeTagTest(unittest.TestCase):
    def test_summarize_notifies_once_with_ticker_label(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol(), "B": _pol()}
        label = {"A": "라벨A", "B": "라벨B"}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        label=label, notify=notified.append)
        eng.stats["ordered"] = ["111111"]
        eng.stats["filled"] = {"111111"}
        eng._summarize()
        self.assertEqual(len(notified), 1)
        self.assertIn("111111[라벨A]", notified[0])
        self.assertIn("222222[라벨B]", notified[0])

    def test_run_after_finish_returns_stats(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol(end="13:30:00"), "B": _pol(end="13:30:00")}
        label = {"A": "라벨A", "B": "라벨B"}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B")],
                        policies, io, FakeClock(_at(14, 0)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        label=label, notify=notified.append)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            stats = eng.run()
        self.assertTrue(eng.done)
        self.assertIs(stats, eng.stats)


class ExceptCloseTest(unittest.TestCase):
    def test_refresh_fail_exception_notifies_cannot_close(self):
        notified = []
        io = FakeIO()
        io.bf = io.sf = io.ub = io.us = io.trad = None  # refresh 계속 실패
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step", side_effect=RuntimeError("boom")):
                stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertEqual([c for c in io.calls if c[0] == "sell"], [])  # 정리 안 돎
        self.assertEqual(len(notified), 1)
        self.assertIn("정리 못 함", notified[0])
        self.assertIn("수동 확인 필요", notified[0])

    def test_tp_cancel_unconfirmed_exception_notifies_cannot_close(self):
        notified = []
        io = FakeIO(rows=[_row("111111", q1=10, sell_ord="S1", tp_price=5200,
                               sell_status="tp_open")],
                    bf={"B_111111": {"qty": 10, "price": 5000}},
                    us={"S1": {"ticker": "111111", "oso_qty": 10}},
                    trad={"111111": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step", side_effect=RuntimeError("boom")):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=False):
                    stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertEqual(len(notified), 1)
        self.assertIn("정리 못 함", notified[0])
        self.assertIn("수동 확인 필요", notified[0])


class RefreshFailQuitTest(unittest.TestCase):
    def test_5min_fail_after_finish_warns_once_and_done(self):
        notified = []
        io = FakeIO()
        io.bf = io.sf = io.ub = io.us = io.trad = None
        n = [0]
        orig_fills = io.fills

        def counting(side):
            n[0] += 1
            return orig_fills(side)

        io.fills = counting
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.step(_at(13, 50))  # 실패 1회 (연속 시작)
        self.assertFalse(eng.done)
        self.assertEqual(n[0], 2)
        eng.state.set_poke()
        eng.step(_at(13, 50, 10))  # poke 여도 간격 지킴 — 재조회 없음
        self.assertEqual(n[0], 2)
        self.assertFalse(eng.done)
        eng.step(_at(13, 55))  # 300초 연속 실패 — 경고 1회 + done
        self.assertTrue(eng.done)
        self.assertEqual(len(notified), 1)
        self.assertIn("⚠", notified[0])
        self.assertTrue(any("5분" in e for e in eng.stats["errors"]))


class CloseWheelNewFillTest(unittest.TestCase):
    def test_new_fill_on_close_wheel_skips_tp_markets_once(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 45)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 45))
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 50, None)])  # 익절 지정가 없이 시장가 1번
        eng.step(_at(13, 46))  # 다음 바퀴 — 이중 매도 없음
        self.assertEqual([c for c in io.calls if c[0] == "sell"], sells)


class BuyDeadlineTest(unittest.TestCase):
    def test_touch_after_cancel_before_end_no_order(self):
        io = FakeIO()
        policies = {"A": _pol(end="14:00:00", cancel_unfilled_at="13:15:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 16)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 16))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertNotIn("111111", eng.watching)


class SentCancelTest(unittest.TestCase):
    def test_buy_then_cancel_before_ub_lists_it(self):
        io = FakeIO()
        policies = {"A": _pol(end="14:00:00", cancel_unfilled_at="13:15:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 14, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 14, 50))  # 매수 → _sent 에만, ub 미갱신
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        self.assertNotIn(norm("B_111111"), io.ub)
        eng.step(_at(13, 15))  # cancel_unfilled_at — _sent 주문도 취소 대상
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0][2], "111111")
        self.assertEqual(eng._sent, {})
        self.assertEqual(eng._sent_info, {})
        self.assertEqual(io.day_rows()[0]["st1"], "cancelled")


class RefreshFailBeforeFinishTest(unittest.TestCase):
    def test_fail_from_10min_before_finish_quits_at_finish_plus_5(self):
        notified = []
        io = FakeIO()
        io.bf = io.sf = io.ub = io.us = io.trad = None  # refresh 계속 실패
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 40)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        t = _at(13, 40)  # finish 10분 전부터 실패
        while t < _at(13, 54):
            eng.step(t)
            self.assertFalse(eng.done)
            t += timedelta(minutes=1)
        eng.step(_at(13, 54))  # finish+4분 — 아직 안 끝남
        self.assertFalse(eng.done)
        eng.step(_at(13, 55))  # finish+5분 — 경고 1회 + done
        self.assertTrue(eng.done)
        self.assertEqual(len(notified), 1)
        self.assertIn("⚠", notified[0])


class SentOriginalNoTest(unittest.TestCase):
    def test_cancel_uses_original_padded_no(self):
        io = FakeIO()
        io.buy_res = {"111111": {"order_no": "0000139", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(end="14:00:00", cancel_unfilled_at="13:15:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 14, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 14, 50))
        self.assertEqual(eng._sent_info,
                         {norm("0000139"): ("111111", "A", "0000139")})
        eng.step(_at(13, 15))
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertEqual(cancels, [("cancel", "0000139", "111111")])
        self.assertEqual(eng._sent, {})
        self.assertEqual(eng._sent_info, {})
        self.assertEqual(io.day_rows()[0]["st1"], "cancelled")


class ClosePartialTradableTest(unittest.TestCase):
    def test_close_markets_tradable_only_and_next_wheel_sells_rest(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50주 지정가
        self.assertEqual(eng.tp_sold.get("111111"), 50)
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        io.trad = {"111111": 20}  # 정리 시점 매도가능 20주
        eng.step(_at(13, 45))  # 정리: 익절 취소 + 시장가 20주
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 50, 8320),
                                 ("sell", "111111", 20, None)])
        self.assertEqual(eng.tp_sold.get("111111"), 20)
        io.trad = {"111111": 50}  # 다음 바퀴 매도가능 50·체결 50
        eng.step(_at(13, 46))  # 남은 30주 시장가
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells[-1], ("sell", "111111", 30, None))
        self.assertEqual(eng.tp_sold.get("111111"), 50)


class PendingCancelTest(unittest.TestCase):
    def test_cancel_fail_retries_and_blocks_done(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}})
        policies = {"A": _pol(cancel_unfilled_at="13:15:00")}
        eng = we.Engine(E, URL, [], policies, io,
                        FakeClock(_at(13, 15)),
                        max_slots=5, finish_at="13:15:00", tp_price=_tp)
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=[False, True]):
            eng.step(_at(13, 15))  # 취소 실패 → 대기 등록, done 안 됨
            self.assertIn(norm("U1"), eng._pending_cancel)
            self.assertEqual(io.day_rows()[0]["st1"], "submitted")
            self.assertEqual(len(eng.stats["errors"]), 1)
            self.assertFalse(eng.done)
            eng.step(_at(13, 15, 31))  # 새 조회 바퀴에 재시도 성공 → cancelled, done
            self.assertEqual(eng._pending_cancel, {})
            self.assertEqual(io.day_rows()[0]["st1"], "cancelled")
            self.assertEqual(len(eng.stats["errors"]), 1)
            self.assertTrue(eng.done)


class ClosedTradableNoneTest(unittest.TestCase):
    def test_none_skips_then_next_wheel_markets(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        io.trad = {"111111": 20}
        eng.step(_at(13, 45))  # 정리: 시장가 20, 남은 30
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(len(sells), 2)
        self.assertEqual(eng.tp_sold.get("111111"), 20)
        with patch.object(io, "tradable", side_effect=[{"111111": 50}, None,
                                                       {"111111": 50}, {"111111": 50}]):
            eng.step(_at(13, 46))  # tradable None → 시장가 없음
            self.assertEqual([c for c in io.calls if c[0] == "sell"], sells)
            self.assertEqual(eng.tp_sold.get("111111"), 20)
            eng.step(_at(13, 47))  # 다음 바퀴 → 남은 30 시장가
        sells2 = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells2[-1], ("sell", "111111", 30, None))
        self.assertEqual(eng.tp_sold.get("111111"), 50)


class CloseTpSoldZeroTest(unittest.TestCase):
    def test_tradable_zero_resets_then_next_wheel_markets_full(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        self.assertEqual(eng.tp_sold.get("111111"), 50)
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        io.trad = {"111111": 0}
        eng.step(_at(13, 45))  # 정리: tradable 0 → 시장가 없음, tp_sold 0
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(len(sells), 1)  # 익절만
        self.assertEqual(eng.tp_sold.get("111111"), 0)
        io.trad = {"111111": 50}
        eng.step(_at(13, 46))  # 다음 바퀴 → 시장가 50
        sells2 = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells2[-1], ("sell", "111111", 50, None))
        self.assertEqual(eng.tp_sold.get("111111"), 50)


class BuyDeadlineRecheckTest(unittest.TestCase):
    def test_clock_past_deadline_after_pre_buy_no_order(self):
        clk = FakeClock(_at(13, 29, 50))
        io = FakeIO()

        def pre_buy(c, now):
            clk.set(_at(13, 30, 1))  # 같은 바퀴 안에서 마감 넘김
            return True, None, False

        policies = {"A": _pol(end="13:30:00", pre_buy=pre_buy)}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io, clk,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 29, 50))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertNotIn("111111", eng.watching)
        self.assertEqual(eng.stats["ordered"], [])


class RetryFreshOnlyTest(unittest.TestCase):
    def test_cache_wheel_no_cancel_retry(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}})
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [], policies, io,
                        FakeClock(_at(13, 15)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng._pending_cancel[norm("U1")] = ("U1", "111111")
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=[False, True]) as cc:
            eng.step(_at(13, 15))  # 새 조회 → 재시도했으나 미확인, 대기 유지
            self.assertEqual(cc.call_count, 1)
            self.assertIn(norm("U1"), eng._pending_cancel)
            eng.step(_at(13, 15, 10))  # 캐시 바퀴 → 재호출 없음
            self.assertEqual(cc.call_count, 1)
            self.assertIn(norm("U1"), eng._pending_cancel)
            eng.step(_at(13, 15, 31))  # 새 조회 → 재시도 성공
            self.assertEqual(cc.call_count, 2)
            self.assertEqual(eng._pending_cancel, {})
            self.assertEqual(io.day_rows()[0]["st1"], "cancelled")


class RetryCancelFillRecheckTest(unittest.TestCase):
    def test_retry_ok_new_fill_no_cancel_tp_sells(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}},
                    trad={"111111": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [], policies, io,
                        FakeClock(_at(13, 15)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng._pending_cancel[norm("U1")] = ("U1", "111111")
        bf_new = {"U1": {"qty": 10, "price": 8000}}
        with patch.object(io, "fills", side_effect=[{}, {}, bf_new]):
            with patch.object(we.chase_engine, "cancel_confirmed",
                              return_value=True):
                eng.step(_at(13, 15))
        self.assertEqual(eng._pending_cancel, {})
        self.assertFalse(eng._need_fill_recheck)
        r = io.day_rows()[0]
        self.assertNotEqual(r["st1"], "cancelled")
        self.assertEqual((r["st1"], r["fq1"]), ("filled", 10))
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 10, 8320)])

    def test_retry_ok_fills_none_defers_until_next_refresh(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}})
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [], policies, io,
                        FakeClock(_at(13, 15)),
                        max_slots=5, finish_at="13:15:00", tp_price=_tp)
        eng._pending_cancel[norm("U1")] = ("U1", "111111")
        with patch.object(we.chase_engine, "cancel_confirmed",
                          return_value=True) as cc:
            with patch.object(io, "fills", side_effect=[{}, {}, None]):
                eng.step(_at(13, 15))
            self.assertEqual(cc.call_count, 1)
            self.assertTrue(eng._need_fill_recheck)
            self.assertEqual(eng._pending_cancel, {})
            self.assertEqual(io.day_rows()[0]["st1"], "submitted")  # st1 손대지 않음
            self.assertFalse(eng.done)
            eng.step(_at(13, 15, 31))  # 다음 새 조회에서 정리
            self.assertEqual(cc.call_count, 1)  # 같은 취소 다시 안 보냄
            self.assertFalse(eng._need_fill_recheck)
            self.assertEqual(io.day_rows()[0]["st1"], "cancelled")
            self.assertTrue(eng.done)


class FillRecheckBuyBlockTest(unittest.TestCase):
    def test_touch_while_recheck_no_order_then_orders(self):
        io = FakeIO(rows=[_row("999999", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "999999", "oso_qty": 10}})
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng._pending_cancel[norm("U1")] = ("U1", "999999")
        eng.state.update_px("111111", 5000)
        with patch.object(we.chase_engine, "cancel_confirmed",
                          return_value=True):
            with patch.object(io, "fills", side_effect=[{}, {}, None]):
                eng.step(_at(13, 5))  # 재확인 대기 시작 — 닿아도 주문 없음
        self.assertTrue(eng._need_fill_recheck)
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertIn("111111", eng.watching)
        eng.step(_at(13, 5, 31))  # 재확인 끝 — 같은 닿음에 주문
        self.assertFalse(eng._need_fill_recheck)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])


class FinishLeftoverRecheckTest(unittest.TestCase):
    def test_finish_recheck_reruns_leftover_with_new_fill(self):
        notified = []
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}},
                    trad={"111111": 0})
        policies = {"A": _pol(tp_mult=1.04)}
        eng = we.Engine(E, URL, [], policies, io,
                        FakeClock(_at(13, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng._pending_cancel[norm("U1")] = ("U1", "111111")
        with patch.object(we.chase_engine, "cancel_confirmed",
                          return_value=True):
            with patch.object(io, "fills", side_effect=[{}, {}, None]):
                eng.step(_at(13, 50))  # finish 바퀴에 재확인 대기 — 잔량 빈 채로 finish
        self.assertTrue(eng._need_fill_recheck)
        self.assertTrue(eng.finished_leftover)
        self.assertEqual(eng.stats["leftover"], [])
        self.assertFalse(eng.done)
        io.bf = {"U1": {"qty": 4, "price": 8000}}
        eng.step(_at(13, 50, 31))  # 다음 refresh 체결 4주 — 잔량 보고 갱신
        self.assertFalse(eng._need_fill_recheck)
        self.assertEqual(io.day_rows()[0]["st1"], "partial")
        self.assertIn(("111111", 4), eng.stats["leftover"])
        self.assertEqual(len(notified), 1)  # 바뀐 잔량 1회만 알림
        eng._finish_leftover()  # 같은 잔량 재실행 — 알림 중복 없음
        self.assertEqual(len(notified), 1)
        self.assertIn(("111111", 4), eng.stats["leftover"])


class MaxOrdersLedgerTest(unittest.TestCase):
    def test_ledger_order_counts_toward_cap(self):
        io = FakeIO(rows=[_row("999999", ord1="X1")])
        policies = {"A": _pol(max_orders=1)}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertIn("111111", eng.watching)


class SellOrd2UntouchedTest(unittest.TestCase):
    def test_close_market_appends_sell_ord_only(self):
        io = FakeIO(rows=[_row("111111", q1=50, sell_ord="S1", sell_ord2="S2")],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 45)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 45))
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 50, None)])
        r = io.day_rows()[0]
        self.assertEqual(r["sell_ord"], "S1,S1_111111")
        self.assertEqual(r["sell_ord2"], "S2")


class RestartTpInitTest(unittest.TestCase):
    def test_bound_tp_qty_skips_tp_sell(self):
        io = FakeIO(rows=[_row("111111", q1=10, sell_ord="S1", tp_price=5200,
                               sell_status="tp_open")],
                    bf={"B_111111": {"qty": 10, "price": 5000}},
                    us={"S1": {"ticker": "111111", "oso_qty": 10}})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "sell"], [])
        self.assertEqual(eng.tp_sold.get("111111"), 10)


class CloseSellFillRefreshTest(unittest.TestCase):
    def test_close_uses_fresh_sell_fills(self):
        io = FakeIO(rows=[_row("111111", q1=10, sell_ord="S1", tp_price=5200,
                               sell_status="tp_open")],
                    bf={"B_111111": {"qty": 10, "price": 5000}},
                    us={"S1": {"ticker": "111111", "oso_qty": 10}},
                    trad={"111111": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 45)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        bf = {"B_111111": {"qty": 10, "price": 5000}}
        sf_fresh = {"S1": {"qty": 4, "price": 5200}}
        with patch.object(io, "fills", side_effect=[bf, {}, bf, sf_fresh]):
            eng.step(_at(13, 45))
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 6, None)])


class CloseBatchQueryTest(unittest.TestCase):
    def test_two_rows_one_tradable_query(self):
        io = FakeIO(rows=[_row("111111", q1=10), _row("222222", q1=10)],
                    bf={"B_111111": {"qty": 10, "price": 5000},
                        "B_222222": {"qty": 10, "price": 5000}},
                    trad={"111111": 10, "222222": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111"), _cand("222222")], policies, io,
                        FakeClock(_at(13, 44, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 44, 50))  # 조회 + 익절 2건
        n = [0]
        orig = io.tradable

        def counting():
            n[0] += 1
            return orig()

        io.tradable = counting
        eng.step(_at(13, 45))  # 캐시 바퀴 정리 → tradable 1번
        self.assertEqual(n[0], 1)


class FinishLeftoverDoneRefreshTest(unittest.TestCase):
    def test_sell_fill_before_late_end_clears_leftover_at_done(self):
        notified = []
        io = FakeIO(rows=[_row("111111", q1=10, ord1="B1")],
                    bf={"B1": {"qty": 4, "price": 8000}},
                    trad={"111111": 4})
        policies = {"A": _pol(end="13:30:00", tp_mult=1.04),
                    "B": _pol(end="14:30:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B")],
                        policies, io, FakeClock(_at(13, 50)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.step(_at(13, 50))
        self.assertIn(("111111", 4), eng.stats["leftover"])
        self.assertFalse(eng.done)
        r = io.day_rows()[0]
        io.sf[norm(r["sell_ord"])] = {"qty": 4, "price": 8320}
        eng.step(_at(14, 30))
        self.assertTrue(eng.done)
        self.assertNotIn("111111", [t for t, _q in eng.stats["leftover"]])


class ClosePendingRetryTest(unittest.TestCase):
    def test_close_tradable_none_retries_next_fresh_wheel(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 50, 8320)])
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 44, 50))  # 정리 직전 fresh
        with patch.object(io, "tradable", return_value=None):
            eng.step(_at(13, 45))  # 정리(cache): 익절취소 확인, tradable None
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertEqual(len(cancels), 1)  # 익절 취소 확인
        self.assertEqual(cancels[0][1], r["sell_ord"])
        self.assertEqual(len([c for c in io.calls if c[0] == "sell"]), 1)  # 시장가 없음
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        self.assertFalse(eng.done)
        with patch.object(io, "tradable",
                          side_effect=[{"111111": 50}, None]):
            eng.step(_at(13, 50))  # finish 바퀴 재시도도 실패 → done 안 됨
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        self.assertFalse(eng.done)
        self.assertEqual(len([c for c in io.calls if c[0] == "sell"]), 1)
        eng.step(_at(13, 51))  # 다음 refresh 바퀴 정상 → 시장가 1번
        sells2 = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells2[-1], ("sell", "111111", 50, None))
        self.assertEqual(len(sells2), 2)
        self.assertEqual(eng._close_pending, {})
        self.assertEqual(eng.tp_sold.get("111111"), 50)
        eng.step(_at(13, 52))  # 이후 이중 매도 없음
        self.assertEqual([c for c in io.calls if c[0] == "sell"], sells2)


class CloseUnconfirmedPendingTest(unittest.TestCase):
    def test_tp_cancel_unconfirmed_stays_pending_then_markets(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 44, 50))  # 정리 직전 fresh
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=[False, True]):
            eng.step(_at(13, 45))  # 정리(cache): 취소 미확인 → 대기
            self.assertEqual(eng._close_pending, {"A": "13:45"})
            self.assertEqual(len([c for c in io.calls if c[0] == "sell"]), 1)
            self.assertTrue(any("미확인" in e for e in eng.stats["errors"]))
            eng.step(_at(13, 46))  # 다음 fresh: 취소 확인 → 시장가 1번
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells[-1], ("sell", "111111", 50, None))
        self.assertEqual(len(sells), 2)
        self.assertEqual(eng._close_pending, {})


class CloseFreshUsTest(unittest.TestCase):
    def test_prev_wheel_tp_in_fresh_us_gets_cancelled(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        tp_ord = r["sell_ord"]
        eng.step(_at(13, 44, 50))  # fresh, us 빈 캐시
        self.assertEqual(eng.us, {})
        io.us = {norm(tp_ord): {"ticker": "111111", "oso_qty": 50}}  # broker에만 있음(캐시와 별 객체)
        eng.step(_at(13, 45))  # 정리(cache): 새 us로 취소 호출
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertIn(tp_ord, [c[1] for c in cancels])
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells[-1], ("sell", "111111", 50, None))


class CloseRetryMktSkipTest(unittest.TestCase):
    def test_marketed_ticker_skipped_on_retry(self):
        io = FakeIO(rows=[_row("111111", q1=10), _row("222222", q1=10)],
                    bf={"B_111111": {"qty": 10, "price": 5000},
                        "B_222222": {"qty": 10, "price": 5000}},
                    trad={"111111": 10, "222222": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111"), _cand("222222")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 2건
        rows = {r["ticker"]: r for r in io.day_rows()}
        tp1, tp2 = rows["111111"]["sell_ord"], rows["222222"]["sell_ord"]
        io.us[norm(tp1)] = {"ticker": "111111", "oso_qty": 10}
        io.us[norm(tp2)] = {"ticker": "222222", "oso_qty": 10}
        eng.step(_at(13, 44, 50))  # fresh
        orig_cancel = io.cancel

        def fail_tp2(no, t):
            if norm(no) == norm(tp2):
                return False
            return orig_cancel(no, t)

        with patch.object(io, "cancel", side_effect=fail_tp2):
            eng.step(_at(13, 45))  # 111111 시장가, 222222 미확인 → 대기
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [("sell", "111111", 10, None)])
        eng.step(_at(13, 46))  # 재호출: 111111 다시 안 냄, 222222 시장가
        mkts2 = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts2, [("sell", "111111", 10, None),
                                 ("sell", "222222", 10, None)])
        self.assertEqual(eng._close_pending, {})


class CloseRetryMktCancelSkipTest(unittest.TestCase):
    def test_retry_skips_cancel_for_marketed_ticker(self):
        io = FakeIO(rows=[_row("111111", q1=10, sell_ord="TA", tp_price=5200,
                               sell_status="tp_open"),
                         _row("222222", q1=10, sell_ord="TB", tp_price=5200,
                               sell_status="tp_open")],
                    bf={"B_111111": {"qty": 10, "price": 5000},
                        "B_222222": {"qty": 10, "price": 5000}},
                    us={"TA": {"ticker": "111111", "oso_qty": 10},
                        "TB": {"ticker": "222222", "oso_qty": 10}},
                    trad={"111111": 10, "222222": 10})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111"), _cand("222222")], policies, io,
                        FakeClock(_at(13, 45)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        seen = []
        tb_n = [0]

        def fake_cc(api, no, t, side=None):
            seen.append((no, t))
            if norm(no) == "TB":
                tb_n[0] += 1
                return tb_n[0] > 1  # B 익절 취소 첫 호출만 미확인
            return True

        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=fake_cc):
            ok1 = eng._close_srcs({"A"}, io.day_rows(), "13:45")
        self.assertFalse(ok1)  # B 미확인 → False
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [("sell", "111111", 10, None)])  # A만 시장가
        mno = [o for o in io.day_rows()[0]["sell_ord"].split(",") if o != "TA"][0]
        n1 = len(seen)
        io.us = {norm(mno): {"ticker": "111111", "oso_qty": 10},  # 새 us에 A 시장가 미체결
                 "TB": {"ticker": "222222", "oso_qty": 10}}
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=fake_cc):
            ok2 = eng._close_srcs({"A"}, io.day_rows(), "13:45")
        self.assertTrue(ok2)
        phase2 = seen[n1:]
        self.assertTrue(any(norm(no) == "TB" for no, _t in phase2))  # B 취소 재시도
        self.assertEqual([t for _no, t in phase2 if t == "111111"], [])  # A cancel 없음
        mkts2 = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts2, [("sell", "111111", 10, None),
                                 ("sell", "222222", 10, None)])


class CloseFillsFallbackTest(unittest.TestCase):
    def test_buy_fills_none_uses_cache_and_markets(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 44, 50))  # 직전 fresh — self.bf 캐시
        self.assertIsNotNone(eng.bf)
        orig_fills = io.fills

        def fills_none_buy(side):
            if side == "buy":
                return None
            return orig_fills(side)

        with patch.object(io, "fills", side_effect=fills_none_buy):
            eng.step(_at(13, 45))  # 정리(cache): 익절취소 확인, fills buy None → 캐시 사용
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(len(mkts), 1)
        self.assertEqual(mkts[0][1:3], ("111111", 50))
        self.assertFalse(any("매수 체결 조회 실패 — 시장가 안 냄" in e
                             for e in eng.stats["errors"]))
        self.assertEqual(eng._close_pending, {"A": "13:45"})  # 캐시 사용 → 완료로 안 침
        eng.step(_at(13, 45, 2))  # 2초 뒤 fills 정상 → pending 비고 추가 시장가 없음
        mkts2 = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts2, mkts)  # 이미 낸 종목 중복 없음
        self.assertEqual(eng._close_pending, {})


class CloseCacheMissingFillTest(unittest.TestCase):
    def test_cache_missing_fill_stays_pending_then_markets(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # fresh — bf 캐시(체결 0)
        self.assertEqual(eng.bf, {})
        eng.step(_at(13, 44, 50))  # 직전 fresh — 캐시 유지
        io.bf = {"B_111111": {"qty": 50, "price": 8000}}  # 캐시 이후 새 체결 50주
        orig_fills = io.fills

        def fills_none_buy(side):
            if side == "buy":
                return None
            return orig_fills(side)

        with patch.object(io, "fills", side_effect=fills_none_buy):
            eng.step(_at(13, 45))  # 정리(cache): buy None → 캐시(0주) 사용
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [])  # 시장가 없음
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        with patch.object(io, "fills", side_effect=fills_none_buy):
            eng.step(_at(13, 50))  # finish 바퀴도 실패 → done 안 됨
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        self.assertFalse(eng.done)
        self.assertEqual([c for c in io.calls if c[0] == "sell" and c[3] is None], [])
        eng.step(_at(13, 50, 2))  # 2초 뒤 fills 정상 → 시장가 50주
        mkts2 = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts2, [("sell", "111111", 50, None)])
        self.assertEqual(eng._close_pending, {})
        eng.step(_at(13, 51))  # 이후 done 가능
        self.assertTrue(eng.done)


class CloseFillsNoCacheTest(unittest.TestCase):
    def test_buy_fills_none_without_cache_blocks(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50, fresh — 캐시 생김
        eng.bf = None  # 캐시 없음 시뮬레이션
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        orig_fills = io.fills

        def fills_none_buy(side):
            if side == "buy":
                return None
            return orig_fills(side)

        with patch.object(io, "fills", side_effect=fills_none_buy):
            ok = eng._close_srcs({"A"}, io.day_rows(), "13:45")
        self.assertFalse(ok)
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [])
        self.assertTrue(any("매수 체결 조회 실패 — 시장가 안 냄" in e
                            for e in eng.stats["errors"]))
        # False → step 흐름에선 _close_pending 남음: retry 경로에서도 pop 안 됨
        eng._close_pending = {"A": "13:45"}
        eng._fresh = True
        eng._close_try_at = None
        with patch.object(io, "fills", side_effect=fills_none_buy):
            eng._retry_pending_close(_at(13, 45, 1))
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        mkts2 = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts2, [])


class ClosePendingFastRetryTest(unittest.TestCase):
    def test_refresh_fail_still_retries_after_2s_not_after_1s(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 44, 50))  # 직전 fresh
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=[False, True]) as cc:
            eng.step(_at(13, 45))  # 첫 정리: 취소 미확인 → 대기
            self.assertEqual(eng._close_pending, {"A": "13:45"})
            self.assertEqual(cc.call_count, 1)
            self.assertEqual(len([c for c in io.calls if c[0] == "sell"]), 1)
            eng.step(_at(13, 45, 1))  # 1초 뒤: 재시도 안 함
            self.assertEqual(cc.call_count, 1)
            self.assertEqual(len([c for c in io.calls if c[0] == "sell"]), 1)
            self.assertEqual(eng._close_pending, {"A": "13:45"})
            # 2초 뒤: refresh 실패해도 재시도 → 시장가
            eng.state.set_poke()  # fresh 강제 → unfilled buy None 으로 실패
            orig_unfilled = io.unfilled

            def unfilled_fail_buy(side):
                if side == "buy":
                    return None
                return orig_unfilled(side)

            with patch.object(io, "unfilled", side_effect=unfilled_fail_buy):
                eng.step(_at(13, 45, 2))
            self.assertEqual(cc.call_count, 2)
            sells = [c for c in io.calls if c[0] == "sell"]
            self.assertEqual(sells[-1], ("sell", "111111", 50, None))
            self.assertEqual(len(sells), 2)
            self.assertEqual(eng._close_pending, {})


class CloseTradableNoneStillBlocksTest(unittest.TestCase):
    def test_tradable_none_blocks_despite_cache(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        policies = {"A": _pol(tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", qty=50)], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # 익절 50
        r = io.day_rows()[0]
        io.us[norm(r["sell_ord"])] = {"ticker": "111111", "oso_qty": 50}
        eng.step(_at(13, 44, 50))  # fresh — trad 캐시 생김
        self.assertIsNotNone(eng.trad)
        with patch.object(io, "tradable", return_value=None):
            eng.step(_at(13, 45))  # 정리(cache): tradable None → 차단
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [])
        self.assertEqual(eng._close_pending, {"A": "13:45"})
        self.assertTrue(any("매도가능 조회 실패 — 시장가 안 냄" in e
                            for e in eng.stats["errors"]))


class IocFakeIO(FakeIO):
    """IOC 테스트용 — buy 가 ioc 키워드를 받는다."""

    def buy(self, t, qty, price, ioc=False):
        self.calls.append(("buy", t, qty, price, ioc))
        return dict(self.buy_res.get(t) or
                    {"order_no": f"B_{t}", "status": "submitted", "message": ""})


class IocRepeatTest(unittest.TestCase):
    def test_partial_fill_resends_remainder_and_merges_ord1(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True, tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertIn("111111", eng.watching)
        io.bf = {"A": {"qty": 6, "price": 4900}}
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        eng.step(_at(13, 5, 31))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True),
                          ("buy", "111111", 4, 5000, True)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")
        io.bf["B"] = {"qty": 4, "price": 4950}
        eng.step(_at(13, 6, 2))
        r = io.day_rows()[0]
        self.assertEqual(r["fq1"], 10)
        self.assertEqual(r["fp1"], 4920.0)

    def test_no_resend_before_fresh_refresh(self):
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)
        eng.step(t0 + timedelta(seconds=0.5))  # 확정 전 — 재송신 없음
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)

    def test_zero_fill_frees_slot_and_cancels_row(self):
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True, tp_mult=1.04)}
        cands = [_cand("111111", "A")] + [_cand(t, "A") for t in
                                          ("222222", "333333", "444444")]
        eng = we.Engine(E, URL, cands, policies, io, FakeClock(_at(13, 5)),
                        max_slots=3, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        eng.state.update_px("111111", 6000)
        for t in ("222222", "333333", "444444"):
            eng.state.update_px(t, 5000)
        eng.step(_at(13, 5, 31))
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual([b[1] for b in buys],
                         ["111111", "222222", "333333", "444444"])
        by_t = {r["ticker"]: r for r in io.day_rows()}
        self.assertEqual(by_t["111111"]["st1"], "cancelled")

    def test_day_budget_caps_first_ioc_qty(self):
        with patch.dict(os.environ, {"MAX_ORDER_AMOUNT": "100000000"}):
            io = IocFakeIO(rows=[_row("999999", src="H", q1=400, e1=10000,
                                      ord1="H1", st1="submitted")])
            policies = {"H": _pol(), "A": _pol(ioc=True)}
            eng = we.Engine(E, URL, [_cand("111111", "A", limit=10000, qty=600)],
                            policies, io, FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            day_budget=9_000_000)
            eng.state.update_px("111111", 10000)
            eng.step(_at(13, 5))
            self.assertEqual([c for c in io.calls if c[0] == "buy"],
                             [("buy", "111111", 500, 10000, True)])

    def test_repeats_ignore_max_orders(self):
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True, max_orders=2)}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        times = [_at(13, 5), _at(13, 5, 31), _at(13, 6, 2), _at(13, 6, 33)]
        for i, now in enumerate(times, start=1):
            io.buy_res = {"111111": {"order_no": f"A{i}", "status": "submitted",
                                      "message": ""}}
            eng.step(now)
            io.bf[f"A{i}"] = {"qty": 2, "price": 4900}
        buys1 = [c for c in io.calls if c[0] == "buy" and c[1] == "111111"]
        self.assertEqual(len(buys1), 4)  # 첫 송신 + 재송신 3번
        self.assertEqual(eng._src_n["A"], 1)
        eng.state.update_px("111111", 6000)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 7, 4))
        buys2 = [c for c in io.calls if c[0] == "buy" and c[1] == "222222"]
        self.assertEqual(len(buys2), 1)

    def test_tp_and_close_use_merged_fill_qty(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True, tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=50)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        io.bf = {"A": {"qty": 30, "price": 8000}}
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        eng.step(_at(13, 5, 31))
        io.bf["B"] = {"qty": 20, "price": 8000}
        eng.step(_at(13, 6, 2))
        tps = [c for c in io.calls if c[0] == "sell" and c[3] == 8320]
        self.assertEqual(sum(c[2] for c in tps), 50)
        r = io.day_rows()[0]
        for o in r["sell_ord"].split(","):
            io.us[norm(o)] = {"ticker": "111111", "oso_qty": 50}
        io.trad = {"111111": 50}
        eng.step(_at(13, 45))
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [("sell", "111111", 50, None)])

    def test_non_ioc_default_buys_with_three_args(self):
        io = FakeIO()  # buy(t, qty, price) 3인자만 — 키워드 오면 TypeError
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])


class IocSettleTest(unittest.TestCase):
    def test_settle_delay_blocks_early_resend(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True, tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=50)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 50, 5000, True)])
        eng.state.set_poke()  # 0.5초 뒤 강제 조회 — 체결 0 이어도 확정 전
        eng.step(t0 + timedelta(seconds=0.5))
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        self.assertEqual(io.day_rows()[0]["st1"], "submitted")
        io.bf = {"A": {"qty": 30, "price": 4900}}
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        eng.step(t0 + timedelta(seconds=2.5))  # 확정 조회 — 남은 20만 재송신
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 50, 5000, True),
                          ("buy", "111111", 20, 5000, True)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_inflight_poke_forces_refresh(self):
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        n = [0]
        orig = io.fills

        def counting(side):
            n[0] += 1
            return orig(side)

        io.fills = counting
        eng.state.update_px("111111", 6000)  # 감시 이탈 — 재송신 없이 조회만 확인
        eng.step(_at(13, 5, 10))  # 캐시 바퀴지만 inflight 확정 전이라 poke
        self.assertGreater(n[0], 0)
        self.assertEqual(eng._last_fresh_at, _at(13, 5, 10))

    def test_no_tp_src_zero_fill_keeps_submitted(self):
        io = IocFakeIO()
        policies = {"H": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "H")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        eng.state.update_px("111111", 6000)
        eng.step(_at(13, 5, 31))  # 확정 조회 — 체결 0 이어도 tp 없는 src 는 손대지 않음
        self.assertEqual(io.day_rows()[0]["st1"], "submitted")
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)

    def test_restart_appends_ord1_without_record(self):
        make_calls = []

        def make_row(c, no, st):
            make_calls.append((c["ticker"], no))
            return {"ticker": c["ticker"], "src": c["src"], "ord1": no,
                    "st1": st}

        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True, make_row=make_row)}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertIn("111111", eng._ioc_last)  # 재시작 시 원장 행으로 채움
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)  # 확정 전 — 재송신 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        eng.step(t0 + timedelta(seconds=31))  # 확정 조회 — 반복 경로로 덧붙임
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertEqual(make_calls, [])
        self.assertEqual([c for c in io.calls if c[0] == "record"], [])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")


class IocStartupBudgetTest(unittest.TestCase):
    def test_restart_blocks_new_spend_until_settled(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        policies = {"A": _pol(ioc=True)}
        t0 = _at(13, 5)
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "A")],
                        policies, io, FakeClock(t0),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        day_budget=100_000)
        self.assertEqual(eng._ioc_startup, {"111111"})
        eng.state.update_px("222222", 5000)
        eng.step(t0)  # 확정 전 — 다른 종목 닿아도 매수 0
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        eng.state.set_poke()
        eng.step(t0 + timedelta(seconds=2))  # 2초 뒤 조회 — 확정 후 매수
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "222222", 10, 5000, True)])
        self.assertEqual(eng._ioc_startup, set())


class BuyCancelAggFillTest(unittest.TestCase):
    def test_cancel_with_other_leg_filled_keeps_row(self):
        io = FakeIO(rows=[_row("111111", ord1="A,B", st1="submitted")],
                    bf={"A": {"qty": 4, "price": 4900}})
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))  # bf 로드
        eng._buy_cancel_ok("B", "111111")  # B 취소 확인 — A 체결 4주 있음
        by_t = {r["ticker"]: r for r in io.day_rows()}
        self.assertEqual(by_t["111111"]["st1"], "submitted")
        self.assertEqual([c for c in io.calls if c[0] == "update"], [])


class IocSendClockTest(unittest.TestCase):
    def test_first_send_stamps_post_pre_buy_clock(self):
        clk = FakeClock(_at(13, 5))
        io = IocFakeIO()

        def pre_buy(c, now):
            clk.set(now + timedelta(seconds=3))
            return True, None, False

        policies = {"A": _pol(ioc=True, pre_buy=pre_buy)}
        eng = we.Engine(E, URL, [_cand("111111", "A")], policies, io, clk,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertEqual(eng._ioc_last["111111"], _at(13, 5, 3))
        self.assertEqual(eng._sent[norm("B_111111")], _at(13, 5, 3))


class IocRepeatDeadlineTest(unittest.TestCase):
    def test_repeat_past_deadline_no_buy(self):
        clk = FakeClock(_at(13, 29, 50))
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        policies = {"A": _pol(ioc=True, end="13:30:00")}
        eng = we.Engine(E, URL, [_cand("111111", "A")], policies, io, clk,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 29, 50)
        eng.step(t0)  # 확정 전 — 재송신 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        orig_budget = eng._budget_qty

        def budget_and_advance(c, want):
            clk.set(_at(13, 30, 1))  # 같은 바퀴 안에서 마감 넘김
            return orig_budget(c, want)

        with patch.object(eng, "_budget_qty", side_effect=budget_and_advance):
            eng.state.set_poke()
            eng.step(t0 + timedelta(seconds=2))  # 확정 조회 + 마감 지남 — buy 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertNotIn("111111", eng.watching)


class IocRepeatSlotTest(unittest.TestCase):
    def test_two_zero_fill_repeats_one_wheel_one_buy(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted"),
                            _row("222222", "A", ord1="B", st1="submitted")])
        policies = {"A": _pol(ioc=True)}
        t0 = _at(13, 5)
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "A")],
                        policies, io, FakeClock(t0),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.state.update_px("222222", 5000)
        eng.step(t0)  # 확정 전 — 재송신 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        eng.step(t0 + timedelta(seconds=31))  # 확정 — 같은 바퀴에 둘 다 닿음
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0][1], "111111")
        self.assertIn("222222", eng.watching)  # 자리 막힘 — 감시 유지


class BudgetRowQtyTest(unittest.TestCase):
    def test_reduced_qty_recorded_in_row(self):
        io = FakeIO()
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        day_budget=25_000)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 5, 5000)])
        self.assertEqual(io.day_rows()[0]["q1"], 5)
        self.assertEqual(eng.cands["111111"]["qty"], 10)  # 원본 그대로


class IocFailTest(unittest.TestCase):
    def test_first_send_rejected_ends_today(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "", "status": "rejected",
                                 "message": "거부"}}
        policies = {"A": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)
        eng.step(t0 + timedelta(seconds=0.5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertEqual([c for c in io.calls if c[0] == "record"], [])
        self.assertNotIn("111111", eng.watching)

    def test_repeat_rejected_blocks_next_cached_wheel(self):
        clk = FakeClock(_at(13, 5))
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        policies, io, clk,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)  # 첫 송신 성공
        io.bf = {"A": {"qty": 6, "price": 4900}}
        io.buy_res = {"111111": {"order_no": "", "status": "rejected",
                                 "message": "거부"}}
        t1 = t0 + timedelta(seconds=31)
        clk.set(t1)
        eng.step(t1)  # 확정 조회 — 반복 송신 거부
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True),
                          ("buy", "111111", 4, 5000, True)])
        self.assertEqual(eng._ioc_last["111111"], t1)
        clk.set(t1 + timedelta(seconds=0.5))
        eng.step(t1 + timedelta(seconds=0.5))  # 새 조회 없음 — buy 안 부름
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 2)
        self.assertIn("111111", eng.watching)  # 감시는 유지


_CAP_ENV = {"MAX_ORDER_AMOUNT": "5000000"}
_CAP_QTY = 21083
_CAP_LIMIT = 255  # 21083 × 255 = 5,376,165 (2026-12-16 거부 실측값)
_CAP_FIRST = 5_000_000 // _CAP_LIMIT  # 19607


class OrderCapIocTest(unittest.TestCase):
    def test_first_send_capped_to_cap_qty(self):
        self.assertEqual(_CAP_QTY * _CAP_LIMIT, 5_376_165)
        notified = []
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True)}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111", "A", limit=_CAP_LIMIT,
                                           qty=_CAP_QTY)],
                            policies, io, FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            eng.state.update_px("111111", _CAP_LIMIT)
            eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 5_000_000 // _CAP_LIMIT,
                           _CAP_LIMIT, True)])
        self.assertEqual(len(notified), 1)
        self.assertIn("주문 상한으로 줄임", notified[0])
        self.assertIn("21,083주 5,376,165원 → 19,607주 4,999,785원",
                      notified[0])

    def test_repeat_send_capped_without_second_warn(self):
        notified = []
        io = IocFakeIO()
        policies = {"A": _pol(ioc=True)}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111", "A", limit=_CAP_LIMIT,
                                           qty=_CAP_QTY)],
                            policies, io, FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            eng.state.update_px("111111", _CAP_LIMIT)
            t0 = _at(13, 5)
            eng.step(t0)  # 첫 송신 19607주
            io.bf = {"B_111111": {"qty": 1000, "price": 250}}
            eng.step(t0 + timedelta(seconds=31))  # 남은 20083주 → 19607주 재송신
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", _CAP_FIRST, _CAP_LIMIT, True),
                                ("buy", "111111", _CAP_FIRST, _CAP_LIMIT, True)])
        self.assertEqual(len(notified), 1)  # 종목별 1회


class OrderCapLimitTest(unittest.TestCase):
    def test_limit_buy_capped_and_row_uses_capped_qty(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol()}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111", "A", limit=_CAP_LIMIT,
                                           qty=_CAP_QTY)],
                            policies, io, FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            eng.state.update_px("111111", _CAP_LIMIT)
            eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", _CAP_FIRST, _CAP_LIMIT)])
        self.assertEqual(io.day_rows()[0]["q1"], _CAP_FIRST)
        self.assertEqual(eng.cands["111111"]["qty"], _CAP_QTY)  # 원본 그대로


class OrderCapStartWarnTest(unittest.TestCase):
    def test_run_warns_once_when_over_cap(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol(end="13:30:00")}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111", "A", limit=_CAP_LIMIT,
                                           qty=_CAP_QTY),
                                     _cand("222222", "A")],
                            policies, io, FakeClock(_at(14, 0)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                eng.run()
        warns = [m for m in notified
                 if "종목당 금액 > 주문 1건 상한" in m]
        self.assertEqual(len(warns), 1)
        self.assertIn("111111", warns[0])
        self.assertIn("5,376,165", warns[0])
        self.assertEqual(len(notified), 2)  # 시작 경고 + 종료 요약

    def test_run_silent_when_all_under_cap(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol(end="13:30:00")}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "A")],
                            policies, io, FakeClock(_at(14, 0)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                eng.run()
        self.assertEqual([m for m in notified
                          if "종목당 금액 > 주문 1건 상한" in m], [])
        self.assertEqual(len(notified), 1)  # 종료 요약만


class BuyRejectedAlertTest(unittest.TestCase):
    def test_rejected_notifies_fail_once_per_message(self):
        notified = []
        io = FakeIO()
        msg = "주문금액 상한 초과: 5,376,165 > MAX_ORDER_AMOUNT=5,000,000"
        io.buy_res = {"111111": {"order_no": "", "status": "rejected",
                                 "message": msg}}
        policies = {"A": _pol()}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                            FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))  # 1차 거부
            eng.watching.add("111111")  # 같은 날 재시도 상황 재현
            eng.step(_at(13, 5, 1))  # 2차 같은 거부 — 알림 추가 없음
        self.assertEqual(len(notified), 1)
        self.assertTrue(notified[0].split("\n")[0].startswith(we.HEADLINE_FAIL))
        self.assertIn("매수 거부", notified[0])
        self.assertIn("111111", notified[0])
        self.assertEqual(len(eng.stats["errors"]), 2)  # errors 에는 둘 다 기록


class OrderCapPassthroughTest(unittest.TestCase):
    def test_under_cap_buys_full_qty_without_notify(self):
        notified = []
        io = FakeIO()
        policies = {"A": _pol()}
        with patch.dict(os.environ, _CAP_ENV):
            eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                            FakeClock(_at(13, 5)),
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        self.assertEqual(notified, [])


# --- 아래: 공용 이동분(MinuteState·LateOpens·Engine late·minute_close_before) ---


class MinuteStateTest(unittest.TestCase):
    """분별 종가 기억 — 분 경계·늦은 now·seed."""

    def test_rollover_freezes_prev_close(self):
        clock = FakeClock(_at(13, 3))
        st = we.MinuteState(clock)
        st.update_px("111111", 5210)
        clock.set(_at(13, 4, 10))
        st.update_px("111111", 5230)
        clock.set(_at(13, 4, 50))
        st.update_px("111111", 5240)  # 직전 분 마지막
        clock.set(_at(13, 5, 5))
        st.update_px("111111", 5190)
        clock.set(_at(13, 5, 40))
        st.update_px("111111", 5170)  # 같은 분 안 하락
        self.assertEqual(st.closes_before(_at(13, 5)), {"111111": 5240})
        self.assertEqual(st.closes_before(_at(13, 5, 50)), {"111111": 5240})

    def test_late_now_asks_older_minute(self):
        clock = FakeClock(_at(13, 3))
        st = we.MinuteState(clock)
        st.update_px("111111", 5210)
        clock.set(_at(13, 4, 10))
        st.update_px("111111", 5230)
        clock.set(_at(13, 5, 5))
        st.update_px("111111", 5190)
        # 다음 분 틱이 온 뒤 이전 분으로 물어도 그 분 시작 전 값
        self.assertEqual(st.closes_before(_at(13, 4, 30)), {"111111": 5210})

    def test_seed(self):
        clock = FakeClock(_at(13, 0, 30))
        st = we.MinuteState(clock)
        st.seed({"111111": 5260})
        self.assertEqual(st.snapshot_px(), {})  # last_px 에 없음
        self.assertEqual(st.closes_before(_at(13, 0, 45)), {})  # 같은 분엔 안 쓰임
        self.assertEqual(st.closes_before(_at(13, 1)), {"111111": 5260})  # 다음 분엔 쓰임
        clock.set(_at(13, 1, 10))
        st.update_px("111111", 5270)
        self.assertEqual(st.closes_before(_at(13, 2)), {"111111": 5270})  # 틱이 덮음

    def test_evicted_minute_returns_empty(self):
        clock = FakeClock(_at(13, 0, 10))
        st = we.MinuteState(clock)
        st.update_px("111111", 5210)
        clock.set(_at(13, 1, 10))
        st.update_px("111111", 5220)
        clock.set(_at(13, 2, 10))
        st.update_px("111111", 5230)
        clock.set(_at(13, 3, 10))
        st.update_px("111111", 5240)  # 4번째 분 → 13:00 버림
        self.assertEqual(st.closes_before(_at(13, 0, 30)), {})

    def test_missing_minute_still_returns_later(self):
        clock = FakeClock(_at(13, 0, 10))
        st = we.MinuteState(clock)
        st.update_px("111111", 5210)
        clock.set(_at(13, 2, 10))
        st.update_px("111111", 5230)  # 13:01 틱 없음
        self.assertEqual(st.closes_before(_at(13, 1, 30)), {"111111": 5210})


class GapBeforeTest(unittest.TestCase):
    """수신 공백 판정 — 직전 분 판정에 쓰이는 틱이 공백을 거쳤는지."""

    def _st(self, *times):
        clock = FakeClock(times[0])
        st = we.MinuteState(clock)
        for tm in times:
            clock.set(tm)
            st.update_px("1", 5120)
        return st

    def test_no_gap(self):
        st = self._st(_at(13, 4, 58), _at(13, 4, 59), _at(13, 5))
        self.assertFalse(st.gap_before(_at(13, 5)))

    def test_gap_inside_prev_minute(self):
        st = self._st(_at(13, 4, 10), _at(13, 4, 14), _at(13, 4, 59))
        self.assertTrue(st.gap_before(_at(13, 5)))

    def test_gap_across_minute_boundary(self):
        st = self._st(_at(13, 4, 58), _at(13, 5, 5), _at(13, 5, 9))
        self.assertTrue(st.gap_before(_at(13, 5, 10)))

    def test_gap_starting_this_minute(self):
        st = self._st(_at(13, 4, 59), _at(13, 5, 1), _at(13, 5, 10))
        self.assertFalse(st.gap_before(_at(13, 5, 10)))

    def test_gap_ended_two_minutes_ago(self):
        clock = FakeClock(_at(13, 2, 50))
        st = we.MinuteState(clock)
        st.update_px("1", 5120)
        clock.set(_at(13, 3))
        st.update_px("1", 5120)  # 10초 공백 기록
        tm = _at(13, 3)
        while tm < _at(13, 5):
            tm += timedelta(seconds=2)
            clock.set(tm)
            st.update_px("1", 5120)
        self.assertFalse(st.gap_before(_at(13, 5)))

    def test_gap_in_progress(self):
        st = self._st(_at(13, 4, 50))
        self.assertTrue(st.gap_before(_at(13, 5)))

    def test_no_tick_no_seed(self):
        st = we.MinuteState(FakeClock(_at(13, 5)))
        self.assertTrue(st.gap_before(_at(13, 5)))

    def test_seed_to_first_tick_gap(self):
        clock = FakeClock(_at(13, 0, 30))
        st = we.MinuteState(clock)
        st.seed({"1": 5110})
        clock.set(_at(13, 1, 10))
        st.update_px("1", 5120)
        self.assertTrue(st.gap_before(_at(13, 1, 10)))

    def test_many_gaps_keep_old_gap(self):
        clock = FakeClock(_at(13, 4, 58))
        st = we.MinuteState(clock)
        st.update_px("1", 5120)
        tm = _at(13, 5, 2)
        while tm <= _at(13, 5, 42):
            clock.set(tm)
            st.update_px("1", 5120)
            tm += timedelta(seconds=4)
        self.assertTrue(st.gap_before(_at(13, 5, 42)))


class FeedLagTest(unittest.TestCase):
    """체결시각 지연 — 늦은 틱도 수신 공백으로 본다."""

    def _feed(self, st, clock, now, hms20, t="1", px=5120):
        clock.set(now)
        p = {"item": t, "10": str(px)}
        if hms20 is not None:
            p["20"] = hms20
        line = "data: " + json.dumps({"channel": "0B", "payload": p})
        we.feed_line(st, line)

    @staticmethod
    def _hms(dt):
        return dt.strftime("%H%M%S")

    def test_on_time_ticks_no_gap(self):
        clock = FakeClock(_at(13, 4, 50))
        st = we.MinuteState(clock)
        tm = _at(13, 4, 50)
        for i in range(10):
            lag = 3 if i % 2 == 0 else 2
            self._feed(st, clock, tm, self._hms(tm - timedelta(seconds=lag)))
            tm += timedelta(seconds=1)
        self.assertFalse(st.gap_before(_at(13, 5)))
        self.assertEqual(st._gaps, [])

    def test_late_ticks_every_second_merged_to_one_gap(self):
        clock = FakeClock(_at(13, 4, 40))
        st = we.MinuteState(clock)
        tm = _at(13, 4, 40)
        with patch("builtins.print"):
            for _ in range(20):
                self._feed(st, clock, tm, self._hms(tm - timedelta(seconds=20)))
                tm += timedelta(seconds=1)
        self.assertTrue(st.gap_before(_at(13, 5)))
        self.assertEqual(len(st._gaps), 1)

    def test_late_only_this_minute(self):
        clock = FakeClock(_at(13, 5, 30))
        st = we.MinuteState(clock)
        with patch("builtins.print"):
            self._feed(st, clock, _at(13, 5, 30), "130510")
        self.assertFalse(st.gap_before(_at(13, 5, 30)))

    def test_gap_gone_two_minutes_after_delay(self):
        clock = FakeClock(_at(13, 4, 40))
        st = we.MinuteState(clock)
        tm = _at(13, 4, 40)
        with patch("builtins.print"):
            for _ in range(20):
                self._feed(st, clock, tm, self._hms(tm - timedelta(seconds=20)))
                tm += timedelta(seconds=1)
            while tm < _at(13, 7):
                self._feed(st, clock, tm, self._hms(tm))
                tm += timedelta(seconds=2)
        self.assertFalse(st.gap_before(_at(13, 7)))

    def test_bad_trade_time_keeps_price_no_gap(self):
        for bad in (None, "996199", "abc"):
            clock = FakeClock(_at(13, 4, 59))
            st = we.MinuteState(clock)
            self._feed(st, clock, _at(13, 4, 59), bad, t="1", px=5150)
            self.assertEqual(st.snapshot_px(), {"1": 5150})
            self.assertEqual(st._gaps, [])
            self.assertFalse(st.gap_before(_at(13, 5)))

    def test_delay_log_once_each_with_mixed_ticks(self):
        clock = FakeClock(_at(13, 4, 40))
        st = we.MinuteState(clock)
        with patch("builtins.print") as mprint:
            self._feed(st, clock, _at(13, 4, 40), "130420")
            self._feed(st, clock, _at(13, 4, 41), "130441")
            self._feed(st, clock, _at(13, 4, 42), "130422")
            self._feed(st, clock, _at(13, 4, 43), "130443")
            self._feed(st, clock, _at(13, 4, 48), "130448")
        texts = [str(c.args[0]) for c in mprint.call_args_list if c.args]
        starts = [t for t in texts if "가격 지연 시작" in t]
        ends = [t for t in texts if "가격 지연 끝" in t]
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(ends), 1)

    def test_base_state_feed_line_ok(self):
        st = we.WatchState()
        line = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "1", "10": "5120", "20": "130500"}})
        we.feed_line(st, line)
        self.assertEqual(st.snapshot_px(), {"1": 5120})
        line2 = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "1", "10": "5130"}})
        we.feed_line(st, line2)
        self.assertEqual(st.snapshot_px(), {"1": 5130})


def _late_make(c, src, o, name):
    return {"ticker": c["ticker"], "src": src, "open": o, "name": name,
            "limit": 5000, "qty": 10}


def _late_snap(ts):
    return {t: {"open": 5100.0, "name": "종목"} for t in ts}


class LateOpensTest(unittest.TestCase):
    def test_two_tickers_secured_together(self):
        io = FakeIO()
        items = [({"ticker": "111111"}, "A"), ({"ticker": "222222"}, "B")]
        late = we.LateOpens(items, _late_make, _late_snap, io,
                            FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        late._run()
        got = late.drain()
        self.assertEqual([(d["ticker"], d["late"]) for d in got],
                         [("111111", True), ("222222", True)])
        subs = [c for c in io.calls if c[0] == "subscribe"]
        self.assertEqual(subs, [("subscribe", ("111111",)),
                                ("subscribe", ("222222",))])
        self.assertEqual(late.drain(), [])  # 꺼내면 빔

    def test_fetch_error_then_continues(self):
        io = FakeIO()
        n = [0]

        def fetch(ts):
            n[0] += 1
            if n[0] == 1:
                raise RuntimeError("boom")
            return _late_snap(ts)

        late = we.LateOpens([({"ticker": "111111"}, "A")], _late_make, fetch,
                            io, FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        with patch("builtins.print") as mprint:
            late._run()
        got = late.drain()
        self.assertEqual([(d["ticker"], d["late"]) for d in got],
                         [("111111", True)])
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("시가 조회 실패", printed)

    def test_subscribe_retry_then_success(self):
        io = FakeIO()
        tries = []
        orig = io.subscribe

        def flaky(codes):
            tries.append(tuple(codes))
            if len(tries) == 1:
                raise RuntimeError("boom")
            return orig(codes)

        io.subscribe = flaky
        made = []

        def make(c, src, o, name):
            made.append(c["ticker"])
            return _late_make(c, src, o, name)

        late = we.LateOpens([({"ticker": "111111"}, "A")], make, _late_snap,
                            io, FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        late._run()
        self.assertEqual(made, ["111111"])  # make 1회, 등록만 재시도
        self.assertEqual(tries, [("111111",), ("111111",)])
        self.assertEqual([d["ticker"] for d in late.drain()], ["111111"])

    def test_subscribe_never_succeeds_excluded(self):
        io = FakeIO()
        made = []

        def make(c, src, o, name):
            made.append(c["ticker"])
            return _late_make(c, src, o, name)

        def fail(codes):
            raise RuntimeError("boom")

        io.subscribe = fail
        now = we.Clock().now()
        late = we.LateOpens([({"ticker": "111111"}, "A")], make, _late_snap,
                            io, we.Clock(), now + timedelta(seconds=0.2),
                            interval=0.01)
        with patch("builtins.print") as mprint:
            late._run()
        self.assertEqual(late.drain(), [])
        self.assertEqual(made, ["111111"])
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("제외(실시간 등록 실패) 111111", printed)

    def test_deadline_excludes_without_open(self):
        io = FakeIO()
        clock = FakeClock(_at(13, 0, 30))

        def fetch(ts):
            clock.set(clock.now() + timedelta(seconds=60))
            return {}

        made = []
        late = we.LateOpens([({"ticker": "111111"}, "A"),
                             ({"ticker": "222222"}, "B")],
                            lambda c, src, o, name: made.append(c["ticker"]),
                            fetch, io, clock, _at(13, 3), interval=0)
        with patch("builtins.print") as mprint:
            late._run()
        self.assertEqual(late.drain(), [])
        self.assertEqual(made, [])
        self.assertEqual([c for c in io.calls if c[0] == "subscribe"], [])
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("제외(시가 없음) 111111", printed)
        self.assertIn("제외(시가 없음) 222222", printed)

    def test_stop_suppresses_exclusion(self):
        io = FakeIO()
        late = we.LateOpens([({"ticker": "111111"}, "A")], _late_make,
                            lambda ts: {},
                            io, FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        late.stop()  # 시작 안 했으면 무시
        with patch("builtins.print") as mprint:
            late._run()
        self.assertEqual(late.drain(), [])
        self.assertEqual(mprint.call_count, 0)

    def test_started_thread_queues(self):
        io = FakeIO()
        late = we.LateOpens([({"ticker": "111111"}, "A")], _late_make,
                            _late_snap, io,
                            FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0.01)
        late.start()
        late._th.join(timeout=5)  # 스레드 스스로 끝남
        late.stop()
        got = late.drain()
        self.assertEqual([(d["ticker"], d["late"]) for d in got],
                         [("111111", True)])

    def test_stop_joins_running_thread(self):
        import threading
        io = FakeIO()
        entered = threading.Event()
        release = threading.Event()

        def fetch(ts):
            entered.set()
            release.wait(timeout=5)
            return {}

        late = we.LateOpens([({"ticker": "111111"}, "A")], _late_make, fetch,
                            io, FakeClock(_at(13, 0, 30)), _at(14, 0),
                            interval=0)
        late.start()
        self.assertTrue(entered.wait(timeout=5))
        release.set()
        late.stop()
        self.assertFalse(late._th.is_alive())
        self.assertEqual(late.drain(), [])

    def test_make_none_and_error_dropped(self):
        io = FakeIO()

        def make(c, src, o, name):
            if c["ticker"] == "111111":
                return None
            raise RuntimeError("boom")

        late = we.LateOpens([({"ticker": "111111"}, "A"),
                             ({"ticker": "222222"}, "B")],
                            make, _late_snap, io,
                            FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        with patch("builtins.print") as mprint:
            late._run()
        self.assertEqual(late.drain(), [])
        self.assertEqual([c for c in io.calls if c[0] == "subscribe"], [])
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("후보 생성 실패", printed)

    def test_stop_during_make_skips_subscribe(self):
        io = FakeIO()
        late = None

        def make(c, src, o, name):
            late.stop()
            return _late_make(c, src, o, name)

        late = we.LateOpens([({"ticker": "111111"}, "A")], make, _late_snap,
                            io, FakeClock(_at(13, 0, 30)), _at(13, 3),
                            interval=0)
        late._run()
        self.assertEqual([c for c in io.calls if c[0] == "subscribe"], [])
        self.assertEqual(late.drain(), [])

    def test_fetch_past_deadline_no_subscribe(self):
        io = FakeIO()
        clock = FakeClock(_at(13, 0, 30))

        def fetch(ts):
            clock.set(_at(13, 3, 1))
            return _late_snap(ts)

        late = we.LateOpens([({"ticker": "111111"}, "A")], _late_make, fetch,
                            io, clock, _at(13, 3), interval=0)
        with patch("builtins.print") as mprint:
            late._run()
        self.assertEqual([c for c in io.calls if c[0] == "subscribe"], [])
        self.assertEqual(late.drain(), [])
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("제외(마감 지남) 111111", printed)


class _FakeLate:
    """LateOpens 대역 — drain/start/stop 만."""

    def __init__(self, items=None):
        self._items = list(items or [])
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def drain(self):
        out, self._items = self._items, []
        return out


class EngineLateTest(unittest.TestCase):
    def test_late_added_and_buys_on_touch(self):
        io = FakeIO()
        late = _FakeLate([_cand("222222", "A", limit=5000, qty=10)])
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        late=late)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 5))
        self.assertIn("222222", eng.cands)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "222222", 10, 5000)])

    def test_past_buy_end_not_watched(self):
        io = FakeIO()
        late = _FakeLate([_cand("222222", "A")])
        eng = we.Engine(E, URL, [_cand("111111")],
                        {"A": _pol(end="13:30:00")}, io,
                        FakeClock(_at(13, 35)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        late=late)
        eng.step(_at(13, 35))
        self.assertIn("222222", eng.cands)
        self.assertNotIn("222222", eng.watching)

    def test_closed_src_not_watched(self):
        io = FakeIO()
        late = _FakeLate([_cand("222222", "A")])
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        late=late)
        eng._closed_srcs.add("A")
        eng.step(_at(13, 5))
        self.assertIn("222222", eng.cands)
        self.assertNotIn("222222", eng.watching)

    def test_unknown_src_ignored(self):
        io = FakeIO()
        late = _FakeLate([_cand("222222", "ZZ")])
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        late=late)
        with patch("builtins.print") as mprint:
            eng.step(_at(13, 5))
        self.assertNotIn("222222", eng.cands)
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("무시", printed)

    def test_state_injected(self):
        io = FakeIO()
        st = we.MinuteState(FakeClock(_at(13, 5)))
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        state=st)
        self.assertIs(eng.state, st)
        eng2 = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, FakeIO(),
                         FakeClock(_at(13, 5)),
                         max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertIsInstance(eng2.state, we.WatchState)
        self.assertNotIsInstance(eng2.state, we.MinuteState)

    def test_run_stops_late_before_unsubscribe(self):
        io = FakeIO()
        order = []

        class OrderLate(_FakeLate):
            def stop(self):
                order.append("late_stop")
                super().stop()

        late = OrderLate()
        orig_unsub = io.unsubscribe_all

        def unsub():
            order.append("unsubscribe")
            return orig_unsub()

        io.unsubscribe_all = unsub
        eng = we.Engine(E, URL, [_cand("111111")],
                        {"A": _pol(end="13:30:00")}, io,
                        FakeClock(_at(14, 0)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        late=late)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            eng.run()
        self.assertTrue(late.started)
        self.assertTrue(late.stopped)
        self.assertEqual(order, ["late_stop", "unsubscribe"])

    def test_subscribe_fail_late_not_started(self):
        notified = []
        io = FakeIO()

        def boom(codes):
            raise RuntimeError("boom")

        io.subscribe = boom
        late = _FakeLate()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append, late=late)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            stats = eng.run()
        self.assertFalse(late.started)
        self.assertIsNotNone(stats["fatal"])
        self.assertEqual(len(notified), 1)


class _MinResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


class MinuteCloseBeforeTest(unittest.TestCase):
    def test_latest_bar_before_now(self):
        payload = {"bars": [
            {"cntr_tm": "20261207130500", "cur_prc": "5210"},
            {"cntr_tm": "20261207130400", "cur_prc": "5230"},
        ]}
        with patch.object(we.requests, "get",
                          return_value=_MinResp(payload)) as mget:
            self.assertEqual(
                we.minute_close_before(URL, E, "111111", _at(13, 6)), 5210)
        mget.assert_called_once_with(
            f"{URL}/quotes/111111/minute",
            params={"tic_scope": 1, "base_dt": E},
            timeout=we.REQUEST_TIMEOUT)

    def test_excludes_this_minute_preopen_other_date(self):
        payload = {"bars": [
            {"cntr_tm": "20261207130600", "cur_prc": "100"},   # 이번 분 제외
            {"cntr_tm": "20261207130400", "cur_prc": "5230"},
            {"cntr_tm": "20261207085900", "cur_prc": "100"},   # 장전 제외
            {"cntr_tm": "20261206130400", "cur_prc": "100"},   # 다른 날짜 제외
        ]}
        with patch.object(we.requests, "get",
                          return_value=_MinResp(payload)):
            self.assertEqual(
                we.minute_close_before(URL, E, "111111", _at(13, 6)), 5230)

    def test_oldest_first_still_latest(self):
        payload = {"bars": [
            {"cntr_tm": "20261207130300", "cur_prc": "5250"},
            {"cntr_tm": "20261207130500", "cur_prc": "5210"},
        ]}
        with patch.object(we.requests, "get",
                          return_value=_MinResp(payload)):
            self.assertEqual(
                we.minute_close_before(URL, E, "111111", _at(13, 6)), 5210)

    def test_negative_price_abs(self):
        payload = {"bars": [
            {"cntr_tm": "20261207130500", "cur_prc": "-5210"},
        ]}
        with patch.object(we.requests, "get",
                          return_value=_MinResp(payload)):
            self.assertEqual(
                we.minute_close_before(URL, E, "111111", _at(13, 6)), 5210)

    def test_empty_and_bad_response_none(self):
        for payload in ({"bars": []}, {}, [],
                        {"bars": [{"cntr_tm": "20261207130500",
                                   "cur_prc": "0"}]}):
            with patch.object(we.requests, "get",
                              return_value=_MinResp(payload)):
                self.assertIsNone(
                    we.minute_close_before(URL, E, "111111", _at(13, 6)))

    def test_exception_none(self):
        with patch.object(we.requests, "get",
                          side_effect=RuntimeError("boom")), \
                patch("builtins.print") as mprint:
            self.assertIsNone(
                we.minute_close_before(URL, E, "111111", _at(13, 6)))
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("분봉 조회 실패", printed)

    def test_http_error_none(self):
        with patch.object(we.requests, "get",
                          return_value=_MinResp({}, 500)), \
                patch("builtins.print"):
            self.assertIsNone(
                we.minute_close_before(URL, E, "111111", _at(13, 6)))


# --- 아래: 두 번째 가격(토스) ---


class AltBaseTest(unittest.TestCase):
    def test_defaults_follow_kiwoom(self):
        st = we.WatchState()
        st.update_alt("1", 5000, _at(13, 5))
        self.assertEqual(st.snapshot_px(), {"1": 5000})
        self.assertEqual(st.px_src("1"), "키움")


class AltBuyTest(unittest.TestCase):
    def _eng(self, clock):
        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io, clock,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        state=we.MinuteState(clock))
        return eng, io

    def _kiwoom(self, st, hms, px=5000, t="111111"):
        line = "data: " + json.dumps({"channel": "0B", "payload": {"item": t, "10": str(px), "20": hms}})
        we.feed_line(st, line)

    def _touch(self, mprint):
        lines = [str(c.args[0]) for c in mprint.call_args_list
                 if c.args and "닿음" in str(c.args[0])]
        self.assertEqual(len(lines), 1)
        return lines[0]

    def test_toss_first_then_kiwoom_one_buy(self):
        clk = FakeClock(_at(13, 5))
        eng, io = self._eng(clk)
        eng.state.update_alt("111111", 5000, _at(13, 5))
        self.assertEqual(eng.state.px_src("111111"), "토스")
        with patch("builtins.print") as mprint:
            eng.step(_at(13, 5))
        self.assertEqual(self._touch(mprint), "[watch] 111111 닿음 5,000 ≤ 5,000 (토스)")
        self._kiwoom(eng.state, "130500")  # 같은 가격 같은 초 — 와도 매수는 끝난 종목
        clk.set(_at(13, 5, 1))
        eng.step(_at(13, 5, 1))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])

    def test_kiwoom_first_then_toss_one_buy(self):
        clk = FakeClock(_at(13, 5))
        eng, io = self._eng(clk)
        self._kiwoom(eng.state, "130500")
        self.assertEqual(eng.state.px_src("111111"), "키움")
        with patch("builtins.print") as mprint:
            eng.step(_at(13, 5))
        self.assertEqual(self._touch(mprint), "[watch] 111111 닿음 5,000 ≤ 5,000 (키움)")
        eng.state.update_alt("111111", 5000, _at(13, 5))
        clk.set(_at(13, 5, 1))
        eng.step(_at(13, 5, 1))
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)

    def test_late_kiwoom_after_toss_ignored_no_buy(self):
        clk = FakeClock(_at(13, 5))
        eng, io = self._eng(clk)
        eng.state.update_alt("111111", 6000, _at(13, 5))  # 지정가 위 최신가
        with patch("builtins.print"):
            self._kiwoom(eng.state, "130430", px=5000)  # 30초 늦은 지정가 이하 틱
        self.assertEqual(eng.state.snapshot_px(), {"111111": 6000})
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])


class AltGapTest(unittest.TestCase):
    def _feed(self, st, clock, now, hms, t="1", px=5000):
        clock.set(now)
        line = "data: " + json.dumps({"channel": "0B", "payload": {"item": t, "10": str(px), "20": hms}})
        we.feed_line(st, line)

    def test_kiwoom_lag_with_toss_no_gap_without_toss_gap(self):
        with patch("builtins.print"):
            clock = FakeClock(_at(13, 5))
            st = we.MinuteState(clock)
            st.update_alt("1", 5000, _at(13, 5))
            self._feed(st, clock, _at(13, 5), "130430")
            self.assertFalse(st.gap_before(_at(13, 5)))
            clock2 = FakeClock(_at(13, 5))
            st2 = we.MinuteState(clock2)
            self._feed(st2, clock2, _at(13, 5), "130430")
            self.assertTrue(st2.gap_before(_at(13, 5)))

    def test_kiwoom_silent_toss_steady_no_gap(self):
        clock = FakeClock(_at(13, 4, 50))
        st = we.MinuteState(clock)
        tm = _at(13, 4, 50)
        while tm <= _at(13, 5):
            clock.set(tm)
            st.update_alt("1", 5000, tm)
            tm += timedelta(seconds=1)
        self.assertFalse(st.gap_before(_at(13, 5)))

    def test_toss_tick_over_3s_dropped(self):
        clock = FakeClock(_at(13, 5, 10))
        st = we.MinuteState(clock)
        st.update_px("1", 6000)
        st.update_alt("1", 5000, _at(13, 5))  # 10초 늦음
        self.assertEqual(st.snapshot_px(), {"1": 6000})
        self.assertEqual(st.px_src("1"), "키움")
        self.assertIsNone(st._alt_at)


class TouchLogTest(unittest.TestCase):
    def test_first_ioc_send_logs_once(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted", "message": ""}}
        policies = {"A": _pol(ioc=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        with patch("builtins.print") as mprint:
            eng.step(_at(13, 5))
            io.bf = {"A": {"qty": 6, "price": 4900}}
            io.buy_res = {"111111": {"order_no": "B", "status": "submitted", "message": ""}}
            eng.step(_at(13, 5, 31))  # 반복 송신
        touch = [str(c.args[0]) for c in mprint.call_args_list
                 if c.args and "닿음" in str(c.args[0])]
        self.assertEqual(touch, ["[watch] 111111 닿음 5,000 ≤ 5,000 (키움)"])
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 2)


class ExtraFeedsTest(unittest.TestCase):
    def test_none_runs_as_before(self):
        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol(end="13:30:00")}, io,
                        FakeClock(_at(14, 0)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertEqual(eng._extra_feeds, [])
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            stats = eng.run()
        self.assertIs(stats, eng.stats)
        self.assertTrue(eng.done)

    def test_exception_in_feed_engine_continues(self):
        io = FakeIO()
        seen = []

        def feed(state, stop, clock):
            seen.append((state, stop, clock))
            raise RuntimeError("boom")

        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol(end="13:30:00")}, io,
                        FakeClock(_at(14, 0)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        extra_feeds=[feed])
        with patch.object(we, "sse_loop", lambda *a, **k: None), \
                patch.object(we.traceback, "print_exc") as mte:
            stats = eng.run()
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0][0], eng.state)
        self.assertIs(seen[0][2], eng._clock)
        self.assertEqual(mte.call_count, 1)
        self.assertIsNone(stats["fatal"])
        self.assertTrue(eng.done)

    def test_feed_price_triggers_buy(self):
        io = FakeIO()
        clk = FakeClock(_at(13, 5))
        first = threading.Event()

        def feed(state, stop, clock):
            n = 0
            while not stop.is_set():
                state.update_alt("111111", 5000, clock.now())
                n += 1
                if n == 1:
                    first.set()
                stop.wait(0.05)

        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol(end="13:10:00")}, io, clk,
                        max_slots=5, finish_at="13:10:30", tp_price=_tp,
                        state=we.MinuteState(clk), extra_feeds=[feed])
        orig_step = eng.step

        def gated_step(now):
            if not first.is_set():
                self.assertTrue(first.wait(timeout=10))
            return orig_step(now)

        eng.step = gated_step
        with patch.object(we, "sse_loop", lambda *a, **k: None), \
                patch("builtins.print"):
            stats = eng.run()
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        self.assertIsNone(stats["fatal"])

    def test_default_state_ignores_stale_kiwoom(self):
        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        extra_feeds=[lambda *a: None])
        self.assertIsInstance(eng.state, we.MinuteState)
        eng.state.update_alt("111111", 6000, _at(13, 5))
        line = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "111111", "10": "5000", "20": "130430"}})
        with patch("builtins.print"):
            we.feed_line(eng.state, line)
        self.assertEqual(eng.state.snapshot_px(), {"111111": 6000})


class PublishTest(unittest.TestCase):
    def test_future_tick_dropped_then_normal_ok(self):
        clock = FakeClock(_at(13, 5))
        st = we.MinuteState(clock)
        st.update_alt("1", 5000, _at(13, 10))  # 5분 뒤 토스 틱
        self.assertEqual(st.snapshot_px(), {})
        self.assertNotIn("1", st._newest)
        fut = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "1", "10": "5100", "20": "131000"}})
        with patch("builtins.print"):
            we.feed_line(st, fut)  # 5분 뒤 키움 틱
        self.assertEqual(st.snapshot_px(), {})
        self.assertNotIn("1", st._newest)
        st.update_alt("1", 5200, _at(13, 5))
        self.assertEqual(st.snapshot_px(), {"1": 5200})
        ok = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "1", "10": "5300", "20": "130500"}})
        with patch("builtins.print"):
            we.feed_line(st, ok)  # 같은 초는 받아들인다
        self.assertEqual(st.snapshot_px(), {"1": 5300})
        self.assertEqual(st.snapshot_src(), {"1": "키움"})

    def test_alt_link_down_marks_kiwoom_lag_gap(self):
        clock = FakeClock(_at(13, 5))
        st = we.MinuteState(clock)
        st.alt_link(0, True)
        st.alt_link(1, True)
        st.update_alt("1", 5000, _at(13, 5))
        line = "data: " + json.dumps(
            {"channel": "0B", "payload": {"item": "1", "10": "5000", "20": "130430"}})
        with patch("builtins.print"):
            we.feed_line(st, line)
        self.assertFalse(st.gap_before(_at(13, 5)))
        st.alt_link(1, False)
        with patch("builtins.print"):
            we.feed_line(st, line)
        self.assertTrue(st.gap_before(_at(13, 5)))

    def test_concurrent_publish_newest_wins(self):
        clock = FakeClock(_at(13, 5))
        base = _at(13, 5)
        for r in range(1000):
            st = we.MinuteState(clock)
            newest = 9000 + r

            def old(i):
                for k in range(5):
                    st.publish("1", 5000 + i * 10 + k,
                               base - timedelta(seconds=1 + i + k), "키움")

            def new():
                st.publish("1", newest, base, "토스")
                old(9)

            ths = [threading.Thread(target=old, args=(i,)) for i in range(3)]
            ths.append(threading.Thread(target=new))
            for th in ths:
                th.start()
            for th in ths:
                th.join()
            self.assertEqual(st.snapshot_px(), {"1": newest})


class OwnSlotsTest(unittest.TestCase):
    def test_shared_full_own_buys(self):
        io = FakeIO(rows=[_row("999999", ord1="X1")],
                    bf={"X1": {"qty": 5, "price": 4900}})
        policies = {"A": _pol(), "O": _pol(own_slots=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "O")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 5))
        self.assertTrue(eng.slots_full)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "222222", 10, 5000)])  # 공용 꽉 참, own 만 매수
        self.assertNotIn("111111", eng.watching)

    def test_own_fill_not_counted(self):
        io = FakeIO(rows=[_row("888888", src="O", ord1="O1")],
                    bf={"O1": {"qty": 5, "price": 4900}})
        policies = {"A": _pol(), "O": _pol(own_slots=True)}
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])  # own 체결 있어도 공용 자리 빔
        self.assertFalse(eng.slots_full)

    def test_own_max_orders_only(self):
        io = FakeIO()
        policies = {"O": _pol(own_slots=True, max_orders=2)}
        cands = [_cand(f"11111{i}", "O") for i in range(1, 4)]
        eng = we.Engine(E, URL, cands, policies, io, FakeClock(_at(13, 5)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        for c in cands:
            eng.state.update_px(c["ticker"], 5000)
        eng.step(_at(13, 5))
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(len(buys), 2)  # 공용 1자리 무시, 자기 상한 2만 지킴
        self.assertEqual(eng._src_n["O"], 2)
        rest = [c["ticker"] for c in cands if c["ticker"] not in {b[1] for b in buys}]
        self.assertEqual(len(rest), 1)
        self.assertIn(rest[0], eng.watching)
        self.assertFalse(eng.slots_full)

    def test_day_budget_shared(self):
        io = FakeIO(rows=[_row("999999", src="A")])  # q1 10 × e1 5000 = 50,000 씀
        policies = {"A": _pol(), "O": _pol(own_slots=True)}
        eng = we.Engine(E, URL, [_cand("222222", "O", limit=5000, qty=10)],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        day_budget=60_000)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "222222", 2, 5000)])  # 남은 10,000원만큼만
        self.assertEqual(io.day_rows()[1]["q1"], 2)
        self.assertEqual(eng.cands["222222"]["qty"], 10)  # 원본 그대로

    def test_slots_full_keeps_own_watching_and_skips_own_cancel(self):
        io = FakeIO(rows=[_row("999999", src="A", ord1="X1"),
                          _row("555555", src="A", ord1="U1", q1=10),
                          _row("777777", src="O", ord1="U9", q1=10)],
                    bf={"X1": {"qty": 5, "price": 4900}},
                    ub={"U1": {"ticker": "555555", "oso_qty": 10},
                        "U9": {"ticker": "777777", "oso_qty": 10}})
        policies = {"A": _pol(cancel_on_full=True),
                    "O": _pol(own_slots=True, cancel_on_full=True)}
        eng = we.Engine(E, URL, [_cand("222222", "O")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.step(_at(13, 5))
        self.assertTrue(eng.slots_full)
        self.assertIn("222222", eng.watching)  # own 감시 유지
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertEqual(cancels, [("cancel", "U1", "555555")])  # 공용만 취소
        by_t = {r["ticker"]: r for r in io.day_rows()}
        self.assertEqual(by_t["555555"]["st1"], "cancelled")
        self.assertEqual(by_t["777777"]["st1"], "submitted")  # own 손대지 않음


class FallbackTest(unittest.TestCase):
    def test_pre_buy_false_switches_then_buys(self):
        io = FakeIO()
        policies = {"A": _pol(pre_buy=lambda c, now: (False, "no", False)),
                    "B": _pol()}
        c = _cand("111111", "A", limit=5000, qty=10,
                  fallback={"src": "B", "limit": 4000, "qty": 10})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 4000)  # 새 지정가에도 닿아 있음
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])  # 같은 바퀴엔 안 삼
        self.assertIn("111111", eng.watching)
        self.assertEqual(eng.cands["111111"]["src"], "B")
        self.assertEqual(eng.cands["111111"]["limit"], 4000)
        self.assertEqual(eng.cands["111111"]["qty"], 10)
        self.assertNotIn("fallback", eng.cands["111111"])
        eng.step(_at(13, 5, 31))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 4000)])
        rows = {r["ticker"]: r for r in io.day_rows()}
        self.assertEqual(rows["111111"]["src"], "B")

    def test_max_orders_full_switches_touched_only(self):
        io = FakeIO(rows=[_row("999999", src="A", ord1="X1"),
                          _row("888888", src="A", ord1="X2")])
        policies = {"A": _pol(max_orders=2), "B": _pol()}
        cands = [_cand("111111", "A", limit=5000, qty=10,
                       fallback={"src": "B", "limit": 4000, "qty": 10}),
                 _cand("222222", "A", limit=5000, qty=10,
                       fallback={"src": "B", "limit": 4000, "qty": 10})]
        eng = we.Engine(E, URL, cands, policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)  # 얘만 닿음
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertEqual(eng.cands["111111"]["src"], "B")  # 닿은 건 전환
        self.assertIn("111111", eng.watching)
        self.assertEqual(eng.cands["222222"]["src"], "A")  # 안 닿은 건 그대로
        self.assertIn("fallback", eng.cands["222222"])
        eng.state.update_px("111111", 4000)
        eng.step(_at(13, 5, 31))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 4000)])

    def test_bought_ticker_no_switch(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "A", "status": "submitted",
                                 "message": ""}}
        policies = {"O": _pol(ioc=True, own_slots=True, max_orders=1,
                              pre_buy=lambda c, now: (True, None, False)),
                    "B": _pol()}
        c = _cand("111111", "O", limit=5000, qty=10,
                  fallback={"src": "B", "limit": 4000, "qty": 10})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)  # 첫 송신 성공
        self.assertEqual([x for x in io.calls if x[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        eng.step(t0 + timedelta(seconds=31))  # 상한 찼어도 반복 송신, 전환 없음
        self.assertEqual([x for x in io.calls if x[0] == "buy"],
                         [("buy", "111111", 10, 5000, True),
                          ("buy", "111111", 10, 5000, True)])
        self.assertEqual(eng.cands["111111"]["src"], "O")
        self.assertIn("fallback", eng.cands["111111"])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_switch_after_slots_full_unwatched(self):
        io = FakeIO(rows=[_row("999999", src="A", ord1="X1")],
                    bf={"X1": {"qty": 5, "price": 4900}})
        policies = {"A": _pol(),
                    "O": _pol(own_slots=True,
                              pre_buy=lambda c, now: (False, "no", False))}
        c = _cand("222222", "O", limit=5000, qty=10,
                  fallback={"src": "A", "limit": 4000, "qty": 10})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("222222", 5000)
        eng.step(_at(13, 5))
        self.assertTrue(eng.slots_full)
        self.assertEqual([x for x in io.calls if x[0] == "buy"], [])
        self.assertEqual(eng.cands["222222"]["src"], "A")  # 전환은 됨
        self.assertNotIn("222222", eng.watching)  # 감시는 안 함

    def test_restart_keeps_max_orders_and_excludes_slots(self):
        io = FakeIO(rows=[_row("111111", src="O", ord1="O1"),
                          _row("222222", src="O", ord1="O2")],
                    bf={"O1": {"qty": 5, "price": 4900},
                        "O2": {"qty": 5, "price": 4900}})
        policies = {"A": _pol(), "O": _pol(own_slots=True, max_orders=2)}
        eng = we.Engine(E, URL, [_cand("333333", "O"), _cand("444444", "A")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=2, finish_at="13:50:00", tp_price=_tp)
        self.assertEqual(eng._src_n["O"], 2)  # 원장으로 상한 유지
        eng.state.update_px("333333", 5000)
        eng.state.update_px("444444", 5000)
        eng.step(_at(13, 5))
        self.assertFalse(eng.slots_full)  # own 체결 2건도 공용 자리 아님
        self.assertEqual([x for x in io.calls if x[0] == "buy"],
                         [("buy", "444444", 10, 5000)])  # 공용 빔, own 은 상한
        self.assertIn("333333", eng.watching)

    def test_restart_ledger_fallback_src_uses_fallback_price(self):
        io = IocFakeIO(rows=[_row("111111", src="B", ord1="A")])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True), "B": _pol(ioc=True)}
        c = _cand("111111", "A", limit=5000, qty=10,
                  fallback={"src": "B", "limit": 4000, "qty": 7})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertEqual(eng.cands["111111"]["src"], "B")
        self.assertEqual(eng.cands["111111"]["limit"], 4000)
        self.assertEqual(eng.cands["111111"]["qty"], 7)
        self.assertNotIn("fallback", eng.cands["111111"])
        eng.state.update_px("111111", 4000)
        t0 = _at(13, 5)
        eng.step(t0)
        self.assertEqual([x for x in io.calls if x[0] == "buy"], [])
        eng.step(t0 + timedelta(seconds=31))
        self.assertEqual([x for x in io.calls if x[0] == "buy"],
                         [("buy", "111111", 7, 4000, True)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_restart_ledger_orig_src_keeps_orig_price(self):
        io = IocFakeIO(rows=[_row("111111", src="A", ord1="A")])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        policies = {"A": _pol(ioc=True), "B": _pol(ioc=True)}
        c = _cand("111111", "A", limit=5000, qty=10,
                  fallback={"src": "B", "limit": 4000, "qty": 7})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertEqual(eng.cands["111111"]["src"], "A")
        self.assertEqual(eng.cands["111111"]["limit"], 5000)
        self.assertEqual(eng.cands["111111"]["qty"], 10)
        self.assertIn("fallback", eng.cands["111111"])
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        eng.step(t0)
        self.assertEqual([x for x in io.calls if x[0] == "buy"], [])
        eng.step(t0 + timedelta(seconds=31))
        self.assertEqual([x for x in io.calls if x[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_ledger_order_blocks_switch(self):
        io = FakeIO(rows=[_row("111111", src="O", ord1="O1")])
        policies = {"O": _pol(own_slots=True, max_orders=1), "B": _pol()}
        c = _cand("111111", "O", limit=5000, qty=10,
                  fallback={"src": "B", "limit": 4000, "qty": 10})
        eng = we.Engine(E, URL, [c], policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        self.assertEqual(eng._src_n["O"], 1)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([x for x in io.calls if x[0] == "buy"], [])
        self.assertEqual(eng.cands["111111"]["src"], "O")
        self.assertIn("fallback", eng.cands["111111"])
        self.assertIn("111111", eng.watching)


class FallbackValidationTest(unittest.TestCase):
    def test_unknown_src_raises(self):
        io = FakeIO()
        c = _cand("111111", "A", fallback={"src": "ZZ", "limit": 4000})
        with self.assertRaises(ValueError):
            we.Engine(E, URL, [c], {"A": _pol()}, io, FakeClock(_at(13, 5)),
                      max_slots=5, finish_at="13:50:00", tp_price=_tp)


def _rest_eng(io, clk, cands=None, t0=None, **kw):
    t0 = t0 or _at(13, 5)
    return we.Engine(E, URL, cands or [_cand("111111", "A")],
                     {"A": _pol(ioc=True, rest_s=10)}, io, clk,
                     max_slots=5, finish_at="13:50:00", tp_price=_tp, **kw)


class RestTest(unittest.TestCase):
    def test_a_no_rest_same_as_ioc(self):
        io = IocFakeIO()
        eng = we.Engine(E, URL, [_cand("111111", "A")], {"A": _pol(ioc=True)},
                        io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, True)])
        self.assertNotIn("rest", eng.stats)

    def test_b_limit_no_resend_while_hanging(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, False)])
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        for s in (0.5, 1, 1.5, 2):
            now = t0 + timedelta(seconds=s)
            clk.set(now)
            eng.step(now)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        self.assertIn("111111", eng._rest)

    def test_c_cancel_10_resend_remainder(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=9.5)
        clk.set(now)
        eng.step(now)
        self.assertEqual([c for c in io.calls if c[0] == "cancel"], [])
        now = t0 + timedelta(seconds=10)
        clk.set(now)
        eng.step(now)
        cancels = [c for c in io.calls if c[0] == "cancel"]
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0][1], "a")
        now = t0 + timedelta(seconds=11)
        clk.set(now)
        eng.step(now)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        io.buy_res = {"111111": {"order_no": "b", "status": "submitted", "message": ""}}
        now = t0 + timedelta(seconds=12.5)
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(len(buys), 2)
        self.assertEqual(buys[1], ("buy", "111111", 10, 5000, False))
        self.assertEqual(io.day_rows()[0]["ord1"], "a,b")

    def test_d_partial_locked_no_double(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk, day_budget=70_000)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        io.bf[norm("a")] = {"qty": 6, "price": 4900}
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 4}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        c2 = _cand("222222", "A", limit=5000, qty=10)
        self.assertEqual(eng._budget_qty(c2, 10), 4)
        now = t0 + timedelta(seconds=10)
        clk.set(now)
        eng.step(now)
        eng.state.update_px("111111", 5100)
        now = t0 + timedelta(seconds=12.5)
        clk.set(now)
        eng.step(now)
        self.assertEqual(eng._budget_qty(c2, 10), 8)

    def test_e_late_fill_resend_capped(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk, day_budget=100_000)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        now = t0 + timedelta(seconds=10)
        clk.set(now)
        eng.step(now)
        io.bf[norm("a")] = {"qty": 4, "price": 4900}
        io.buy_res = {"111111": {"order_no": "b", "status": "submitted", "message": ""}}
        now = t0 + timedelta(seconds=12.5)
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys[1], ("buy", "111111", 6, 5000, False))
        self.assertEqual(io.day_rows()[0]["ord1"], "a,b")

    def test_f_cancel_fail_locks_retry_1s(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk, day_budget=100_000)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        with patch.object(we.chase_engine, "cancel_confirmed", return_value=False) as cc:
            for s in (10, 10.5, 11, 11.5, 12):
                now = t0 + timedelta(seconds=s)
                clk.set(now)
                eng.step(now)
            self.assertEqual(cc.call_count, 3)
        self.assertEqual(len(eng.stats["errors"]), 1)
        self.assertIn("111111", eng._rest)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        c2 = _cand("222222", "A", limit=5000, qty=20)
        self.assertEqual(eng._budget_qty(c2, 20), 10)

    def test_g_full_fill_no_cancel(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        io.bf[norm("a")] = {"qty": 10, "price": 4900}
        io.ub.pop(norm("a"), None)
        eng.state.set_poke()
        now = t0 + timedelta(seconds=5)
        clk.set(now)
        eng.step(now)
        self.assertNotIn("111111", eng._rest)
        now = t0 + timedelta(seconds=10.5)
        clk.set(now)
        eng.step(now)
        self.assertEqual([c for c in io.calls if c[0] == "cancel"], [])
        self.assertEqual(eng.stats["errors"], [])

    def test_h_refresh_fail_still_cancels(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        orig = io.fills

        def fail_buy(side):
            if side == "buy":
                return None
            return orig(side)

        with patch.object(io, "fills", side_effect=fail_buy):
            eng.state.set_poke()
            now = t0 + timedelta(seconds=10)
            clk.set(now)
            eng.step(now)
        self.assertEqual(len([c for c in io.calls if c[0] == "cancel"]), 1)
        self.assertEqual(eng._refresh_fail_at, now)

    def test_i_slot_held_then_freed(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""},
                      "222222": {"order_no": "c", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "A")],
                        {"A": _pol(ioc=True, rest_s=10)}, io, clk,
                        max_slots=1, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        eng.state.update_px("222222", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        self.assertEqual([b[1] for b in io.calls if b[0] == "buy"], ["111111"])
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        now = t0 + timedelta(seconds=10)
        clk.set(now)
        eng.step(now)
        eng.state.update_px("111111", 6000)
        now = t0 + timedelta(seconds=12.5)
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual([b[1] for b in buys], ["111111", "222222"])

    def test_j_end_cancel_blocks_done(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 15, 50))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=100, cancel_unfilled_at="13:15:59")},
                        io, clk, max_slots=5, finish_at="13:16:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 15, 50)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        t1 = _at(13, 15, 59)
        clk.set(t1)
        eng.step(t1)
        self.assertEqual(len([c for c in io.calls if c[0] == "cancel"]), 1)
        self.assertIn("111111", eng._rest)
        t2 = _at(13, 16, 0)
        clk.set(t2)
        eng.step(t2)
        self.assertFalse(eng.done)
        self.assertIn("111111", eng._rest)
        t3 = _at(13, 16, 2)
        clk.set(t3)
        eng.step(t3)
        self.assertNotIn("111111", eng._rest)
        self.assertTrue(eng.done)

    def test_k_restart_cancels_then_repeats(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")],
                       ub={"A": {"ticker": "111111", "oso_qty": 10}})
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertEqual(len([c for c in io.calls if c[0] == "cancel"]), 1)
        self.assertEqual(eng._rest["111111"].cancel_at, t0)
        now = t0 + timedelta(seconds=2.5)
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", 10, 5000, False)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")
        self.assertEqual(eng._rest["111111"].orig, "B")

    def test_l_hanging_query_count(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        n = [0]
        orig = io.fills

        def counting(side):
            if side == "buy":
                n[0] += 1
            return orig(side)

        io.fills = counting
        s = 0.5
        while s <= 10:
            now = t0 + timedelta(seconds=s)
            clk.set(now)
            eng.step(now)
            s += 0.5
        self.assertLessEqual(n[0], 3)

    def test_m_immediate_rest_miss(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        io.bf[norm("a")] = {"qty": 3, "price": 4900}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        now = t0 + timedelta(seconds=10)
        clk.set(now)
        eng.step(now)
        io.bf[norm("a")] = {"qty": 5, "price": 4900}
        io.buy_res = {"111111": {"order_no": "b", "status": "submitted", "message": ""}}
        now = t0 + timedelta(seconds=12.5)
        clk.set(now)
        with patch("builtins.print") as mprint:
            eng.step(now)
        self.assertEqual(eng.stats["rest"],
                         [{"ticker": "111111", "qty": 10, "now": 3, "rest": 2, "miss": 5}])
        texts = " ".join(str(c.args[0]) for c in mprint.call_args_list if c.args)
        self.assertIn("걸어두기 끝", texts)
        self.assertIn("주문 10주", texts)
        self.assertIn("바로 3주", texts)
        self.assertIn("걸어서 2주", texts)
        self.assertIn("못 산 5주", texts)

    def test_n_tp_while_resting(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A", limit=5000, qty=10)],
                        {"A": _pol(ioc=True, rest_s=10, tp_mult=1.04, close_at="13:45:00")},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        io.bf[norm("a")] = {"qty": 6, "price": 5000}
        io.trad = {"111111": 10}
        now = t0 + timedelta(seconds=2)
        clk.set(now)
        eng.step(now)
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 6, 5200)])
        io.bf[norm("a")] = {"qty": 8, "price": 5000}
        eng.state.set_poke()
        now = t0 + timedelta(seconds=5)
        clk.set(now)
        eng.step(now)
        sells = [c for c in io.calls if c[0] == "sell"]
        self.assertEqual(sells, [("sell", "111111", 6, 5200), ("sell", "111111", 2, 5200)])

    def test_o_rest_validation(self):
        with self.assertRaises(ValueError):
            we.Engine(E, URL, [_cand("111111", "A")], {"A": _pol(ioc=False, rest_s=10)},
                      IocFakeIO(), FakeClock(_at(13, 5)),
                      max_slots=5, finish_at="13:50:00", tp_price=_tp)
        with self.assertRaises(ValueError):
            we.Engine(E, URL, [_cand("111111", "A")], {"A": _pol(ioc=True, rest_s=0)},
                      IocFakeIO(), FakeClock(_at(13, 5)),
                      max_slots=5, finish_at="13:50:00", tp_price=_tp)
        with self.assertRaises(ValueError):
            we.Engine(E, URL, [_cand("111111", "A")], {"A": _pol(ioc=True, rest_s=-1)},
                      IocFakeIO(), FakeClock(_at(13, 5)),
                      max_slots=5, finish_at="13:50:00", tp_price=_tp)

    def test_p_first_rejected_same_as_ioc(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "", "status": "rejected", "message": "거부"}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000, False)])
        self.assertEqual([c for c in io.calls if c[0] == "record"], [])
        self.assertNotIn("111111", eng.watching)
        self.assertNotIn("111111", eng._rest)

    def test_q_query_fail_still_cancels(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)  # 매수 — 이후 조회는 계속 실패, ub에 번호가 한 번도 안 뜸
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        orig = io.fills

        def fail_buy(side):
            if side == "buy":
                return None
            return orig(side)

        with patch.object(io, "fills", side_effect=fail_buy):
            now = t0 + timedelta(seconds=10)
            clk.set(now)
            eng.step(now)
        self.assertEqual([c for c in io.calls if c[0] == "cancel"],
                         [("cancel", "a", "111111")])

    def test_r_missing_from_query_stays_alive(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk, day_budget=100_000)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        now = t0 + timedelta(seconds=3)  # 조회에 주문이 없음(체결 0) — 끝내지 않음
        clk.set(now)
        eng.step(now)
        self.assertIn("111111", eng._rest)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        c2 = _cand("222222", "A", limit=5000, qty=20)
        self.assertEqual(eng._budget_qty(c2, 20), 10)  # 돈 묶임 유지
        now = t0 + timedelta(seconds=10)  # 취소 확인
        clk.set(now)
        eng.step(now)
        self.assertEqual(eng._rest["111111"].cancel_at, now)
        io.buy_res = {"111111": {"order_no": "b", "status": "submitted", "message": ""}}
        now = t0 + timedelta(seconds=12.5)  # 취소+2초 뒤 조회 — 재송신 가능
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys[1], ("buy", "111111", 10, 5000, False))
        self.assertEqual(io.day_rows()[0]["ord1"], "a,b")

    def test_s_cancel_fail_missing_ends_after_first_fail(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        with patch.object(we.chase_engine, "cancel_confirmed", return_value=False) as cc:
            for s in (10, 10.5, 11, 11.5, 12):
                now = t0 + timedelta(seconds=s)
                clk.set(now)
                eng.step(now)
            self.assertEqual(cc.call_count, 3)
            self.assertEqual(len(eng.stats["errors"]), 1)
            self.assertEqual(eng._rest["111111"].failed_at, t0 + timedelta(seconds=10))
            self.assertEqual(eng._rest["111111"].last_try, t0 + timedelta(seconds=12))
            self.assertIn("111111", eng._rest)
            self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
            eng.state.update_px("111111", 6000)  # 끝난 뒤 재송신 없이 끝남만 확인
            now = t0 + timedelta(seconds=12.5)
            clk.set(now)
            eng.step(now)
        self.assertNotIn("111111", eng._rest)
        self.assertEqual(eng.stats["rest"],
                         [{"ticker": "111111", "qty": 10, "now": 0, "rest": 0, "miss": 10}])

    def test_t_full_fill_ends_immediately(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted", "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        io.bf[norm("a")] = {"qty": 10, "price": 4900}
        eng.state.set_poke()
        now = t0 + timedelta(seconds=1)  # 보낸 2초 전·목록에 있어도 전량 체결이면 끝
        clk.set(now)
        eng.step(now)
        self.assertNotIn("111111", eng._rest)
        self.assertEqual(eng.stats["rest"],
                         [{"ticker": "111111", "qty": 10, "now": 10, "rest": 0, "miss": 0}])
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        self.assertEqual([c for c in io.calls if c[0] == "cancel"], [])

    def test_u_restart_late_fill_caps_resend(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")],
                       ub={"A": {"ticker": "111111", "oso_qty": 10}})
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        t1 = t0 + timedelta(seconds=10)
        clk.set(t1)
        eng.step(t1)  # 첫 조회+취소 확인 — 취소+2초 전이라 재송신 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertEqual(len([c for c in io.calls if c[0] == "cancel"]), 1)
        self.assertEqual(eng._rest["111111"].cancel_at, t1)
        io.bf[norm("A")] = {"qty": 4, "price": 4900}  # 취소 확인 뒤 늦은 체결분이 다음 조회에 나타남
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted", "message": ""}}
        now = t1 + timedelta(seconds=2.5)
        clk.set(now)
        eng.step(now)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", 6, 5000, False)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")
        self.assertEqual(eng._rest["111111"].orig, "B")

    def test_v_startup_budget_warn_silent(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk, day_budget=100_000,
                        cands=[_cand("111111", "A"), _cand("222222", "A")])
        eng.state.update_px("222222", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        with patch("builtins.print") as mprint:
            eng.step(t0)  # 재시작 확정 대기 — 예산 0이어도 돈 부족 로그 없음
        texts = " ".join(str(c.args[0]) for c in mprint.call_args_list if c.args)
        self.assertNotIn("돈 부족", texts)
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])


class RestRestartSeedTest(unittest.TestCase):
    def test_late_ub_no_send_until_cancelled(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        with patch.object(we.chase_engine, "cancel_confirmed",
                          side_effect=[False, True]) as cc:
            eng.step(t0)  # 첫 조회에 없음 → 마지막 번호로 심고 취소 실패
            self.assertEqual(eng._rest["111111"].orig, "A")
            self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
            self.assertEqual(cc.call_count, 1)
            io.ub[norm("A")] = {"ticker": "111111", "oso_qty": 10}  # 다음 조회에 나타남
            now = t0 + timedelta(seconds=2.5)
            clk.set(now)
            eng.state.set_poke()
            eng.step(now)  # 목록에 있어 못 끝냄 → 취소 재시도 확인
            self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
            self.assertEqual(cc.call_count, 2)
            self.assertIn("111111", eng._rest)
            now = t0 + timedelta(seconds=5)
            clk.set(now)
            eng.state.set_poke()
            eng.step(now)  # 취소+2초 뒤 조회 → 끝 + 재송신
            self.assertEqual(cc.call_count, 2)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", 10, 5000, False)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_restart_cancelled_resend_after_settle(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")])
        io.buy_res = {"111111": {"order_no": "B", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        with patch.object(io, "cancel", return_value=False) as mcancel:
            eng.step(t0)  # 마지막 주문 이미 취소됨 → 취소 실패 1번
            self.assertIn("111111", eng._rest)
            self.assertEqual(mcancel.call_count, 1)
            self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
            now = t0 + timedelta(seconds=2.5)
            clk.set(now)
            eng.state.set_poke()
            eng.step(now)  # 2초 뒤 조회로 풀림 + 재송신
            self.assertEqual(mcancel.call_count, 1)
        buys = [c for c in io.calls if c[0] == "buy"]
        self.assertEqual(buys, [("buy", "111111", 10, 5000, False)])
        self.assertEqual(io.day_rows()[0]["ord1"], "A,B")

    def test_restart_full_fill_no_state(self):
        io = IocFakeIO(rows=[_row("111111", "A", ord1="A", st1="submitted")],
                       bf={"A": {"qty": 10, "price": 4900}})
        clk = FakeClock(_at(13, 5))
        eng = _rest_eng(io, clk)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        self.assertNotIn("111111", eng._rest)
        self.assertEqual([c for c in io.calls if c[0] == "cancel"], [])
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])


class RestDeadlineFailTest(unittest.TestCase):
    def test_fail_from_deadline_cancels_at_deadline(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 15, 50))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10,
                                   cancel_unfilled_at="13:15:59")},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 15, 50)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        orig = io.fills

        def fail_buy(side):
            if side == "buy":
                return None
            return orig(side)

        with patch.object(io, "fills", side_effect=fail_buy):
            t1 = _at(13, 15, 59)
            clk.set(t1)
            eng.state.set_poke()
            eng.step(t1)  # 마감부터 조회 실패 — rest 전이어도 취소 시각이라 취소 요청
            self.assertEqual([c for c in io.calls if c[0] == "cancel"],
                             [("cancel", "a", "111111")])
            t2 = _at(13, 16, 0)
            clk.set(t2)
            eng.state.set_poke()
            eng.step(t2)  # 이미 취소 확인 — 추가 요청 없음
        self.assertEqual([c for c in io.calls if c[0] == "cancel"],
                         [("cancel", "a", "111111")])


class RestCancelFailEndTest(unittest.TestCase):
    def test_deadline_fail_missing_ends_and_done(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 15, 50))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=100,
                                   cancel_unfilled_at="13:15:59")},
                        io, clk, max_slots=5, finish_at="13:16:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 15, 50)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        with patch.object(we.chase_engine, "cancel_confirmed",
                          return_value=False):
            t1 = _at(13, 15, 59)
            clk.set(t1)
            eng.step(t1)  # 마감 취소 실패 → failed_at 기록
            self.assertEqual(eng._rest["111111"].failed_at, t1)
            self.assertIn(norm("a"), eng._pending_cancel)
            io.ub.pop(norm("a"), None)  # 그 뒤 조회에 주문 없음
            t2 = _at(13, 16, 0)
            clk.set(t2)
            eng.state.set_poke()
            eng.step(t2)
            self.assertIn("111111", eng._rest)
            self.assertFalse(eng.done)
            t3 = _at(13, 16, 2)
            clk.set(t3)
            eng.state.set_poke()
            eng.step(t3)
        self.assertNotIn("111111", eng._rest)
        self.assertEqual(eng._pending_cancel, {})
        self.assertTrue(eng.done)


class RestCancelDtNoDoubleTest(unittest.TestCase):
    def test_normal_wheel_cancel_dt_single_request(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 15, 50))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=100,
                                   cancel_unfilled_at="13:15:59")},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 15, 50)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        with patch.object(we.chase_engine, "cancel_confirmed",
                          return_value=False) as cc:
            t1 = _at(13, 15, 59)
            clk.set(t1)
            eng.step(t1)  # 취소 시각 보통 바퀴 — 실패해도 1번만
        self.assertEqual(cc.call_count, 1)
        self.assertIn(norm("a"), eng._pending_cancel)


class ExceptRestTest(unittest.TestCase):
    def test_exception_cancels_rest_and_lists_unconfirmed(self):
        notified = []
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10)},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)  # 매수 — 걸어두기 상태 (정리 시각 없음)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step",
                              side_effect=RuntimeError("boom")):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=False) as cc:
                    stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertTrue(any(c.args[1:3] == ("a", "111111")
                            for c in cc.call_args_list))
        self.assertEqual(len(notified), 1)
        self.assertIn("111111", notified[0])


class ExceptRestFailTest(unittest.TestCase):
    def test_exception_refresh_fail_still_cancels_rest(self):
        notified = []
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10)},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)  # 매수 — 걸어두기 상태
        self.assertIn("111111", eng._rest)
        io.bf = io.sf = io.ub = io.us = io.trad = None  # 이후 조회 전부 실패
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step",
                              side_effect=RuntimeError("boom")):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=True) as cc:
                    stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertTrue(any(c.args[1:3] == ("a", "111111")
                            for c in cc.call_args_list))
        self.assertIsNotNone(eng._rest["111111"].cancel_at)
        self.assertEqual(len(notified), 1)
        self.assertNotIn("걸어두기 취소 미확인", notified[0])

    def test_exception_missing_from_ub_still_cancels_rest(self):
        notified = []
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10)},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)  # 매수 — 미체결 목록에 한 번도 안 뜸
        self.assertNotIn(norm("a"), io.ub)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step",
                              side_effect=RuntimeError("boom")):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=True) as cc:
                    stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertTrue(any(c.args[1:3] == ("a", "111111")
                            for c in cc.call_args_list))
        self.assertIsNotNone(eng._rest["111111"].cancel_at)
        self.assertEqual(len(notified), 1)
        self.assertNotIn("걸어두기 취소 미확인", notified[0])

    def test_exception_full_fill_rest_skipped(self):
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10)},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 5)
        clk.set(t0)
        eng.step(t0)
        eng.bf = {norm("a"): {"qty": 10, "price": 4900}}  # 전량 체결로 앎
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            with patch.object(we.Engine, "step",
                              side_effect=RuntimeError("boom")):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=True) as cc:
                    eng.run()
        self.assertEqual(cc.call_count, 0)


class RefreshFailRestMsgTest(unittest.TestCase):
    def test_5min_fail_lists_rest_ticker(self):
        notified = []
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 40))
        eng = we.Engine(E, URL, [_cand("111111", "A")],
                        {"A": _pol(ioc=True, rest_s=10)},
                        io, clk, max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        eng.state.update_px("111111", 5000)
        t0 = _at(13, 40)
        clk.set(t0)
        eng.step(t0)
        io.ub[norm("a")] = {"ticker": "111111", "oso_qty": 10}
        orig = io.fills

        def fail_buy(side):
            if side == "buy":
                return None
            return orig(side)

        with patch.object(io, "fills", side_effect=fail_buy):
            t = _at(13, 41)
            while t <= _at(13, 55):
                clk.set(t)
                eng.step(t)
                t += timedelta(minutes=1)
        self.assertIn("111111", eng._rest)
        self.assertTrue(eng.done)
        self.assertEqual(len(notified), 1)
        self.assertIn("111111", notified[0])


# --- 아래: 사건 기록(events) ---


class _FailIO(FakeIO):
    """조회 실패 재현용 — fail 집합에 든 조회는 None."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.fail = set()

    def fills(self, side):
        return None if "fills" in self.fail else super().fills(side)

    def unfilled(self, side):
        return None if "unfilled" in self.fail else super().unfilled(side)

    def tradable(self):
        return None if "tradable" in self.fail else super().tradable()


def _evlog(tmp, clock):
    p = os.path.join(tmp, "ev.jsonl")
    return watch_events.EventLog(p, clock), p


def _read_evs(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _is_subseq(hay, needle):
    it = iter(hay)
    return all(n in it for n in needle)


class EventOrderTest(unittest.TestCase):
    def test_touch_judge_send_fill_cancel_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            policies = {"A": _pol(pre_buy=lambda c, now: (True, None, False),
                                   cancel_unfilled_at="13:15:00",
                                   tp_mult=1.04, close_at="13:45:00")}
            eng = we.Engine(E, URL, [_cand("111111")], policies, io, clk,
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            events=log)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))  # 닿음→판정→주문
            io.bf[norm("B_111111")] = {"qty": 4, "price": 4900}
            io.ub[norm("B_111111")] = {"ticker": "111111", "oso_qty": 6}
            eng.state.set_poke()
            eng.step(_at(13, 5, 31))  # 부분 체결
            eng.step(_at(13, 15))  # 미체결 취소
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        evs = [r["ev"] for r in recs]
        self.assertTrue(_is_subseq(evs, ["touch", "judge", "send", "fill", "cancel"]))
        send = next(r for r in recs if r["ev"] == "send")
        self.assertEqual((send["t"], send["qty"], send["kind"],
                          send["status"], send["no"]),
                         ("111111", 10, "limit", "submitted", "B_111111"))
        self.assertIn("ms", send)
        judge = next(r for r in recs if r["ev"] == "judge")
        self.assertEqual((judge["t"], judge["ok"]), ("111111", True))
        fill = next(r for r in recs if r["ev"] == "fill")
        self.assertEqual((fill["t"], fill["qty"], fill["total"]),
                         ("111111", 4, 4))
        cancel = next(r for r in recs if r["ev"] == "cancel")
        self.assertEqual((cancel["t"], cancel["ok"], cancel["why"]),
                         ("111111", True, "시간"))

    def test_start_cand_end_via_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(14, 0))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            notified = []
            eng = we.Engine(E, URL, [_cand("111111", "A"), _cand("222222", "B")],
                            {"A": _pol(end="13:30:00"), "B": _pol(end="13:30:00")},
                            io, clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, notify=notified.append, events=log)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                eng.run()
            recs = _read_evs(path)
        start = recs[0]
        self.assertEqual(start["ev"], "start")
        self.assertEqual((start["day"], start["cands"], start["srcs"],
                          start["max_slots"]),
                         (E, 2, ["A", "B"], 5))
        self.assertEqual(set(start["policies"]), {"A", "B"})
        cands = [r for r in recs if r["ev"] == "cand"]
        self.assertEqual(sorted(r["t"] for r in cands), ["111111", "222222"])
        end = recs[-1]
        self.assertEqual((end["ev"], end["done"]), ("end", "완료"))
        self.assertIn("ordered", end["stats"])


class EventCloseCancelTest(unittest.TestCase):
    def test_tp_cancel_leaves_cancel_event_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 45))
            io = FakeIO(rows=[_row("111111", q1=10, sell_ord="S1", tp_price=5200,
                                   sell_status="tp_open")],
                        bf={"B_111111": {"qty": 10, "price": 5000}},
                        us={"S1": {"ticker": "111111", "oso_qty": 10}},
                        trad={"111111": 10})
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")],
                            {"A": _pol(tp_mult=1.04, close_at="13:45:00")},
                            io, clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, events=log)
            with patch.object(we.chase_engine, "cancel_confirmed",
                              return_value=True) as cc:
                self.assertTrue(eng._close_srcs({"A"}, io.day_rows(), "13:45"))
            self.assertEqual(cc.call_count, 1)
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        cancels = [r for r in recs if r["ev"] == "cancel"]
        self.assertEqual(len(cancels), 1)
        c = cancels[0]
        self.assertEqual((c["t"], c["no"], c["ok"], c["why"]),
                         ("111111", "S1", True, "익절취소"))
        self.assertIn("ms", c)


class EventQueryTest(unittest.TestCase):
    def test_fail_streak_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = _FailIO()
            io.fail.add("fills")
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                            clk, max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            events=log)
            eng.step(_at(13, 5))  # 실패 1
            eng.step(_at(13, 5, 31))  # 재시도 실패 2
            io.fail.clear()
            eng.step(_at(13, 6, 2))  # 성공 — 복구
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        fails = [r for r in recs if r["ev"] == "query_fail"]
        self.assertEqual([f["streak"] for f in fails], [1, 2])
        self.assertIn("fills_buy", fails[0]["which"])
        self.assertIn("fills_sell", fails[0]["which"])
        oks = [r for r in recs if r["ev"] == "query_ok"]
        self.assertEqual(len(oks), 1)
        self.assertAlmostEqual(oks[0]["after_s"], 62.0)


class EventSkipTest(unittest.TestCase):
    def test_same_reason_once_then_new_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")],
                            {"A": _pol(max_orders=10)}, io, clk,
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            day_budget=0, events=log)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))  # 돈 부족 (일반 주문은 감시에서 빠짐)
            eng.watching.add("111111")
            eng.step(_at(13, 5, 1))  # 같은 이유 — 추가 없음
            eng._day_budget = 10 ** 9
            eng._src_n["A"] = 10
            eng.watching.add("111111")
            eng.step(_at(13, 5, 2))  # 상한 — 이유 바뀜 → 기록
            eng.step(_at(13, 5, 3))  # 같은 이유 — 추가 없음 (상한은 감시 유지)
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        skips = [r for r in recs if r["ev"] == "skip"]
        self.assertEqual([(s["t"], s["why"]) for s in skips],
                         [("111111", "돈"), ("111111", "상한")])
        self.assertIn("used", skips[0])
        self.assertIn("budget_left", skips[0])
        touches = [r for r in recs if r["ev"] == "touch"]
        self.assertEqual(len(touches), 1)  # 처음 1회만


class EventExceptTest(unittest.TestCase):
    def test_exception_carries_location_and_snap_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            notified = []
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)

            def boom(c, now):
                raise RuntimeError("pre-buy boom")

            eng = we.Engine(E, URL, [_cand("111111")],
                            {"A": _pol(pre_buy=boom)}, io, clk,
                            max_slots=5, finish_at="13:50:00", tp_price=_tp,
                            notify=notified.append, events=log)
            eng.state.update_px("111111", 5000)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                stats = eng.run()
            recs = _read_evs(path)
        self.assertEqual(stats["fatal"], "RuntimeError('pre-buy boom')")
        self.assertTrue(any("위치: 매수 판정 111111" in e
                            for e in stats["errors"]))
        self.assertIn("위치: 매수 판정 111111", notified[0])
        errs = [r for r in recs if r["ev"] == "error"]
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["at"], "매수 판정 111111")
        self.assertTrue(errs[0]["trace"])
        self.assertLessEqual(len(errs[0]["trace"]), 5)
        snaps = [r for r in recs if r["ev"] == "snap"]
        self.assertEqual(len(snaps), 2)  # 정상 바퀴 1 + 예외 때 1
        ei = next(i for i, r in enumerate(recs) if r["ev"] == "error")
        self.assertEqual(recs[ei - 1]["ev"], "snap")  # 마지막 snap 이 error 바로 앞
        ends = [r for r in recs if r["ev"] == "end"]
        self.assertEqual(ends[0]["done"], "예외")

    def test_location_without_events(self):
        notified = []
        clk = FakeClock(_at(13, 5))
        io = FakeIO()

        def boom(c, now):
            raise RuntimeError("x")

        eng = we.Engine(E, URL, [_cand("111111")],
                        {"A": _pol(pre_buy=boom)}, io, clk,
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)  # events 없음
        eng.state.update_px("111111", 5000)
        with patch.object(we, "sse_loop", lambda *a, **k: None):
            stats = eng.run()
        self.assertTrue(any("위치: 매수 판정 111111" in e
                            for e in stats["errors"]))
        self.assertIn("위치: 매수 판정 111111", notified[0])


class EventNoEffectTest(unittest.TestCase):
    def _drive(self, eng, io):
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        io.bf[norm("B_111111")] = {"qty": 10, "price": 4900}
        eng.state.set_poke()
        eng.step(_at(13, 5, 31))
        eng.step(_at(13, 15))

    def _build(self, events):
        io = FakeIO()
        policies = {"A": _pol(pre_buy=lambda c, now: (True, None, False),
                               cancel_unfilled_at="13:15:00",
                               tp_mult=1.04, close_at="13:45:00")}
        eng = we.Engine(E, URL, [_cand("111111")], policies, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        events=events)
        return eng, io

    def test_io_calls_identical_with_and_without_events(self):
        eng0, io0 = self._build(None)
        self._drive(eng0, io0)
        with tempfile.TemporaryDirectory() as tmp:
            log, path = _evlog(tmp, FakeClock(_at(13, 5)))
            eng1, io1 = self._build(log)
            self._drive(eng1, io1)
            self.assertTrue(log.flush())
            self.assertTrue(_read_evs(path))  # 기록은 남음
        self.assertEqual(io0.calls, io1.calls)


class EventThrowingLoggerTest(unittest.TestCase):
    def test_logger_exception_does_not_stop_trading(self):
        class Boom:
            def log(self, *a, **k):
                raise RuntimeError("boom")

        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        events=Boom())
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))  # 예외 없이 매수까지
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])


class EventRecordSafeTest(unittest.TestCase):
    def test_snap_live_boom_step_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                            clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, day_budget=10 ** 9, events=log)
            eng.state.update_px("111111", 5000)
            with patch.object(we.Engine, "_snap_live",
                              side_effect=RuntimeError("snap boom")):
                eng.step(_at(13, 5))  # snap 계산 터져도 바퀴 계속
            self.assertTrue(log.flush())
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])

    def test_budget_left_boom_step_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                            clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, day_budget=10 ** 9, events=log)
            eng.state.update_px("111111", 5000)
            with patch.object(we.Engine, "_ev_budget_left",
                              side_effect=RuntimeError("left boom")):
                eng.step(_at(13, 5))  # snap 쪽 남은 금액 계산 터져도 계속
            self.assertTrue(log.flush())
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])

    def test_spent_boom_snap_swallowed_but_budget_qty_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                            clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, day_budget=10 ** 9, events=log)
            eng.state.update_px("111111", 5000)
            with patch.object(we.Engine, "_spent_amount",
                              side_effect=RuntimeError("spent boom")):
                with self.assertRaises(RuntimeError):
                    eng.step(_at(13, 5))  # _budget_qty 경로는 그대로 올림
            self.assertTrue(log.flush())
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])

    def test_fatal_note_boom_still_cancels_rest(self):
        notified = []
        io = IocFakeIO()
        io.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                 "message": ""}}
        clk = FakeClock(_at(13, 5))
        with tempfile.TemporaryDirectory() as tmp:
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111", "A")],
                            {"A": _pol(ioc=True, rest_s=10)},
                            io, clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, notify=notified.append, events=log)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))  # 매수 — 걸어두기 상태
            self.assertIn("111111", eng._rest)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                with patch.object(we.Engine, "step",
                                  side_effect=RuntimeError("boom")):
                    with patch.object(we.Engine, "_emit_snap",
                                      side_effect=RuntimeError("snap boom")):
                        with patch.object(we.chase_engine,
                                          "cancel_confirmed",
                                          return_value=True) as cc:
                            stats = eng.run()
        self.assertEqual(stats["fatal"], "RuntimeError('boom')")
        self.assertTrue(any(c.args[1:3] == ("a", "111111")
                            for c in cc.call_args_list))
        self.assertEqual(len(notified), 1)

    def test_swallowed_warns_once(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            fio = FakeIO()
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, fio,
                            clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, events=log)
            with patch.object(we.Engine, "_snap_live",
                              side_effect=RuntimeError("x")):
                with contextlib.redirect_stdout(buf):
                    eng._emit_snap(_at(13, 5), [], 0, 0)
                    eng._emit_snap(_at(13, 5, 1), [], 0, 0)
        self.assertEqual(buf.getvalue().count("기록 계산 실패"), 1)


class EventWhereTest(unittest.TestCase):
    def test_pre_buy_boom_with_rest_keeps_where(self):
        notified = []
        fio = IocFakeIO()
        fio.buy_res = {"111111": {"order_no": "a", "status": "submitted",
                                  "message": ""}}
        clk = FakeClock(_at(13, 5))
        gate = {"boom": False}

        def pre_buy(c, now):
            if gate["boom"]:
                raise RuntimeError("pre-buy boom")
            return True, None, False

        with tempfile.TemporaryDirectory() as tmp:
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111", "A"),
                                    _cand("222222", "A")],
                            {"A": _pol(ioc=True, rest_s=10,
                                         pre_buy=pre_buy)},
                            fio, clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, notify=notified.append, events=log)
            eng.state.update_px("111111", 5000)
            eng.step(_at(13, 5))  # 111111 매수 — 걸어두기 상태
            self.assertIn("111111", eng._rest)
            gate["boom"] = True
            eng.state.update_px("222222", 5000)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                with patch.object(we.chase_engine, "cancel_confirmed",
                                  return_value=True) as cc:
                    stats = eng.run()
            recs = _read_evs(path)
        self.assertEqual(stats["fatal"], "RuntimeError('pre-buy boom')")
        self.assertTrue(any(c.args[1:3] == ("a", "111111")
                            for c in cc.call_args_list))
        self.assertTrue(any("위치: 매수 판정 222222" in e
                            for e in stats["errors"]))
        self.assertEqual(len(notified), 1)
        self.assertIn("위치: 매수 판정 222222", notified[0])
        errs = [r for r in recs if r["ev"] == "error"]
        self.assertEqual([e["at"] for e in errs], ["매수 판정 222222"])

    def test_cleanup_boom_logged_with_cleanup_step(self):
        notified = []
        fio = FakeIO()
        clk = FakeClock(_at(13, 5))

        def boom(c, now):
            raise RuntimeError("pre-buy boom")

        with tempfile.TemporaryDirectory() as tmp:
            log, path = _evlog(tmp, clk)
            eng = we.Engine(E, URL, [_cand("111111")],
                            {"A": _pol(pre_buy=boom)}, fio,
                            clk, max_slots=5, finish_at="13:50:00",
                            tp_price=_tp, notify=notified.append, events=log)
            eng.state.update_px("111111", 5000)
            with patch.object(we, "sse_loop", lambda *a, **k: None):
                with patch.object(we.Engine, "_close_srcs",
                                  side_effect=RuntimeError("close boom")):
                    stats = eng.run()
            recs = _read_evs(path)
        self.assertEqual(stats["fatal"], "RuntimeError('pre-buy boom')")
        self.assertEqual(len(stats["errors"]), 1)
        errs = [r for r in recs if r["ev"] == "error"]
        self.assertEqual([e["at"] for e in errs],
                         ["매수 판정 111111", "체결 조회"])
        self.assertIn("추가 예외", errs[1]["msg"])


class StepTickerTest(unittest.TestCase):
    def test_digit_and_mixed(self):
        self.assertEqual(we._step_ticker("매수 판정 111111"), "111111")
        self.assertEqual(we._step_ticker("매수 주문 0039P0"), "0039P0")

    def test_not_ticker(self):
        for bad in ["정리", "체결 조회", "ABCDEF", "0039p0", "AB12", "1234567"]:
            with self.subTest(bad=bad):
                self.assertIsNone(we._step_ticker(bad))


# --- 아래: 주문 알림 종목 필터 ---


class OrderPokeFilterTest(unittest.TestCase):
    """주문 알림("00") 종목 필터 — 내 후보 알림에만 조회 신호."""

    @staticmethod
    def _feed(st, payload):
        we.feed_line(st, "data: " + json.dumps({"channel": "00", "payload": payload}))

    def test_mine_none_pokes_all(self):
        st = we.WatchState()
        self.assertIsNone(st.mine)
        for payload in ({"9001": "A999999"}, {"9001": "A005930"}, {},
                        {"9001": ""}, None):
            with self.subTest(payload=payload):
                self._feed(st, payload)
                self.assertTrue(st.take_poke())

    def test_mine_pokes_own_forms(self):
        st = we.WatchState()
        st.mine = {"005930"}
        for code in ("A005930", "005930", "005930_AL"):
            with self.subTest(code=code):
                self._feed(st, {"9001": code})
                self.assertTrue(st.take_poke())

    def test_mine_ignores_foreign(self):
        st = we.WatchState()
        st.mine = {"005930"}
        for code in ("A999999", "999999", "999999_AL"):
            with self.subTest(code=code):
                self._feed(st, {"9001": code})
                self.assertFalse(st.take_poke())

    def test_unknown_ticker_pokes(self):
        st = we.WatchState()
        st.mine = {"005930"}
        for payload in ({}, {"9001": None}, {"9001": ""}, {"9001": "  "},
                        {"9001": "12345"}, {"9001": "1234567"},
                        {"9001": "A1234567"}, {"9001": "??????"},
                        {"9001": [1234]}, {"9001": 123456},
                        {"9001": "가나마바사아"}, None, [], "x"):
            with self.subTest(payload=payload):
                self._feed(st, payload)
                self.assertTrue(st.take_poke())
        we.feed_line(st, "data: " + json.dumps({"channel": "00"}))  # payload 키 없음
        self.assertTrue(st.take_poke())

    def test_alnum_code(self):
        st = we.WatchState()
        st.mine = {"0126Z0"}
        self._feed(st, {"9001": "A0126Z0"})
        self.assertTrue(st.take_poke())
        st.mine = {"005930"}
        self._feed(st, {"9001": "A0126Z0"})
        self.assertFalse(st.take_poke())


class EngineMineTest(unittest.TestCase):
    """Engine 은 후보 dict 를 상태와 공유 — 늦게 추가된 후보 알림도 조회."""

    def _eng(self):
        return we.Engine(E, URL, [_cand("005930")], {"A": _pol()}, FakeIO(),
                         FakeClock(_at(13, 5)),
                         max_slots=5, finish_at="13:50:00", tp_price=_tp)

    def test_mine_is_cands(self):
        eng = self._eng()
        self.assertIn("005930", eng.state.mine)
        eng.cands["123456"] = _cand("123456")
        self.assertIn("123456", eng.state.mine)

    def test_late_cand_pokes(self):
        eng = self._eng()
        line = "data: " + json.dumps({"channel": "00", "payload": {"9001": "A123456"}})
        we.feed_line(eng.state, line)
        self.assertFalse(eng.state.take_poke())
        eng.cands["123456"] = _cand("123456")
        we.feed_line(eng.state, line)
        self.assertTrue(eng.state.take_poke())

    def test_empty_cands_ledger(self):
        io = FakeIO(rows=[_row("111111", src="A", ord1="X1"),
                          _row("222222", src="Z", ord1="X2"),
                          _row("333333", src="A", ord1=None)])
        eng = we.Engine(E, URL, [], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        for code, want in (("A111111", True), ("A222222", False),
                           ("A333333", False)):
            with self.subTest(code=code):
                we.feed_line(eng.state, "data: " + json.dumps(
                    {"channel": "00", "payload": {"9001": code}}))
                self.assertEqual(eng.state.take_poke(), want)


class ForeignPokeRefreshTest(unittest.TestCase):
    """남의 종목 알림은 조회 안 함 — 정기 간격(30초)이 지나면 조회."""

    def test_foreign_no_query_until_interval(self):
        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("005930")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        t0 = _at(13, 5)
        eng.step(t0)
        n = [0]
        orig = io.fills

        def counting(side):
            n[0] += 1
            return orig(side)

        io.fills = counting
        we.feed_line(eng.state, "data: " + json.dumps(
            {"channel": "00", "payload": {"9001": "A999999"}}))
        eng._refresh(t0 + timedelta(seconds=10))
        self.assertEqual(n[0], 0)
        self.assertFalse(eng._fresh)
        self.assertEqual(eng.last_fill_check, t0)
        eng._refresh(t0 + timedelta(seconds=31))
        self.assertGreater(n[0], 0)
        self.assertTrue(eng._fresh)


class SettleTest(unittest.TestCase):
    def test_pnl_close_to_expected(self):
        notified = []
        io = FakeIO(rows=[
            _row("111111", name="가나", fq1=100, fp1=10000.0,
                 sell_qty=100, sell_px=10500.0),
            _row("222222", name="다라", fq1=200, fp1=5000.0,
                 sell_qty=200, sell_px=4700.0),
        ])
        policies = {"A": _pol()}
        eng = we.Engine(E, URL, [_cand("111111", "A", name="가나"),
                                 _cand("222222", "A", name="다라")],
                        policies, io, FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp,
                        notify=notified.append)
        rows = {r["ticker"]: r for r in eng._settle()}
        self.assertEqual(len(rows), 2)
        self.assertLessEqual(abs(rows["111111"]["pnl"] - 47592), 1)
        self.assertLessEqual(abs(rows["222222"]["pnl"] - (-62171)), 1)
        eng._summarize()
        self.assertEqual(len(notified), 1)
        msg = notified[0]
        first = msg.splitlines()[0]
        total = sum(r["pnl"] for r in rows.values())
        cost = sum(r["sq"] * r["bp"] for r in rows.values()
                   if r["pnl"] is not None)
        pct = total / cost * 100
        self.assertLessEqual(abs(total - (-14579)), 1)
        self.assertIn(f"{total:+,}", first)
        self.assertIn(f"(매수금의 {pct:+.1f}%)", first)
        self.assertIn("2종목", first)
        self.assertIn("가나", msg)
        self.assertIn("다라", msg)
        self.assertIn(
            f"합계 약 {total:+,}원 (매수금의 {pct:+.1f}%, 수수료·세금 뺀 추정)",
            msg)


class SettleEmptyTest(unittest.TestCase):
    def test_no_fill_no_order_reports_none(self):
        notified = []
        io = FakeIO()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp, notify=notified.append)
        eng._summarize()
        self.assertEqual(len(notified), 1)
        self.assertIn("매매 없음", notified[0].splitlines()[0])


class SettlePartialTest(unittest.TestCase):
    def test_partial_sell_only_sold_pnl_and_leftover(self):
        notified = []
        io = FakeIO(rows=[_row("111111", name="부분종목", fq1=100, fp1=5000,
                               sell_qty=40, sell_px=5500)])
        eng = we.Engine(E, URL, [_cand("111111", name="부분종목")],
                        {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp, notify=notified.append)
        rows = eng._settle()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        exp = int(round(40 * 5500 * (1 - we.FEE - we.SELL_TAX)
                        - 40 * 5000 * (1 + we.FEE)))
        self.assertEqual(r["pnl"], exp)
        self.assertEqual(r["left"], 60)
        eng._summarize()
        msg = notified[0]
        self.assertIn("남은 60주", msg)
        self.assertIn("보유 1종목", msg.splitlines()[0])


class SettleMissingPxTest(unittest.TestCase):
    def test_sell_px_none_reports_uncomputable(self):
        notified = []
        io = FakeIO(rows=[_row("111111", name="미확인종목", fq1=10, fp1=5000,
                               sell_qty=10, sell_px=None)])
        eng = we.Engine(E, URL, [_cand("111111", name="미확인종목")],
                        {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp, notify=notified.append)
        rows = eng._settle()
        self.assertIsNone(rows[0]["pnl"])
        eng._summarize()  # 예외 없이
        self.assertIn("계산불가", notified[0])
        self.assertTrue(notified[0].startswith("⚠ "))

    def test_settle_prefers_bf_over_stale_ledger(self):
        io = FakeIO(rows=[_row("111111", fq1=50, fp1=5000)])
        eng = we.Engine(E, URL, [_cand("111111")],
                        {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp)
        eng.bf = {norm("B_111111"): {"qty": 100, "price": 5050}}
        rows = eng._settle()
        self.assertEqual(rows[0]["bq"], 100)
        self.assertEqual(rows[0]["bp"], 5050)


class SettleFailTest(unittest.TestCase):
    def test_day_rows_error_still_notifies(self):
        notified = []
        io = FakeIO(rows=[_row("111111", fq1=10, fp1=5000)])
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp, notify=notified.append)
        with patch.object(io, "day_rows", side_effect=RuntimeError("boom")):
            eng._summarize()
        self.assertEqual(len(notified), 1)
        self.assertIn("정산 계산 실패", notified[0])
        self.assertTrue(notified[0].startswith("⚠ "))
        self.assertIn("자리 ", notified[0])

    def test_fail_with_errors_single_suffix(self):
        notified = []
        io = FakeIO(rows=[_row("111111", fq1=10, fp1=5000)])
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)), max_slots=5, finish_at="13:50:00",
                        tp_price=_tp, notify=notified.append)
        eng.stats["errors"] = ["e1", "e2"]
        with patch.object(io, "day_rows", side_effect=RuntimeError("boom")):
            eng._summarize()
        self.assertEqual(len(notified), 1)
        first = notified[0].splitlines()[0]
        self.assertIn("정산 계산 실패·오류 2", first)
        self.assertEqual(first.count("·오류"), 1)
        self.assertTrue(first.startswith("⚠ "))
        self.assertIn("오류: e1", notified[0])


class BothRefreshTest(unittest.TestCase):
    def test_refresh_calls_both_once_each_in_order(self):
        io = FakeIO()
        calls: list[str] = []
        ub = {"UB1": {"ticker": "777777", "oso_qty": 1}}

        def unfilled_both():
            calls.append("unfilled_both")
            return ub, {}

        def fills_both():
            calls.append("fills_both")
            return {}, {}

        def tradable():
            calls.append("tradable")
            return {}

        io.unfilled_both = unfilled_both
        io.fills_both = fills_both
        io.tradable = tradable
        eng = we.Engine(E, URL, [_cand("777777")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp)
        with patch.object(io, "fills",
                          side_effect=AssertionError("fills 호출 금지")) as mfills, \
                patch.object(io, "unfilled",
                             side_effect=AssertionError("unfilled 호출 금지")) as munfilled:
            self.assertTrue(eng._refresh(_at(13, 5)))
        self.assertEqual(calls, ["unfilled_both", "fills_both", "tradable"])
        mfills.assert_not_called()
        munfilled.assert_not_called()
        self.assertEqual(eng.ub, ub)


# --- 아래: fast 모드(가격 트리거 + 뒤 조회) ---


import concurrent.futures
import copy


class FakeBg:
    """가짜 bg — submit 순간 fn 을 돌려 값을 잡아 두고 finish() 때 끝낸다."""

    def __init__(self):
        self.submits = 0
        self._pending = []

    def submit(self, fn):
        self.submits += 1
        fut = concurrent.futures.Future()
        try:
            res = fn()
        except Exception as exc:
            self._pending.append((fut, exc, True))
        else:
            self._pending.append((fut, copy.deepcopy(res), False))
        return fut

    def finish(self):
        while self._pending:
            fut, val, is_exc = self._pending.pop(0)
            if is_exc:
                fut.set_exception(val)
            else:
                fut.set_result(val)


def _fast_eng(io, clk, cands, policies, bg, **kw):
    kw.setdefault("max_slots", 5)
    kw.setdefault("finish_at", "13:50:00")
    kw.setdefault("tp_price", _tp)
    return we.Engine(E, URL, cands, policies, io, clk, fast=True, bg=bg, **kw)


class FastTest(unittest.TestCase):
    def test_fast_false_no_hook_no_bg(self):
        io = FakeIO()
        bg = FakeBg()
        eng = we.Engine(E, URL, [_cand("111111")], {"A": _pol()}, io,
                        FakeClock(_at(13, 5)),
                        max_slots=5, finish_at="13:50:00", tp_price=_tp, bg=bg)
        self.assertIsNone(eng.state.on_px)
        eng.state.update_px("111111", 5000)
        eng.step(_at(13, 5))
        eng.state.set_poke()
        eng.step(_at(13, 5, 31))
        self.assertEqual(bg.submits, 0)
        eng.state.publish("111111", 5000)
        self.assertFalse(eng._wake.is_set())

    def test_hit_wakes_once_per_descent(self):
        clk = FakeClock(_at(13, 5))
        eng = _fast_eng(FakeIO(), clk, [_cand("111111")], {"A": _pol()},
                         FakeBg())
        eng.state.publish("111111", 6000)  # 위 — 안 섬
        self.assertFalse(eng._wake.is_set())
        eng.state.publish("111111", 5000)  # 닿음 — 섬
        self.assertTrue(eng._wake.is_set())
        eng._wake.clear()
        eng.state.publish("111111", 4990)  # 같은 자리 반복 — 안 섬
        self.assertFalse(eng._wake.is_set())
        eng.state.publish("111111", 6000)  # 위로 — 아래 자리 해제
        eng._wake.clear()
        eng.state.publish("111111", 5000)  # 새로 내려옴 — 섬
        self.assertTrue(eng._wake.is_set())

    def test_touch_and_back_orders_within_keep(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, FakeBg())
        eng.step(_at(13, 5))  # 첫 동기 조회
        clk.set(_at(13, 5, 10))
        eng.state.publish("111111", 5000)
        eng.state.publish("111111", 6000)  # 같은 바퀴 안에 위로 복귀
        eng.step(_at(13, 5, 10))  # 마지막 가격은 위지만 0초 전 닿음 → 주문
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])

    def test_touch_and_back_stale_no_order(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, FakeBg())
        eng.step(_at(13, 5))
        clk.set(_at(13, 5, 10))
        eng.state.publish("111111", 5000)
        eng.state.publish("111111", 6000)
        clk.set(_at(13, 5, 11))
        eng.step(_at(13, 5, 11))  # 0.5초 초과 — 주문 없음
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertIn("111111", eng.watching)

    def test_bg_query_orders_other_ticker_while_pending(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        bg = FakeBg()
        eng = _fast_eng(io, clk, [_cand("111111"), _cand("222222")],
                         {"A": _pol()}, bg)
        eng.step(_at(13, 5))
        clk.set(_at(13, 5, 10))
        eng.state.set_poke()
        eng.state.publish("222222", 5000)
        eng.step(_at(13, 5, 10))  # 조회 미완 + 새 종목 즉시 주문
        self.assertEqual(bg.submits, 1)
        self.assertIsNotNone(eng._job)
        self.assertFalse(eng._job.done())
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "222222", 10, 5000)])
        bg.finish()

    def test_ioc_sent_after_query_start_not_settled(self):
        clk = FakeClock(_at(13, 5))
        io = IocFakeIO()
        bg = FakeBg()
        eng = _fast_eng(io, clk, [_cand("111111", "A")],
                         {"A": _pol(ioc=True)}, bg)
        t0 = _at(13, 5)
        eng.step(t0)  # 첫 동기 조회
        eng.state.set_poke()
        t1 = t0 + timedelta(seconds=1)
        clk.set(t1)
        eng.step(t1)  # bg 조회 시작
        self.assertEqual(bg.submits, 1)
        t2 = t0 + timedelta(seconds=2)
        clk.set(t2)
        eng.state.publish("111111", 5000)
        eng.step(t2)  # 조회 중 IOC 송신
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        bg.finish()
        eng.state.publish("111111", 6000)
        t3 = t0 + timedelta(seconds=3)
        clk.set(t3)
        eng.step(t3)  # 시작 시각 기준이라 확정 안 됨
        self.assertIn("111111", eng._ioc_inflight)
        self.assertEqual(len([c for c in io.calls if c[0] == "buy"]), 1)
        eng.state.set_poke()
        t4 = t0 + timedelta(seconds=5)
        clk.set(t4)
        eng.step(t4)  # 송신 2초 뒤 시작한 조회
        self.assertEqual(bg.submits, 2)
        bg.finish()
        t5 = t0 + timedelta(seconds=6)
        clk.set(t5)
        eng.step(t5)
        self.assertNotIn("111111", eng._ioc_inflight)

    def test_bg_query_slot_blocks_second(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        bg = FakeBg()
        eng = _fast_eng(io, clk, [_cand("111111"), _cand("222222")],
                         {"A": _pol()}, bg, max_slots=1)
        eng.step(_at(13, 5))
        clk.set(_at(13, 5, 10))
        eng.state.set_poke()
        eng.state.publish("111111", 5000)
        eng.step(_at(13, 5, 10))  # 조회 제출 + 1건 주문
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        eng.state.publish("222222", 5000)
        clk.set(_at(13, 5, 11))
        eng.step(_at(13, 5, 11))  # 조회 중 — 자리 막힘
        self.assertFalse(eng._job.done())
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        self.assertIn("222222", eng.watching)
        bg.finish()

    def test_bg_query_budget_blocks_second(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        bg = FakeBg()
        eng = _fast_eng(io, clk, [_cand("111111"), _cand("222222")],
                         {"A": _pol()}, bg, day_budget=50_000)
        eng.step(_at(13, 5))
        clk.set(_at(13, 5, 10))
        eng.state.set_poke()
        eng.state.publish("111111", 5000)
        eng.step(_at(13, 5, 10))  # 조회 제출 + 1건 주문
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        eng.state.publish("222222", 5000)
        clk.set(_at(13, 5, 11))
        eng.step(_at(13, 5, 11))  # 조회 중 — 돈 막힘
        self.assertFalse(eng._job.done())
        self.assertEqual([c for c in io.calls if c[0] == "buy"],
                         [("buy", "111111", 10, 5000)])
        bg.finish()

    def test_cancel_during_query_discards_result(self):
        io = FakeIO(rows=[_row("111111", ord1="U1", q1=10)],
                    ub={"U1": {"ticker": "111111", "oso_qty": 10}})
        bg = FakeBg()
        clk = FakeClock(_at(13, 5))
        eng = _fast_eng(io, clk, [_cand("222222")], {"A": _pol()}, bg)
        t0 = _at(13, 5)
        eng.step(t0)
        self.assertIn("U1", eng.ub)
        eng.state.set_poke()
        t1 = t0 + timedelta(seconds=10)
        clk.set(t1)
        eng.step(t1)  # bg 조회 제출 (U1 담은 채로 잡힘)
        self.assertEqual(bg.submits, 1)
        io.ub.pop("U1")  # broker 에서 취소 확인
        eng._buy_cancel_ok("U1", "111111")
        self.assertNotIn("U1", eng.ub)
        bg.finish()
        t2 = t0 + timedelta(seconds=11)
        clk.set(t2)
        eng.step(t2)  # 묵은 결과 버림 + 새 조회 시작
        self.assertNotIn("U1", eng.ub)
        self.assertEqual(bg.submits, 2)
        self.assertFalse(eng._job.done())

    def test_close_time_drains_then_sync(self):
        io = FakeIO(rows=[_row("111111", q1=50)],
                    bf={"B_111111": {"qty": 50, "price": 8000}},
                    trad={"111111": 50})
        bg = FakeBg()
        clk = FakeClock(_at(13, 5))
        eng = _fast_eng(io, clk, [_cand("111111", qty=50)],
                         {"A": _pol(tp_mult=1.04, close_at="13:45:00")}, bg)
        eng.step(_at(13, 5))  # 익절 50
        self.assertEqual([c for c in io.calls if c[0] == "sell"],
                         [("sell", "111111", 50, 8320)])
        eng.state.set_poke()
        clk.set(_at(13, 44, 50))
        eng.step(_at(13, 44, 50))  # bg 조회 제출
        self.assertEqual(bg.submits, 1)
        self.assertFalse(eng._job.done())
        bg.finish()
        clk.set(_at(13, 45))
        eng.step(_at(13, 45))  # 돌던 조회 받아 처리 + 정리
        self.assertTrue(eng._fresh)
        self.assertEqual(bg.submits, 1)
        self.assertIsNone(eng._job)
        mkts = [c for c in io.calls if c[0] == "sell" and c[3] is None]
        self.assertEqual(mkts, [("sell", "111111", 50, None)])
        clk.set(_at(13, 45, 31))
        eng.step(_at(13, 45, 31))  # 이후 동기 조회
        self.assertEqual(bg.submits, 1)
        self.assertTrue(eng._fresh)

    def test_bg_none_result_fails_like_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = _FailIO()
            log, path = _evlog(tmp, clk)
            bg = FakeBg()
            eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, bg,
                            events=log)
            t0 = _at(13, 5)
            eng.step(t0)
            io.fail.add("tradable")
            eng.state.set_poke()
            t1 = t0 + timedelta(seconds=10)
            clk.set(t1)
            eng.step(t1)
            self.assertEqual(bg.submits, 1)
            bg.finish()
            t2 = t0 + timedelta(seconds=11)
            clk.set(t2)
            eng.step(t2)
            self.assertFalse(eng._fresh)
            self.assertEqual(eng._refresh_fail_at, t1)
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        fails = [r for r in recs if r["ev"] == "query_fail"]
        self.assertEqual(len(fails), 1)
        self.assertIn("tradable", fails[0]["which"])

    def test_bg_exception_propagates_and_force_recovers(self):
        io = FakeIO()
        bg = FakeBg()
        clk = FakeClock(_at(13, 5))
        eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, bg)
        t0 = _at(13, 5)
        eng.step(t0)
        with patch.object(io, "fills", side_effect=RuntimeError("boom")):
            eng.state.set_poke()
            t1 = t0 + timedelta(seconds=10)
            clk.set(t1)
            eng.step(t1)  # 제출은 됨 (예외는 잡아 둠)
        self.assertEqual(bg.submits, 1)
        self.assertFalse(eng._job.done())
        bg.finish()
        t2 = t0 + timedelta(seconds=11)
        clk.set(t2)
        with self.assertRaises(RuntimeError):
            eng.step(t2)
        self.assertIsNone(eng._job)
        with patch.object(io, "fills", side_effect=RuntimeError("boom")):
            eng.state.set_poke()
            t3 = t0 + timedelta(seconds=12)
            clk.set(t3)
            eng.step(t3)
        self.assertEqual(bg.submits, 2)
        bg.finish()
        t4 = t0 + timedelta(seconds=13)
        clk.set(t4)
        n = [0]
        orig_fills = io.fills

        def counting(side):
            n[0] += 1
            return orig_fills(side)

        io.fills = counting
        self.assertTrue(eng._refresh(t4, force=True))  # 묵은 예외 무시 + 새로 조회
        self.assertEqual(n[0], 2)  # buy·sell 실제 조회
        self.assertTrue(eng._fresh)
        self.assertEqual(eng.last_fill_check, t4)
        self.assertEqual(bg.submits, 2)
        self.assertIsNone(eng._job)

    def test_force_refresh_within_interval_still_queries(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, FakeBg())
        t0 = _at(13, 5)
        eng.step(t0)  # 첫 동기 조회
        n = [0]
        orig_fills = io.fills

        def counting(side):
            n[0] += 1
            return orig_fills(side)

        io.fills = counting
        t1 = t0 + timedelta(seconds=10)
        clk.set(t1)
        self.assertTrue(eng._refresh(t1, force=True))  # poke 없이 30초 안 — 그래도 조회
        self.assertEqual(n[0], 2)
        self.assertTrue(eng._fresh)
        self.assertEqual(eng.last_fill_check, t1)

    def test_hit_stale_by_query_clock_no_order(self):
        clk = FakeClock(_at(13, 5))
        io = FakeIO()
        eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, FakeBg())
        t0 = _at(13, 5)
        eng.state.publish("111111", 5000)  # 조회 시작 무렵 닿음
        eng.state.publish("111111", 6000)  # 돌아감
        orig_fills = io.fills

        def slow(side):
            clk.set(t0 + timedelta(seconds=3))  # 첫 동기 조회 동안 시계 3초 흐름
            return orig_fills(side)

        io.fills = slow
        eng.step(t0)
        self.assertEqual([c for c in io.calls if c[0] == "buy"], [])
        self.assertIn("111111", eng.watching)

    def test_hit_and_send_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            clk = FakeClock(_at(13, 5))
            io = FakeIO()
            bg = FakeBg()
            log, path = _evlog(tmp, clk)
            eng = _fast_eng(io, clk, [_cand("111111")], {"A": _pol()}, bg,
                            events=log)
            t0 = _at(13, 5)
            eng.step(t0)
            t1 = t0 + timedelta(seconds=10)
            clk.set(t1)
            recv = "2026-12-07T13:05:10.123+09:00"
            line = "data: " + json.dumps(
                {"channel": "0B",
                 "payload": {"item": "111111", "10": "5000", "20": "130510",
                             "_recv_ts": recv}})
            we.feed_line(eng.state, line)
            eng.state.update_alt("111111", 4990, _at(13, 5, 10))
            eng.state.set_poke()
            eng.step(t1)
            self.assertTrue(log.flush())
            recs = _read_evs(path)
        hits = [r for r in recs if r["ev"] == "hit"]
        self.assertEqual(len(hits), 2)
        by_from = {h["from"]: h for h in hits}
        self.assertEqual(set(by_from), {"키움", "토스"})
        self.assertEqual(by_from["키움"]["recv"], recv)
        self.assertIsNone(by_from["키움"]["traded"])
        self.assertIsNone(by_from["토스"]["recv"])
        sends = [r for r in recs if r["ev"] == "send"]
        self.assertEqual(len(sends), 1)
        send = sends[0]
        self.assertEqual(send["hit_px"], 4990)
        self.assertEqual(send["hit_from"], "토스")
        self.assertEqual(send["hit_at"], "13:05:10.000")
        self.assertTrue(send["querying"])

    def test_clock_wait_returns_at_once_when_set(self):
        ev = threading.Event()
        ev.set()
        self.assertTrue(we.Clock().wait(ev, 30))
        self.assertFalse(we.Clock().wait(threading.Event(), 0))


if __name__ == "__main__":
    unittest.main()
