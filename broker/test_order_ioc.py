"""IOC 주문 body 검사 — 실제 키움 호출 없음.

실행법 (broker 폴더에서):
    .venv/Scripts/python.exe -m unittest test_order_ioc
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from kiwoom.models import OrderRequest, OrderType, Side
from kiwoom.orders import place_order


def _fake_ok(*args, **kwargs):
    return SimpleNamespace(data={"ord_no": "1", "return_msg": "OK"})


class PlaceOrderTrdeTpTest(unittest.TestCase):
    def _body(self, req: OrderRequest, **kwargs) -> dict:
        cfg = SimpleNamespace(max_order_amount=10_000_000)
        with (
            patch("kiwoom.orders._config", return_value=cfg),
            patch("kiwoom.orders.request", side_effect=_fake_ok) as mock_request,
        ):
            place_order(req, **kwargs)
        return mock_request.call_args[0][2]

    def test_ioc_sends_trde_10_with_price(self):
        req = OrderRequest(
            symbol="005930", side=Side.buy, qty=1, price=23590,
            order_type=OrderType.ioc,
        )
        body = self._body(req, enforce_amount_cap=True)
        self.assertEqual(body["trde_tp"], "10")
        self.assertEqual(body["ord_uv"], "23590")

    def test_limit_sends_trde_0(self):
        req = OrderRequest(
            symbol="005930", side=Side.buy, qty=1, price=23590,
            order_type=OrderType.limit,
        )
        body = self._body(req, enforce_amount_cap=True)
        self.assertEqual(body["trde_tp"], "0")

    def test_market_sends_trde_3_without_price(self):
        # 매도 + 상한 적용: _est_price(현재가 조회) 없이 body 경로만 탄다.
        req = OrderRequest(
            symbol="005930", side=Side.sell, qty=1, price=0,
            order_type=OrderType.market,
        )
        body = self._body(req, enforce_amount_cap=True)
        self.assertEqual(body["trde_tp"], "3")
        self.assertEqual(body["ord_uv"], "")


if __name__ == "__main__":
    unittest.main()
