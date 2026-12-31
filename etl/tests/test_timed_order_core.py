"""timed_order_core unit test (fake api and clock, tmp dir only).

Run from etl/:
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_timed_order_core
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from scripts.timed_order_core import OrderApi, TimedOrderWorker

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
            return self.place_results.pop(0)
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


def unfilled_row(t, qty, px, no="1"):
    return {"order_no": no, "ticker": t, "ord_qty": qty, "ord_price": px,
            "oso_qty": qty, "raw": {}}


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
                                                           "7")}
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
        self.api.hist_map["buy"] = [buy_fill("9", 0, 0, ord_qty=5,
                                              ord_uv=10000)]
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
        self.w._drive("005930", t_end + timedelta(seconds=3))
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
        self.w._drive("005930", t_end)
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t_end + timedelta(seconds=3))
        mkts = [o for o in self.api.orders if o["kind"] == "market"]
        self.assertEqual(len(mkts), 1)
        self.w._drive("005930", t_end + timedelta(seconds=5))
        self.w._drive("005930", t_end + timedelta(seconds=10))
        self.assertEqual(self.w.st["pos"]["005930"]["stage"], "settle")
        self.w._drive("005930", t_end + timedelta(seconds=15))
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
                                                           "7")}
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
        self.w._drive("005930", at("090040"))
        body = [n for n in self.notes if "미체결 005930" in n][0]
        self.assertIn("지정가 10,000", body)
        self.assertNotIn("지정가 10,000 — ", body)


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


if __name__ == "__main__":
    unittest.main()
