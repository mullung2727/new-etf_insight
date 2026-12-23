"""공용 broker IO 단위 테스트 (가짜 응답만, broker 접근 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_watch_broker_io
"""
import unittest
from unittest.mock import patch

from scripts import watch_broker_io as wb

URL = "http://fake:8001"
E = "20261207"


class _Resp:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")

    def json(self):
        return self._payload


def _bio(source="wsrc", tag="[t]"):
    return wb.BrokerIO(URL, E, source, tag)


class SellTest(unittest.TestCase):
    def test_limit_body(self):
        io = _bio()
        with patch.object(wb.requests, "post",
                          return_value=_Resp({"accepted": True,
                                              "order_no": "O1"})) as mpost:
            self.assertEqual(io.sell("111111", 10, 5200), "O1")
        _url, kw = mpost.call_args[0][0], mpost.call_args[1]
        self.assertEqual(_url, f"{URL}/orders/strategy")
        self.assertEqual(kw["json"], {"symbol": "111111", "side": "sell",
                                     "qty": 10, "order_type": "limit",
                                     "source": "wsrc", "exchange": "SOR",
                                     "price": 5200})
        self.assertEqual(kw["timeout"], wb.REQUEST_TIMEOUT)

    def test_market_body(self):
        io = _bio()
        with patch.object(wb.requests, "post",
                          return_value=_Resp({"accepted": True,
                                              "order_no": "O2"})) as mpost:
            self.assertEqual(io.sell("111111", 10, None), "O2")
        body = mpost.call_args[1]["json"]
        self.assertEqual(body["order_type"], "market")
        self.assertNotIn("price", body)
        self.assertEqual(body["source"], "wsrc")

    def test_422_empty(self):
        io = _bio()
        with patch.object(wb.requests, "post",
                          return_value=_Resp({"detail": "거부"}, 422)), \
                patch("builtins.print") as mprint:
            self.assertEqual(io.sell("111111", 10, 5200), "")
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("매도 거부", printed)

    def test_accepted_false_empty(self):
        io = _bio()
        with patch.object(wb.requests, "post",
                          return_value=_Resp({"accepted": False,
                                              "order_no": "O3"})):
            self.assertEqual(io.sell("111111", 10, 5200), "")

    def test_exception_empty(self):
        io = _bio()
        with patch.object(wb.requests, "post",
                          side_effect=RuntimeError("boom")), \
                patch("builtins.print") as mprint:
            self.assertEqual(io.sell("111111", 10, 5200), "")
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("매도 실패", printed)


class QueryTest(unittest.TestCase):
    def test_unfilled_normalized(self):
        io = _bio()
        payload = [{"order_no": "000123", "ticker": "111111", "oso_qty": "5"},
                   {"order_no": "7", "ticker": "222222", "oso_qty": 0},
                   {"order_no": "9", "ticker": "333333"}]
        with patch.object(wb.requests, "get",
                          return_value=_Resp(payload)) as mget:
            self.assertEqual(io.unfilled("sell"),
                             {wb.normalize_order_no("000123"):
                              {"ticker": "111111", "oso_qty": 5},
                              wb.normalize_order_no("7"):
                              {"ticker": "222222", "oso_qty": 0},
                              wb.normalize_order_no("9"):
                              {"ticker": "333333", "oso_qty": 0}})
        _url, kw = mget.call_args[0][0], mget.call_args[1]
        self.assertEqual(_url, f"{URL}/orders/unfilled")
        self.assertEqual(kw["params"], {"side": "sell"})

    def test_unfilled_fail_none(self):
        io = _bio()
        with patch.object(wb.requests, "get",
                          side_effect=RuntimeError("boom")), \
                patch("builtins.print") as mprint:
            self.assertIsNone(io.unfilled("buy"))
        printed = " ".join(str(c.args[0]) for c in mprint.call_args_list
                           if c.args)
        self.assertIn("조회 실패", printed)

    def test_fills(self):
        io = _bio()
        with patch.object(wb, "fetch_order_history",
                          return_value=[{"no": "1"}]) as mhist, \
                patch.object(wb, "aggregate_fills",
                             return_value={"1": {"qty": 2}}) as magg:
            self.assertEqual(io.fills("buy"), {"1": {"qty": 2}})
        mhist.assert_called_once_with(URL, E, "buy")
        magg.assert_called_once_with([{"no": "1"}])

    def test_fills_none(self):
        io = _bio()
        with patch.object(wb, "fetch_order_history", return_value=None), \
                patch.object(wb, "aggregate_fills") as magg:
            self.assertIsNone(io.fills("sell"))
        magg.assert_not_called()

    def test_tradable(self):
        io = _bio()
        with patch.object(wb, "fetch_balance",
                          return_value={"b": 1}) as mbal, \
                patch.object(wb, "held_quantities",
                             return_value={"111111": 3}) as mheld:
            self.assertEqual(io.tradable(), {"111111": 3})
        mbal.assert_called_once_with(URL)
        mheld.assert_called_once_with({"b": 1})

    def test_cancel_passthrough(self):
        io = _bio()
        with patch.object(wb, "cancel_via_broker",
                          return_value=True) as mcancel:
            self.assertTrue(io.cancel("O1", "111111"))
        mcancel.assert_called_once_with(URL, "O1", "111111", "SOR")

    def test_cancel_krx_passthrough(self):
        io = _bio()
        with patch.object(wb, "cancel_via_broker",
                          return_value=True) as mcancel:
            self.assertTrue(io.cancel("O1", "111111", "KRX"))
        mcancel.assert_called_once_with(URL, "O1", "111111", "KRX")


if __name__ == "__main__":
    unittest.main()
