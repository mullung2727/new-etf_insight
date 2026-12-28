"""ka10054 변동성완화장치 발동 종목 + /quotes/vi 라우터 검증.

broker는 pytest가 없으므로 stdlib unittest + FastAPI TestClient로 돌린다.
    .venv/Scripts/python.exe -m unittest test_quotes_vi

키움 호출은 kiwoom.quotes.request를 mock해 HTTP 없이 본문/방향/정규화만 검증한다.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from kiwoom import quotes
from kiwoom.client import TrResult


def _body(direction: str = "all") -> dict:
    motn_drc = {"all": "0", "up": "1", "down": "2"}[direction]
    return {
        "mrkt_tp": "000", "bf_mkrt_tp": "1", "stk_cd": "", "motn_tp": "0",
        "skip_stk": "000000000", "trde_qty_tp": "0", "min_trde_qty": "0",
        "max_trde_qty": "0", "trde_prica_tp": "0", "min_trde_prica": "0",
        "max_trde_prica": "0", "motn_drc": motn_drc, "stex_tp": "1",
    }


class TestGetViList(unittest.TestCase):
    """kiwoom.quotes.get_vi_list — 본문/방향변환/정규화."""

    def test_body_values(self):
        with patch("kiwoom.quotes.request",
                   return_value=TrResult(data={}, cont_yn="N", next_key="")) as m:
            quotes.get_vi_list()
        m.assert_called_once_with("ka10054", "/api/dostk/stkinfo", _body("all"))

    def test_direction_mapping(self):
        for direction, expected in (("all", "0"), ("up", "1"), ("down", "2")):
            with self.subTest(direction=direction):
                with patch("kiwoom.quotes.request",
                           return_value=TrResult(data={}, cont_yn="N", next_key="")) as m:
                    quotes.get_vi_list(direction)
                self.assertEqual(m.call_args[0][2]["motn_drc"], expected)

    def test_invalid_direction_raises(self):
        with patch("kiwoom.quotes.request") as m:
            with self.assertRaises(ValueError):
                quotes.get_vi_list("sideways")
        m.assert_not_called()

    def test_strips_code_keeps_other_fields(self):
        rows = [
            {"stk_cd": "A005930", "stk_nm": "삼성전자", "motn_prc": "+100"},
            {"stk_cd": "005930_AL", "stk_nm": "삼성전자_AL", "motn_prc": "-50"},
        ]
        with patch("kiwoom.quotes.request",
                   return_value=TrResult(data={"motn_stk": rows}, cont_yn="N", next_key="")):
            out = quotes.get_vi_list()
        self.assertEqual(out[0]["stk_cd"], quotes._strip_code("A005930"))
        self.assertEqual(out[1]["stk_cd"], quotes._strip_code("005930_AL"))
        self.assertEqual(out[0]["stk_nm"], "삼성전자")  # 원본 필드 유지
        self.assertEqual(out[1]["motn_prc"], "-50")

    def test_missing_list_returns_empty(self):
        for data in ({}, {"motn_stk": None}, {"motn_stk": "x"}):
            with self.subTest(data=data):
                with patch("kiwoom.quotes.request",
                           return_value=TrResult(data=data, cont_yn="N", next_key="")):
                    self.assertEqual(quotes.get_vi_list(), [])


class TestViRoute(unittest.TestCase):
    """/quotes/vi — get_quote가 아니라 get_vi_list를 부르는지."""

    def test_vi_route_calls_get_vi_list(self):
        from routers import quotes as quotes_router

        app = FastAPI()
        app.include_router(quotes_router.router)
        client = TestClient(app)
        expected = [{"stk_cd": "005930"}]
        with patch("routers.quotes.quotes.get_vi_list", return_value=expected) as vi, \
             patch("routers.quotes.quotes.get_quote") as single:
            r = client.get("/quotes/vi", params={"direction": "down"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), expected)
        vi.assert_called_once_with("down")
        single.assert_not_called()


if __name__ == "__main__":
    unittest.main()
