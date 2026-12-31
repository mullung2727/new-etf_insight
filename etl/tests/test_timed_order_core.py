"""timed_order_core unit test (fake api and clock, tmp dir only).

Run from etl/:
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_timed_order_core
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from scripts.timed_order_core import (
    MKT_RETRY_S, NONE_CHECKS, OrderApi, TimedOrderWorker, _fills,
)

E = "20261229"
CANCEL_S = 40
HOLD_S = 600
TP_ADD = 100


def at(hms: str) -> datetime:
    return datetime(2026, 12, 29, int(hms[0:2]), int(hms[2:4]), int(hms[4:6]))


class TW(TimedOrderWorker):
    def _cancel_at(self, t, p, now):
        return datetime.fromisoformat(p["started"]) + timedelta(seconds=CANCEL_S)

    def _tp(self, t, p):
        return int(p["buy_px"] + TP_ADD)


class FakeClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now

    def sleep(self, s):
        self._now += timedelta(seconds=s)

    def sleep_until(self, dt):
        if dt > self._now:
            self._now = dt

    def set(self, now):
        self._now = now


class FakeApi:
    def __init__(self):
        self.orders = []
        self.cancel_calls = []
        self.place_results = []
        self.cancel_results = []
        self.unfilled_map = {"buy": {}, "sell": {}}
        self.unfilled_none = set()
        self.hist_map = {"buy": [], "sell": []}
        self.hist_none = set()
        self.balance_data = {"acnt_evlt_remn_indv_tot": []}
        self._n = 0

    def _place(self, t, side, qty, price, kind):
        self.orders.append({"t": t, "side": side, "qty": qty, "price": price,
                            "kind": kind})
        if self.place_results:
            res = self.place_results.pop(0)
            if isinstance(res, BaseException):
                raise res
            return res
        self._n += 1
        return {"order_no": str(self._n), "status": "submitted"}

    def place_limit(self, t, side, qty, price):
        return self._place(t, side, qty, price, "limit")

    def place_market(self, t, side, qty):
        return self._place(t, side, qty, 0, "market")

    def cancel(self, no, t):
        self.cancel_calls.append((no, t))
        if self.cancel_results:
            return self.cancel_results.pop(0)
        return True

    def unfilled(self, side):
        if side in self.unfilled_none:
            return None
        return self.unfilled_map.get(side, {})

    def history(self, date, side):
        if side in self.hist_none:
            return None
        return self.hist_map.get(side, [])

    def balance(self):
        return self.balance_data


class FakeEvents:
    def __init__(self):
        self.recs = []

    def log(self, ev, **fields):
        self.recs.append({"ev": ev, **fields})

    def flush(self, timeout=2.0):
        return True


def buy_fill(no, qty, uv, t="005930", ord_qty=None, ord_uv=None):
    return {"order_no": no, "ticker": t, "cntr_qty": qty, "cntr_uv": uv,
            "ord_remnq": "0",
            "raw": {"ord_qty": f"{qty if ord_qty is None else ord_qty:08d}",
                    "ord_uv": f"{uv if ord_uv is None else ord_uv:010d}"}}


def sell_fill(no, qty, uv, t="005930", ord_qty=None, ord_uv=None):
    return {"order_no": no, "ticker": t, "cntr_qty": qty, "cntr_uv": uv,
            "ord_remnq": "0",
            "raw": {"ord_qty": f"{qty if ord_qty is None else ord_qty:08d}",
                    "ord_uv": f"{uv if ord_uv is None else ord_uv:010d}"}}


def unfilled_row(t, qty, px, no="1", tm=None):
    row = {"order_no": no, "ticker": t, "ord_qty": qty, "ord_price": px,
           "oso_qty": qty, "raw": {}}
    if tm:
        row["tm"] = tm
    return row


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = FakeApi()
        self.clock = FakeClock(at("090000"))
        self.notes = []
        self.events = FakeEvents()
        self.w = TW(E, self.api, self.clock, self.notes.append, {},
                    Path(self.tmp.name), self.events,
                    tag="[T]", label="T", stage="T", hold_s=HOLD_S)

    def done(self, t):
        return self.w.st["done"].get(t)

    def _to_wait(self, t="005930", px=10000, qty=5, hms="090000"):
        now = at(hms)
        self.w._place_buy(t, px, qty, now, started=now.isoformat())
        self.assertEqual(self.w.st["pos"][t]["stage"], "wait")
        return self.w.st["pos"][t]["no"]

    def _to_hold(self, t="005930", px=10000, qty=10, fill_qty=6, uv=9900,
                 hms="090000"):
        now = at(hms)
        self.w._place_buy(t, px, qty, now, started=now.isoformat())
        no = self.w.st["pos"][t]["no"]
        self.api.hist_map["buy"] = [buy_fill(no, fill_qty, uv, t=t,
                                              ord_qty=qty, ord_uv=px)]
        cancel_at = now + timedelta(seconds=CANCEL_S)
        self.w._drive(t, cancel_at)
        p = self.w.st["pos"][t]
        self.assertEqual(p["stage"], "hold")
        self.assertEqual(p["buy_qty"], fill_qty)
        return p

    def _saved(self):
        return json.loads((Path(self.tmp.name) / f"{E}.json").read_text(
            encoding="utf-8"))

    def _reopen(self):
        w2 = TW(E, self.api, self.clock, self.notes.append, {},
                Path(self.tmp.name), self.events,
                tag="[T]", label="T", stage="T", hold_s=HOLD_S)
        w2.load()
        self.w = w2
        return w2

    def test_no_cancel_before_time(self):
        no = self._to_wait()
        self.w._drive("005930", at("090030"))
        self.assertEqual(self.api.cancel_calls, [])
        self.w._drive("005930", at("090039"))
        self.assertEqual(self.api.cancel_calls, [])
        self.w._drive("005930", at("090040"))
        self.assertEqual(self.api.cancel_calls, [(no, "005930")])

    def test_zero_fill_no_sell(self):
        self._to_wait()
        for _ in range(NONE_CHECKS):
            self.w._drive("005930", at("090040"))
        self.assertEqual(self.done("005930"), "미체결")
        self.assertEqual([o for o in self.api.orders if o["side"] == "sell"], [])

    def test_partial_fill_sells_only_filled(self):
        self._to_hold(qty=10, fill_qty=4, uv=9900)
        self.w._drive("005930", at("090041"))
        sells = [o for o in self.api.orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["qty"], 4)
        self.assertEqual(sells[0]["price"], 10000)

    def test_cancel_unconfirmed_retry_no_sell(self):
        no = self._to_wait()
        self.api.unfilled_map["buy"] = {"1": unfilled_row("005930", 5, 10000,
                                                           no)}
        self.w._drive("005930", at("090040"))
        self.assertIn("005930", self.w.st["pos"])
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.w._drive("005930", at("090043"))
        self.assertEqual(len(self.api.cancel_calls), 2)
        self.assertEqual([o for o in self.api.orders if o["side"] == "sell"], [])

    def test_lookup_none_vs_zero(self):
        no = self._to_wait()
        self.api.hist_none = {"buy"}
        self.w._drive("005930", at("090040"))
        self.assertIn("005930", self.w.st["pos"])
        self.api.hist_none = set()
        self.api.hist_map["buy"] = []
        for _ in range(NONE_CHECKS):
            self.w._drive("005930", at("090043"))
        self.assertEqual(self.done("005930"), "미체결")
        self.assertTrue(no)

    def test_buy_unknown_found_via_open(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="090000")}
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "7")
        self.assertEqual(len(self.api.orders), 1)

    def test_buy_unknown_found_via_fills(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        row = buy_fill("9", 0, 0, ord_qty=5, ord_uv=10000)
        row["raw"]["ord_tm"] = "090000"
        self.api.hist_map["buy"] = [row]
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "9")
        self.assertEqual(len(self.api.orders), 1)

    def test_buy_unknown_giveup(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.w._drive("005930", at("090030"))
        self.assertEqual(self.done("005930"), "찾못")
        self.assertEqual(len(self.api.orders), 1)
        self.assertTrue(any("❌" in n and "005930" in n for n in self.notes))

    def test_rejected_frees_slot(self):
        self.api.place_results = [{"order_no": "", "status": "rejected"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.assertEqual(self.done("005930"), "거부")
        self.assertEqual(self.w.st["orders_sent"], 0)

    def test_buy_failed_treated_unknown(self):
        self.api.place_results = [{"order_no": "", "status": "failed"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        self.assertEqual(self.w.st["orders_sent"], 1)
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="090000")}
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "7")
        self.assertEqual(len(self.api.orders), 1)

    def test_sell_failed_treated_unknown(self):
        self._to_hold()
        self.api.place_results = [{"order_no": "", "status": "failed"}]
        self.w._drive("005930", at("090041"))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p.get("sell_no"), "")
        self.assertTrue(p["sell_find_by"])
        self.assertEqual(p["tries"], 0)
        self.api.unfilled_map["sell"] = {"21": unfilled_row("005930", 6,
                                                             10000, "21",
                                                             tm="090041")}
        self.w._drive("005930", at("090045"))
        self.assertEqual(self.w.st["pos"]["005930"]["sell_no"], "21")
        sells = [o for o in self.api.orders
                 if o["side"] == "sell" and o["kind"] == "limit"]
        self.assertEqual(len(sells), 1)

    def test_market_failed_treated_unknown(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        self.api.place_results = [{"order_no": "", "status": "failed"}]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p.get("mkt_no"), "")
        self.assertTrue(p["mkt_find_by"])
        self.assertEqual(p.get("mkt_tries"), 0)
        self.api.unfilled_map["sell"] = {"31": unfilled_row("005930", 6, 0,
                                                             "31",
                                                             tm="091052")}
        self.w._drive("005930", t_end + timedelta(seconds=3 * NONE_CHECKS))
        self.assertEqual(self.w.st["pos"]["005930"]["mkt_no"], "31")
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)

    def test_settle_no_market_before_cancel(self):
        p = self._to_hold()
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.assertTrue(sno)
        self.api.cancel_results = [False]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        for i in range(1, NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.w._drive("005930", t_end + timedelta(seconds=3 * NONE_CHECKS))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.assertTrue(p)

    def test_settle_partial_only_rest(self):
        self._to_hold(qty=10, fill_qty=10, uv=9900)
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000)]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.assertEqual(mkts[0]["qty"], 6)

    def test_market_retry_then_stuck(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        self.api.place_results = [{"order_no": "", "status": "rejected"}] * 4
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(NONE_CHECKS - 1):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])
        t1 = t_end + timedelta(seconds=3 * (NONE_CHECKS - 1))
        self.w._drive("005930", t1)
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.w._drive("005930", t1 + timedelta(seconds=MKT_RETRY_S))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 2)
        self.w._drive("005930", t1 + timedelta(seconds=2 * MKT_RETRY_S))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t1 + timedelta(seconds=3 * MKT_RETRY_S))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 4)
        self.assertTrue(any("❌" in n and "시장가" in n for n in self.notes))

    def test_settle_sold_first_no_cancel(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.assertTrue(sno)
        self.api.hist_map["sell"] = [sell_fill(sno, 6, 10000)]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        self.assertEqual(self.done("005930"), "정리완료")
        self.assertEqual([c for c in self.api.cancel_calls if c[0] == sno], [])

    def test_restart_sending(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.assertEqual(self._saved()["pos"]["005930"]["stage"], "sending")
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="090000")}
        self._reopen()
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")

    def test_restart_wait(self):
        self._to_wait()
        self.w._save()
        self.assertEqual(self._saved()["pos"]["005930"]["stage"], "wait")
        self._reopen()
        no = self.w.st["pos"]["005930"]["no"]
        self.w._drive("005930", at("090040"))
        self.assertEqual(self.api.cancel_calls, [(no, "005930")])

    def test_restart_hold(self):
        self._to_hold()
        self.w._save()
        self.assertEqual(self._saved()["pos"]["005930"]["stage"], "hold")
        self._reopen()
        self.w._drive("005930", at("090041"))
        sells = [o for o in self.api.orders if o["side"] == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["qty"], 6)

    def test_one_error_does_not_block(self):
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.w._place_buy("000660", 10000, 5, now,
                          started=now.isoformat())
        orig = self.w._drive

        def boom(t, now):
            if t == "005930":
                raise RuntimeError("boom")
            return orig(t, now)

        self.w._drive = boom
        for _ in range(NONE_CHECKS):
            self.w._drive_all(at("090040"))
        self.assertEqual(self.done("000660"), "미체결")
        self.assertIn("005930", self.w.st["pos"])
        self.assertTrue(any(r.get("ev") == "error" for r in self.events.recs))
        self.assertTrue(any("❌" in n for n in self.notes))

    def test_same_error_notify_once(self):
        self._to_wait()
        now = at("090000")
        self.w._place_buy("000660", 10000, 5, now,
                          started=now.isoformat())

        def boom(t, now):
            raise RuntimeError("boom")

        self.w._drive = boom
        self.w._drive_all(at("090010"))
        self.w._drive_all(at("090011"))
        errs = [n for n in self.notes if "오류 005930" in n]
        self.assertEqual(len(errs), 1)
        logs = [r for r in self.events.recs if r.get("ev") == "error"]
        self.assertEqual(len(logs), 4)

    def test_report_left(self):
        self.assertEqual(self.w._report_left(), [])
        self.assertEqual(self.notes, [])
        self._to_wait()
        left = self.w._report_left()
        self.assertEqual(left, ["005930 5주"])
        self.assertTrue(any("잔류" in n and "005930" in n for n in self.notes))

    def test_default_notes_empty(self):
        self.assertEqual(self.w._note({}), "")
        self.assertEqual(self.w._no_fill_note({}), "")
        self._to_wait()
        for _ in range(NONE_CHECKS):
            self.w._drive("005930", at("090040"))
        body = [n for n in self.notes if "미체결 005930" in n][0]
        self.assertIn("지정가 10,000", body)
        self.assertNotIn("지정가 10,000 — ", body)

    def test_find_ours_none_means_fail(self):
        self.api.unfilled_none = {"buy"}
        self.assertEqual(self.w._find_ours("005930", 5, 10000, "buy"),
                         (False, None))
        self.api.unfilled_none = set()
        self.api.hist_none = {"buy"}
        self.assertEqual(self.w._find_ours("005930", 5, 10000, "buy"),
                         (False, None))
        self.api.hist_none = set()

    def test_find_ours_groups_padded_no(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.api.unfilled_map["buy"] = {"0000007": unfilled_row(
            "005930", 5, 10000, "0000007", tm="090000")}
        row = buy_fill("7", 0, 0, ord_qty=5, ord_uv=10000)
        row["raw"]["ord_tm"] = "090000"
        self.api.hist_map["buy"] = [row]
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "7")
        self.assertEqual(len(self.api.orders), 1)

    def test_find_ours_ignores_old_tm(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        old = buy_fill("9", 0, 0, ord_qty=5, ord_uv=10000)
        old["raw"]["ord_tm"] = "08:00:00"
        self.api.hist_map["buy"] = [old]
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        self.w._drive("005930", at("090030"))
        self.assertEqual(self.done("005930"), "찾못")

    def test_find_ours_picks_in_window_tm(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        old = buy_fill("9", 0, 0, ord_qty=5, ord_uv=10000)
        old["raw"]["ord_tm"] = "07:59:00"
        new = buy_fill("11", 0, 0, ord_qty=5, ord_uv=10000)
        new["raw"]["ord_tm"] = "09:00:03"
        self.api.hist_map["buy"] = [old, new]
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "11")

    def test_find_ours_skips_busy_and_used(self):
        now = at("090000")
        self.w._place_buy("000660", 10000, 5, now,
                          started=now.isoformat())
        self.w.st["pos"]["000660"]["no"] = "7"
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="090000")}
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        self.w._drop("000660", "x")
        self.assertIn("7", self.w.st["used"])
        self.w._drive("005930", at("090010"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")

    def test_find_ours_skips_own_nos(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.assertTrue(sno)
        # 시장가를 찾다가 자기 지정가 매도를 집으면 안 됨
        self.api.unfilled_map["sell"] = {sno: unfilled_row("005930", 6,
                                                            10000, sno)}
        self.assertEqual(self.w._find_ours("005930", 6, None, "sell"),
                         (True, None))
        # 자기 매수 번호도 제외
        bno = self.w.st["pos"]["005930"]["no"]
        self.api.unfilled_map["buy"] = {bno: unfilled_row("005930", 10,
                                                           10000, bno)}
        self.assertEqual(self.w._find_ours("005930", 10, 10000, "buy"),
                         (True, None))

    def test_sending_lookup_fail_keeps_trying(self):
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        self.api.unfilled_none = {"buy"}
        self.w._drive("005930", at("090005"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        self.w._drive("005930", at("090035"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "sending")
        fails = [n for n in self.notes if "주문 조회 실패" in n]
        self.assertEqual(len(fails), 1)
        self.api.unfilled_none = set()
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="090000")}
        self.w._drive("005930", at("090040"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.assertEqual(self.w.st["pos"]["005930"]["no"], "7")

    def test_find_step_lookup_fail_keeps_trying(self):
        self._to_hold()
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        self.w._drive("005930", at("090041"))
        self.assertTrue(self.w.st["pos"]["005930"]["sell_find_by"])
        self.api.unfilled_none = {"sell"}
        self.w._drive("005930", at("090045"))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p["stage"], "hold")
        self.assertTrue(p["sell_find_by"])
        self.w._drive("005930", at("090115"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "hold")
        fails = [n for n in self.notes if "주문 조회 실패" in n]
        self.assertEqual(len(fails), 1)

    def test_sell_place_crash_sends_once(self):
        self._to_hold()
        self.api.place_results = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.w._drive("005930", at("090041"))
        saved = self._saved()["pos"]["005930"]
        self.assertTrue(saved["sell_find_by"])
        self.api.unfilled_map["sell"] = {"21": unfilled_row("005930", 6,
                                                             10000, "21",
                                                             tm="090041")}
        self._reopen()
        self.w._drive("005930", at("090045"))
        self.assertEqual(self.w.st["pos"]["005930"]["sell_no"], "21")
        sells = [o for o in self.api.orders
                 if o["side"] == "sell" and o["kind"] == "limit"]
        self.assertEqual(len(sells), 1)

    def test_mkt_place_crash_sends_once(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        t1 = t_end + timedelta(seconds=3 * (NONE_CHECKS - 1))
        for i in range(NONE_CHECKS - 1):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.api.place_results = [KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.w._drive("005930", t1)
        saved = self._saved()["pos"]["005930"]
        self.assertTrue(saved["mkt_find_by"])
        self.assertEqual(saved["mkt_qty"], 6)
        self.api.unfilled_map["sell"] = {"31": unfilled_row("005930", 6, 0,
                                                             "31",
                                                             tm="091052")}
        self._reopen()
        self.w._drive("005930", t1 + timedelta(seconds=3))
        self.assertEqual(self.w.st["pos"]["005930"]["mkt_no"], "31")
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)

    def test_hold_finds_sell_before_settle(self):
        self._to_hold()
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        self.w._drive("005930", at("090041"))
        self.api.unfilled_map["sell"] = {"21": unfilled_row("005930", 6,
                                                             10000, "21",
                                                             tm="090041")}
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p["sell_no"], "21")
        self.assertEqual(p["stage"], "settle")
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])

    def test_hold_sell_unfound_goes_stuck(self):
        self._to_hold()
        self.api.place_results = [{"order_no": "", "status": "unknown"}]
        self.w._drive("005930", at("090041"))
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])

    def test_settle_finds_sell_before_market(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        p = self.w.st["pos"]["005930"]
        p["stage"] = "settle"
        p["sell_no"] = ""
        p["sell_find_by"] = (t_end + timedelta(seconds=30)).isoformat()
        self.api.unfilled_map["sell"] = {"21": unfilled_row("005930", 6,
                                                             10000, "21",
                                                             tm="090041")}
        self.w._drive("005930", t_end)
        self.assertEqual(self.w.st["pos"]["005930"]["sell_no"], "21")
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])

    def test_fills_states(self):
        self.assertEqual(_fills([], "1"), (0, 0, "none"))
        self.assertEqual(_fills([{"x": 1}], "1"), (0, 0, "none"))
        a = buy_fill("1", 4, 9900)
        b = buy_fill("1", 2, 9800)
        other = buy_fill("2", 9, 1)
        q, avg, st = _fills([a, b, other], "0000001")
        self.assertEqual((q, st), (6, "final"))
        self.assertAlmostEqual(avg, (4 * 9900 + 2 * 9800) / 6)
        a["ord_remnq"] = "6"
        self.assertEqual(_fills([a, b], "1")[2], "open")

    def test_buy_open_partial_after_cancel(self):
        no = self._to_wait()
        row = buy_fill(no, 2, 9900, ord_qty=5, ord_uv=10000)
        row["ord_remnq"] = "3"
        self.api.hist_map["buy"] = [row]
        for _ in range(5):
            self.w._drive("005930", at("090040"))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")
        self.w._drive("005930", at("090040"))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p["stage"], "hold")
        self.assertEqual(p["buy_qty"], 2)
        self.assertTrue(any("부분 체결" in n for n in self.notes))
        self.assertEqual(len(self.api.cancel_calls), 1)

    def test_buy_final_ignores_cancel_state(self):
        no = self._to_wait()
        self.api.cancel_results = [False]
        self.api.hist_map["buy"] = [buy_fill(no, 5, 9900, ord_qty=5,
                                              ord_uv=10000)]
        self.w._drive("005930", at("090040"))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p["stage"], "hold")
        self.assertEqual(p["buy_qty"], 5)

    def test_buy_no_recancel_until_relive(self):
        self._to_wait()
        self.w._drive("005930", at("090040"))
        self.w._drive("005930", at("090043"))
        self.assertEqual(len(self.api.cancel_calls), 1)
        self.api.unfilled_map["buy"] = {"1": unfilled_row("005930", 5, 10000,
                                                           "1")}
        self.w._drive("005930", at("090046"))
        self.assertEqual(len(self.api.cancel_calls), 2)
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "wait")

    def test_buy_none_uncancelled_zero_max(self):
        self._to_wait()
        self.api.cancel_results = [False] * 25
        for _ in range(19):
            self.w._drive("005930", at("090040"))
        self.assertIn("005930", self.w.st["pos"])
        self.w._drive("005930", at("090040"))
        self.assertEqual(self.done("005930"), "미체결")
        self.assertTrue(any("취소 확인 못 함" in n for n in self.notes))

    def test_settle_late_history_caps_market(self):
        self._to_hold(qty=10, fill_qty=10, uv=9900)
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.api.unfilled_map["sell"] = {sno: unfilled_row("005930", 10, 10000,
                                                            sno)}
        self.api.unfilled_map["sell"][sno]["oso_qty"] = 6
        self.w._drive("005930", t_end)
        self.assertEqual(self.w.st["pos"]["005930"]["sell_left"], 6)
        del self.api.unfilled_map["sell"][sno]
        for i in range(1, NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000)]
        self.w._drive("005930", t_end + timedelta(seconds=3 * NONE_CHECKS))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.assertEqual(mkts[0]["qty"], 6)

    def test_settle_final_counts_cancel(self):
        self._to_hold(qty=10, fill_qty=10, uv=9900)
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000)]
        self.api.cancel_results = [False] * NONE_CHECKS
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        t1 = t_end + timedelta(seconds=3 * (NONE_CHECKS - 1))
        self.w._drive("005930", t_end)
        for i in range(1, NONE_CHECKS - 1):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])
        self.w._drive("005930", t1)
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.assertEqual(mkts[0]["qty"], 6)
        self.assertTrue(self.w.st["pos"]["005930"]["sell_cancelled"])

    def test_settle_unconfirmed_stuck(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        self.api.cancel_results = [False] * 25
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(19):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t_end + timedelta(seconds=3 * 19))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        self.assertTrue(any("❌" in n and "정리 수량 확인 불가" in n
                            for n in self.notes))
        self.assertEqual([o for o in self.api.orders if o["kind"] == "market"],
                         [])

    def test_settle_open_stuck(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        row = sell_fill(sno, 2, 10000)
        row["ord_remnq"] = "4"
        self.api.hist_map["sell"] = [row]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(19):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t_end + timedelta(seconds=3 * 19))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        self.assertTrue(any("❌" in n and "정리 수량 확인 불가" in n
                            for n in self.notes))

    def test_market_retry_skips_reconfirm(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.api.hist_map["sell"] = [sell_fill(sno, 2, 10000)]
        self.api.place_results = [{"order_no": "", "status": "rejected"}] * 2
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        self.w._drive("005930", t_end + timedelta(seconds=MKT_RETRY_S))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 2)
        self.assertTrue(all(m["qty"] == 4 for m in mkts))
        sc = [c for c in self.api.cancel_calls if c[0] == sno]
        self.assertEqual(len(sc), 1)

    def test_mkt_short_stuck_no_reorder(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        mno = self.w.st["pos"]["005930"]["mkt_no"]
        self.assertTrue(mno)
        t1 = t_end + timedelta(seconds=3 * NONE_CHECKS)
        self.api.hist_map["sell"] = [sell_fill(mno, 4, 9900)]
        for i in range(19):
            self.w._drive("005930", t1 + timedelta(seconds=3 * i))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t1 + timedelta(seconds=3 * 19))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        self.assertTrue(any("시장가 일부 미체결" in n and "2주 직접 확인" in n
                            for n in self.notes))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)

    def test_mkt_live_waits(self):
        self._to_hold()
        self.w._drive("005930", at("090041"))
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        for i in range(NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        mno = self.w.st["pos"]["005930"]["mkt_no"]
        self.api.unfilled_map["sell"] = {mno: unfilled_row("005930", 6, 9900,
                                                            mno)}
        self.w._drive("005930", t_end + timedelta(seconds=3 * NONE_CHECKS))
        p = self.w.st["pos"]["005930"]
        self.assertEqual(p["stage"], "settle")
        self.assertFalse(p.get("mkt_short_n"))

    def test_find_ours_unfilled_tm_forms(self):
        now = at("090000")
        self.w._place_buy("005930", 10000, 5, now,
                          started=now.isoformat())
        sent = self.w.st["pos"]["005930"]["sent_at"]
        # 시각 모름 + sent_at → 후보 제외
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7")}
        self.assertEqual(self.w._find_ours("005930", 5, 10000, "buy", sent),
                         (True, None))
        # tm·raw.tm × HHMMSS·HH:MM:SS — 창 안이면 찾음
        forms = [("tm", "090003"), ("tm", "09:00:03"),
                 ("raw", "090004"), ("raw", "09:00:04")]
        for i, (key, tm) in enumerate(forms):
            with self.subTest(tm=tm, key=key):
                no = str(10 + i)
                row = unfilled_row("005930", 5, 10000, no)
                if key == "raw":
                    row["raw"]["tm"] = tm
                else:
                    row["tm"] = tm
                self.api.unfilled_map["buy"] = {no: row}
                got = self.w._find_ours("005930", 5, 10000, "buy", sent)
                self.assertEqual(got, (True, no))
        # 창 밖이면 제외
        self.api.unfilled_map["buy"] = {"7": unfilled_row("005930", 5, 10000,
                                                           "7", tm="085900")}
        self.assertEqual(self.w._find_ours("005930", 5, 10000, "buy", sent),
                         (True, None))

    def test_market_retry_recounts_late_sell_fill(self):
        self._to_hold(qty=10, fill_qty=10, uv=9900)
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.api.place_results = [{"order_no": "", "status": "rejected"}]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        t1 = t_end + timedelta(seconds=3 * (NONE_CHECKS - 1))
        for i in range(NONE_CHECKS):
            self.w._drive("005930", t_end + timedelta(seconds=3 * i))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.assertEqual(mkts[0]["qty"], 10)
        # 지정가 체결 4주가 늦게 보이면 재시도는 남은 6주
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000)]
        self.w._drive("005930", t1 + timedelta(seconds=MKT_RETRY_S))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 2)
        self.assertEqual(mkts[1]["qty"], 6)
        sc = [c for c in self.api.cancel_calls if c[0] == sno]
        self.assertEqual(len(sc), 1)

    def test_mkt_short_note_counts_market_fills_only(self):
        self._to_hold(qty=10, fill_qty=10, uv=9900)
        self.w._drive("005930", at("090041"))
        sno = self.w.st["pos"]["005930"]["sell_no"]
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000)]
        t_end = at("090040") + timedelta(seconds=HOLD_S)
        self.w._drive("005930", t_end)
        mno = self.w.st["pos"]["005930"]["mkt_no"]
        self.assertTrue(mno)
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(mkts[0]["qty"], 6)
        # 시장가 2주만 늦게 체결 — 본문은 시장가 체결분만 센다
        self.api.hist_map["sell"] = [sell_fill(sno, 4, 10000),
                                     sell_fill(mno, 2, 9900)]
        for i in range(19):
            self.w._drive("005930", t_end + timedelta(seconds=3 * (i + 1)))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t_end + timedelta(seconds=3 * 20))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "stuck")
        body = [n for n in self.notes if "시장가 일부 미체결" in n][0]
        self.assertIn("2주만 확인", body)
        self.assertIn("시장가 6주 중", body)


class DryClient:
    """호출 기록만 하는 가짜 client."""
    def __init__(self):
        self.calls = []

    def cancel(self, *a):
        self.calls.append(("cancel", a))

    def unfilled(self, *a):
        self.calls.append(("unfilled", a))

    def history(self, *a):
        self.calls.append(("history", a))


class OrderApiCase(unittest.TestCase):
    def test_dry_run_no_client_call(self):
        c = DryClient()
        api = OrderApi(c, "http://x", dry_run=True)
        self.assertIs(api.cancel("1", "005930"), True)
        self.assertEqual(api.unfilled("buy"), {})
        self.assertEqual(api.history(E, "buy"), [])
        self.assertEqual(c.calls, [])

    def test_dry_run_place_no_client_call(self):
        c = DryClient()
        api = OrderApi(c, "http://x", dry_run=True)
        r = api.place_limit("005930", "buy", 5, 10000)
        self.assertEqual(r, {"order_no": "dry-005930", "status": "dry_run"})
        r = api.place_market("005930", "sell", 5)
        self.assertEqual(r, {"order_no": "dry-005930", "status": "dry_run"})
        self.assertEqual(c.calls, [])


if __name__ == "__main__":
    unittest.main()
