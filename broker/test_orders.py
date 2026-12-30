"""Stage 1: place_order 성공 시 kiwoom_trade_history 기록 검증.

broker는 pytest가 없으므로 stdlib unittest + FastAPI TestClient로 돌린다.
    .venv/Scripts/python.exe -m unittest test_orders

kiwoom.orders.place_order(실제 키움 호출)를 mock해서 HTTP 없이 라우터 경로만 검증한다.
notes.db는 매 테스트마다 임시 파일로 교체한다.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from kiwoom.models import OrderResult
from notes import db as notes_db


def _fresh_db() -> Path:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(path)
    return Path(path)


def _trade_rows(db: Path) -> list[dict]:
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT order_no, ticker, side, order_type, qty, price, status, source "
            "FROM kiwoom_trade_history"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


class _OrdersTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.db = _fresh_db()
        # notes.db 모듈 전역을 임시 파일로 교체하고 연결 초기화
        self._orig_path = notes_db.NOTES_DB_PATH
        self._orig_conn = notes_db._conn
        notes_db.NOTES_DB_PATH = self.db
        notes_db._conn = None
        notes_db.init()

        # 라우터를 포함한 최소 앱 (main.py 전체 lifespan/WS 기동 회피)
        from fastapi import FastAPI
        from routers import orders as orders_router

        app = FastAPI()
        app.include_router(orders_router.router)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if notes_db._conn is not None:
            notes_db._conn.close()
        notes_db.NOTES_DB_PATH = self._orig_path
        notes_db._conn = self._orig_conn
        self.db.unlink(missing_ok=True)


class TestPlaceOrderRecords(_OrdersTestBase):
    def test_records_trade_on_success(self):
        fake = OrderResult(accepted=True, order_no="0000050", message="", raw={"ord_no": "0000050"})
        with patch("routers.orders.orders.place_order", return_value=fake):
            resp = self.client.post(
                "/orders",
                json={"symbol": "069500", "side": "buy", "qty": 1,
                      "order_type": "market", "source": "close_bet"},
            )
        self.assertEqual(resp.status_code, 200)
        rows = _trade_rows(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["order_no"], "0000050")
        self.assertEqual(rows[0]["ticker"], "069500")
        self.assertEqual(rows[0]["side"], "buy")
        self.assertEqual(rows[0]["status"], "submitted")
        self.assertEqual(rows[0]["source"], "close_bet")

    def test_source_defaults_to_manual(self):
        fake = OrderResult(accepted=True, order_no="0000051", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake):
            resp = self.client.post(
                "/orders",
                json={"symbol": "005930", "side": "buy", "qty": 1, "order_type": "market"},
            )
        self.assertEqual(resp.status_code, 200)
        rows = _trade_rows(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "manual")

    def test_market_order_price_zero(self):
        fake = OrderResult(accepted=True, order_no="0000052", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake):
            self.client.post(
                "/orders",
                json={"symbol": "005930", "side": "buy", "qty": 1, "order_type": "market"},
            )
        rows = _trade_rows(self.db)
        self.assertEqual(rows[0]["price"], 0)

    def test_duplicate_order_no_ignored(self):
        fake = OrderResult(accepted=True, order_no="0000050", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake):
            for _ in range(2):
                self.client.post(
                    "/orders",
                    json={"symbol": "069500", "side": "buy", "qty": 1, "order_type": "market"},
                )
        rows = _trade_rows(self.db)
        self.assertEqual(len(rows), 1)

    def test_rejected_order_not_recorded(self):
        from kiwoom.guards import OrderRejected

        with patch("routers.orders.orders.place_order", side_effect=OrderRejected("한도 초과")):
            resp = self.client.post(
                "/orders",
                json={"symbol": "005930", "side": "buy", "qty": 99999, "order_type": "market"},
            )
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(_trade_rows(self.db), [])


class TestOrderRoutePolicy(_OrdersTestBase):
    """금액 상한 정책은 request source가 아니라 서버 라우트가 결정한다."""

    def test_manual_route_forces_cap_exemption_even_with_strategy_source(self):
        fake = OrderResult(accepted=True, order_no="0000901", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake) as submit:
            resp = self.client.post(
                "/orders",
                json={
                    "symbol": "161890", "side": "buy", "qty": 1,
                    "order_type": "market", "source": "close_bet",
                },
            )

        self.assertEqual(resp.status_code, 200)
        self.assertFalse(submit.call_args.kwargs["enforce_amount_cap"])

    def test_strategy_route_forces_cap_even_with_manual_source(self):
        fake = OrderResult(accepted=True, order_no="0000902", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake) as submit:
            resp = self.client.post(
                "/orders/strategy",
                json={
                    "symbol": "005930", "side": "buy", "qty": 1,
                    "order_type": "market", "source": "manual",
                },
            )

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(submit.call_args.kwargs["enforce_amount_cap"])


class TestStrategySourceAllowlist(_OrdersTestBase):
    """계좌별 broker 는 ALLOWED_ORDER_SOURCES 밖 전략 주문을 키움에 보내기 전에 거부한다."""

    def _post(self, route: str, source: str):
        fake = OrderResult(accepted=True, order_no="0000903", message="", raw={})
        with patch("routers.orders.orders.place_order", return_value=fake) as submit:
            resp = self.client.post(route, json={
                "symbol": "005930", "side": "buy", "qty": 1,
                "order_type": "market", "source": source,
            })
        return resp, submit

    def test_other_strategy_source_rejected_before_wire(self):
        with patch.dict(os.environ, {"ALLOWED_ORDER_SOURCES": "high52_order,high52_exit"}):
            for source in ("close_bet", "pullback_order", "manual"):
                resp, submit = self._post("/orders/strategy", source)
                self.assertEqual(resp.status_code, 422, source)
                submit.assert_not_called()
        self.assertEqual(_trade_rows(self.db), [])

    def test_allowed_source_passes(self):
        with patch.dict(os.environ, {"ALLOWED_ORDER_SOURCES": "high52_order, high52_exit"}):
            resp, submit = self._post("/orders/strategy", "high52_exit")
        self.assertEqual(resp.status_code, 200)
        submit.assert_called_once()

    def test_unset_allows_every_source(self):
        """기존 :8001 은 설정이 없으므로 지금처럼 모든 전략 주문을 받는다."""
        with patch.dict(os.environ, {"ALLOWED_ORDER_SOURCES": ""}):
            resp, _ = self._post("/orders/strategy", "close_bet")
        self.assertEqual(resp.status_code, 200)

    def test_manual_route_not_restricted(self):
        """수동 주문은 사용자가 직접 개입하는 경로라 막지 않는다."""
        with patch.dict(os.environ, {"ALLOWED_ORDER_SOURCES": "high52_order"}):
            resp, _ = self._post("/orders", "manual")
        self.assertEqual(resp.status_code, 200)


class TestHealthProfile(unittest.TestCase):
    def test_health_reports_profile(self):
        from types import SimpleNamespace

        import main

        cfg = SimpleNamespace(env="real", account_no="5555", profile="HIGH52")
        with patch("main.load_config", return_value=cfg):
            body = TestClient(main.app).get("/health").json()
        self.assertEqual(body["profile"], "HIGH52")


class TestFriendlyOrderError(unittest.TestCase):
    """_friendly_order_error — 키움 원문에서 사람 메시지를 뽑고, '모의투자 장종료'류만
    장중 안내로 바꾼다. '모의투자' 글자만으로 다른 에러(매도가능수량 부족 등)를
    장중 안내로 덮어쓰던 버그 회귀 방지."""

    def _friendly(self, raw: str, env: str = "paper") -> str:
        from unittest.mock import patch

        from kiwoom.client import KiwoomError
        from routers import orders as orders_router

        with patch("routers.orders.get_current_env", return_value=env):
            return orders_router._friendly_order_error(KiwoomError(raw))

    def test_paper_market_closed_maps_to_hours_message(self):
        out = self._friendly("kt10001 return_code=20: [2000](RC4058:모의투자 장종료)")
        self.assertIn("장 중", out)

    def test_paper_insufficient_qty_surfaces_real_reason(self):
        # 이게 버그였다 — 장중인데 '장 중에만 가능'으로 가려졌음.
        out = self._friendly(
            "kt10001 return_code=20: [2000](800033:모의투자 매도가능수량이 부족합니다.)"
        )
        self.assertIn("매도가능수량", out)
        self.assertNotIn("장 중(09:00", out)

    def test_real_env_ignores_paper_branch(self):
        out = self._friendly(
            "kt10001 return_code=20: [2000](800033:모의투자 매도가능수량이 부족합니다.)",
            env="real",
        )
        self.assertIn("매도가능수량", out)

    def test_known_subcode_appends_hint(self):
        # 관측된 서브코드(800033)엔 원문 + 행동지침을 덧붙인다.
        out = self._friendly(
            "kt10001 return_code=20: [2000](800033:모의투자 매도가능수량이 부족합니다.)"
        )
        self.assertIn("매도가능수량", out)   # 원문 보존
        self.assertIn("T+2", out)            # 힌트 부착

    def test_unknown_subcode_no_hint(self):
        # 매핑 없는 코드는 원문만(추정 금지).
        out = self._friendly("kt10001 return_code=20: [2000](999999:알 수 없는 사유)")
        self.assertIn("알 수 없는 사유", out)
        self.assertNotIn("(", out.replace("알 수 없는 사유", ""))


class TestOrderHistoryWrapper(unittest.TestCase):
    """kiwoom.orders.get_order_history — kt00007 body + 연속조회 병합."""

    def test_body_fields_and_paging(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake_request(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "endpoint": endpoint, "body": dict(body),
                          "cont_yn": cont_yn, "next_key": next_key})
            if cont_yn == "N":
                return TrResult(data={"acnt_ord_cntr_prps_dtl": [{"ord_no": "0000050"}]},
                                cont_yn="Y", next_key="K2")
            return TrResult(data={"acnt_ord_cntr_prps_dtl": [{"ord_no": "0000051"}]},
                            cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake_request):
            rows = korders.get_order_history("20260615")

        self.assertEqual([r["ord_no"] for r in rows], ["0000050", "0000051"])
        body = calls[0]["body"]
        self.assertEqual(calls[0]["api_id"], "kt00007")
        self.assertEqual(body["ord_dt"], "20260615")
        self.assertEqual(body["qry_tp"], "4")
        self.assertEqual(body["stk_bond_tp"], "1")
        self.assertEqual(body["sell_tp"], "2")
        self.assertEqual(body["dmst_stex_tp"], "%")
        self.assertEqual(calls[1]["cont_yn"], "Y")
        self.assertEqual(calls[1]["next_key"], "K2")

    def test_empty_list_when_no_fills(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        with patch("kiwoom.orders.request",
                   return_value=TrResult(data={}, cont_yn="N", next_key="")):
            rows = korders.get_order_history("20260615")
        self.assertEqual(rows, [])

    def test_sell_tp_default_and_override(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append(dict(body))
            return TrResult(data={}, cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            korders.get_order_history("20260615")              # 기본 매수
            korders.get_order_history("20260615", sell_tp="1")  # 매도
        self.assertEqual(calls[0]["sell_tp"], "2")
        self.assertEqual(calls[1]["sell_tp"], "1")


class TestOrderHistoryBoth(unittest.TestCase):
    """kiwoom.orders.get_order_history_both — sell_tp=0 한 번 조회로 매수·매도 분리."""

    def test_splits_single_fetch_by_io_tp_nm(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        rows = [
            {"ord_no": "0000101", "io_tp_nm": "현금매수"},
            {"ord_no": "0000102", "io_tp_nm": "-매도"},
            {"ord_no": "0000103", "io_tp_nm": "+매수정정"},
        ]
        seen: list[str] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            seen.append(body["sell_tp"])
            return TrResult(data={"acnt_ord_cntr_prps_dtl": rows},
                            cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            buys, sells = korders.get_order_history_both("20260615")

        self.assertEqual(seen, ["0"])  # 한 번 조회
        self.assertEqual([r["ord_no"] for r in buys], ["0000101", "0000103"])
        self.assertEqual([r["ord_no"] for r in sells], ["0000102"])

    def test_unsplittable_row_falls_back_to_two_fetches(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        seen: list[str] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            tp = body["sell_tp"]
            seen.append(tp)
            if tp == "0":
                data = [{"ord_no": "0000101", "io_tp_nm": ""}]  # 둘 다 없음
            elif tp == "2":
                data = [{"ord_no": "0000101", "io_tp_nm": "현금매수"}]
            else:
                data = [{"ord_no": "0000102", "io_tp_nm": "-매도"}]
            return TrResult(data={"acnt_ord_cntr_prps_dtl": data},
                            cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            buys, sells = korders.get_order_history_both("20260615")

        self.assertEqual(seen, ["0", "2", "1"])
        self.assertEqual([r["ord_no"] for r in buys], ["0000101"])
        self.assertEqual([r["ord_no"] for r in sells], ["0000102"])


class TestPlaceOrderExchange(unittest.TestCase):
    """kiwoom.orders.place_order — 신규 주문 body dmst_stex_tp 는 exchange 필드(기본 SOR)."""

    def _body(self, **extra) -> dict:
        from kiwoom import orders as korders
        from kiwoom.client import TrResult
        from kiwoom.models import OrderRequest

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append(dict(body))
            return TrResult(data={"ord_no": "0000001"}, cont_yn="N", next_key="")

        req = OrderRequest(symbol="005930", side="sell", qty=1, order_type="market", **extra)
        with patch("kiwoom.orders._config"), patch("kiwoom.orders.check_order"), \
                patch("kiwoom.orders.request", side_effect=fake):
            korders.place_order(req, enforce_amount_cap=True)
        return calls[0]

    def test_default_exchange_is_sor(self):
        self.assertEqual(self._body()["dmst_stex_tp"], "SOR")

    def test_krx_exchange_passed_to_body(self):
        self.assertEqual(self._body(exchange="KRX")["dmst_stex_tp"], "KRX")

    def test_unknown_exchange_rejected(self):
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            self._body(exchange="NYSE")


class TestUnfilledWrapper(unittest.TestCase):
    """kiwoom.orders.get_unfilled — ka10075 body + 연속조회 병합."""

    def test_body_fields_and_paging(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "body": dict(body), "next_key": next_key})
            if cont_yn == "N":
                return TrResult(data={"oso": [{"ord_no": "0000070"}]}, cont_yn="Y", next_key="K2")
            return TrResult(data={"oso": [{"ord_no": "0000071"}]}, cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            rows = korders.get_unfilled("sell")

        self.assertEqual([r["ord_no"] for r in rows], ["0000070", "0000071"])
        self.assertEqual(calls[0]["api_id"], "ka10075")
        self.assertEqual(calls[0]["body"]["trde_tp"], "1")   # 매도
        self.assertEqual(calls[0]["body"]["all_stk_tp"], "0")
        self.assertEqual(calls[1]["next_key"], "K2")

    def test_buy_side_trde_tp(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        seen: list[str] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            seen.append(body["trde_tp"])
            return TrResult(data={}, cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            korders.get_unfilled("buy")
        self.assertEqual(seen, ["2"])

    def test_empty_oso(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        with patch("kiwoom.orders.request",
                   return_value=TrResult(data={}, cont_yn="N", next_key="")):
            self.assertEqual(korders.get_unfilled("sell"), [])


class TestOrderHistoryRoute(_OrdersTestBase):
    """GET /orders/history — 정규화(접두어 제거 + int 파싱)."""

    def test_normalizes_response(self):
        raw = [{
            "ord_no": "0000050", "stk_cd": "A069500",
            "cntr_qty": "0000000001", "cntr_uv": "0000012345",
            "ord_remnq": "0000000000",
        }]
        with patch("routers.orders.orders.get_order_history", return_value=raw):
            resp = self.client.get("/orders/history", params={"date": "20260615"})
        self.assertEqual(resp.status_code, 200)
        item = resp.json()[0]
        self.assertEqual(item["order_no"], "0000050")
        self.assertEqual(item["ticker"], "069500")
        self.assertEqual(item["cntr_qty"], 1)
        self.assertEqual(item["cntr_uv"], 12345)
        self.assertEqual(item["ord_remnq"], 0)

    def test_passes_date_through(self):
        seen: list[str] = []

        def fake(date, sell_tp="2"):
            seen.append((date, sell_tp))
            return []

        with patch("routers.orders.orders.get_order_history", side_effect=fake):
            self.client.get("/orders/history", params={"date": "20260601"})
            self.client.get("/orders/history", params={"date": "20260601", "side": "sell"})
        self.assertEqual(seen, [("20260601", "2"), ("20260601", "1")])

    def test_all_side_passes_sell_tp_zero(self):
        seen: list[str] = []

        def fake(date, sell_tp="2"):
            seen.append((date, sell_tp))
            return []

        with patch("routers.orders.orders.get_order_history", side_effect=fake):
            resp = self.client.get("/orders/history", params={"date": "20260601", "side": "all"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(seen, [("20260601", "0")])


class TestUnfilledRoute(_OrdersTestBase):
    """GET /orders/unfilled — 정규화(접두 제거 + int 파싱)."""

    def test_normalizes_response(self):
        raw = [{"ord_no": "0000070", "stk_cd": "A005930", "stk_nm": "삼성전자",
                "ord_qty": "0000000010", "ord_pric": "0000070000",
                "oso_qty": "0000000001", "ord_stt": "접수",
                "io_tp_nm": "+매수", "tm": "093015"}]
        with patch("routers.orders.orders.get_unfilled", return_value=raw):
            resp = self.client.get("/orders/unfilled", params={"side": "sell"})
        self.assertEqual(resp.status_code, 200)
        item = resp.json()[0]
        self.assertEqual(item["order_no"], "0000070")
        self.assertEqual(item["ticker"], "005930")
        self.assertEqual(item["stk_nm"], "삼성전자")
        self.assertEqual(item["ord_qty"], 10)
        self.assertEqual(item["ord_price"], 70000)
        self.assertEqual(item["oso_qty"], 1)
        self.assertEqual(item["ord_stt"], "접수")
        self.assertEqual(item["io_tp_nm"], "+매수")
        self.assertEqual(item["tm"], "093015")

    def test_passes_side(self):
        seen: list[str] = []
        with patch("routers.orders.orders.get_unfilled",
                   side_effect=lambda side: seen.append(side) or []):
            self.client.get("/orders/unfilled", params={"side": "sell"})
        self.assertEqual(seen, ["sell"])


class TestModifyWrapper(unittest.TestCase):
    """kiwoom.orders.modify_order — kt10002 body."""

    def test_body_fields(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "body": dict(body)})
            return TrResult(data={"ord_no": "0000099"}, cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            res = korders.modify_order("0000070", "005930", 71000, qty=5)

        self.assertEqual(res.order_no, "0000099")
        self.assertEqual(calls[0]["api_id"], "kt10002")
        b = calls[0]["body"]
        self.assertEqual(b["dmst_stex_tp"], "SOR")
        self.assertEqual(b["orig_ord_no"], "0000070")
        self.assertEqual(b["mdfy_uv"], "71000")
        self.assertEqual(b["mdfy_qty"], "5")

    def test_qty_zero_full(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        seen: list[str] = []
        with patch("kiwoom.orders.request",
                   side_effect=lambda *a, **k: seen.append(a[2]["mdfy_qty"]) or
                   TrResult(data={"ord_no": "1"}, cont_yn="N", next_key="")):
            korders.modify_order("0000070", "005930", 71000)
        self.assertEqual(seen, ["0"])

    def test_exchange_passthrough(self):
        """원주문 거래소를 넘긴다 — 동시호가(KRX) 주문 정정 대비. 기본 SOR."""
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        seen: list[str] = []
        with patch("kiwoom.orders.request",
                   side_effect=lambda *a, **k: seen.append(a[2]["dmst_stex_tp"]) or
                   TrResult(data={"ord_no": "1"}, cont_yn="N", next_key="")):
            korders.modify_order("0000070", "005930", 71000, exchange="KRX")
        self.assertEqual(seen, ["KRX"])


class TestCancelWrapper(unittest.TestCase):
    """kiwoom.orders.cancel_order — SOR 거래소를 유지한다."""

    def test_body_uses_sor(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "body": dict(body)})
            return TrResult(data={"ord_no": "0000099"}, cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            res = korders.cancel_order("0000070", "005930", qty=5)

        self.assertEqual(res.order_no, "0000099")
        self.assertEqual(calls[0]["api_id"], "kt10003")
        self.assertEqual(calls[0]["body"]["dmst_stex_tp"], "SOR")
        self.assertEqual(calls[0]["body"]["cncl_qty"], "5")

    def test_exchange_passthrough(self):
        """동시호가(KRX)로 낸 주문 취소는 KRX 로 보낸다."""
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        seen: list[str] = []
        with patch("kiwoom.orders.request",
                   side_effect=lambda *a, **k: seen.append(a[2]["dmst_stex_tp"]) or
                   TrResult(data={"ord_no": "1"}, cont_yn="N", next_key="")):
            korders.cancel_order("0000070", "005930", exchange="KRX")
        self.assertEqual(seen, ["KRX"])


class TestModifyRoute(_OrdersTestBase):
    """PATCH /orders/{order_no} — modify_order 위임 + 친화 에러."""

    def test_delegates(self):
        fake = OrderResult(accepted=True, order_no="0000099", message="", raw={})
        seen: list[tuple] = []
        with patch("routers.orders.orders.modify_order",
                   side_effect=lambda *a, **k: seen.append((a, k)) or fake):
            resp = self.client.patch("/orders/0000070",
                                     json={"symbol": "005930", "price": 71000, "qty": 5})
            self.client.patch("/orders/0000070",
                              json={"symbol": "005930", "price": 71000, "exchange": "KRX"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["order_no"], "0000099")
        self.assertEqual(seen[0], (("0000070", "005930", 71000, 5), {"exchange": "SOR"}))
        self.assertEqual(seen[1][1], {"exchange": "KRX"})

    def test_cancel_route_exchange(self):
        """DELETE /orders/{no}?exchange=KRX → cancel_order 에 전달. 미지정 SOR."""
        fake = OrderResult(accepted=True, order_no="0000099", message="", raw={})
        seen: list[dict] = []
        with patch("routers.orders.orders.cancel_order",
                   side_effect=lambda *a, **k: seen.append(k) or fake):
            self.client.delete("/orders/0000070", params={"symbol": "005930"})
            self.client.delete("/orders/0000070", params={"symbol": "005930", "exchange": "KRX"})
        self.assertEqual(seen, [{"exchange": "SOR"}, {"exchange": "KRX"}])

    def test_kiwoom_error_422(self):
        from kiwoom.client import KiwoomError
        with patch("routers.orders.orders.modify_order",
                   side_effect=KiwoomError("kt10002 return_code=1: 장 종료")):
            resp = self.client.patch("/orders/0000070",
                                     json={"symbol": "005930", "price": 71000})
        self.assertEqual(resp.status_code, 422)


class TestRealizedWrapper(unittest.TestCase):
    """kiwoom.orders.get_today_realized — ka10077 body + 연속조회 병합."""

    def test_body_and_paging(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "body": dict(body), "next_key": next_key})
            if cont_yn == "N":
                return TrResult(data={"tdy_rlzt_pl_dtl": [{"stk_cd": "A005930"}]},
                                cont_yn="Y", next_key="K2")
            return TrResult(data={"tdy_rlzt_pl_dtl": [{"stk_cd": "A005930"}]},
                            cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            rows = korders.get_today_realized("005930")

        self.assertEqual(len(rows), 2)
        self.assertEqual(calls[0]["api_id"], "ka10077")
        self.assertEqual(calls[0]["body"]["stk_cd"], "005930")
        self.assertEqual(calls[1]["next_key"], "K2")


class TestRealizedByDateWrapper(unittest.TestCase):
    """kiwoom.orders.get_realized_by_date — ka10072 body(strt_dt) + 병합."""

    def test_body_and_paging(self):
        from kiwoom import orders as korders
        from kiwoom.client import TrResult

        calls: list[dict] = []

        def fake(api_id, endpoint, body, *, cont_yn="N", next_key=""):
            calls.append({"api_id": api_id, "body": dict(body), "next_key": next_key})
            if cont_yn == "N":
                return TrResult(data={"dt_stk_div_rlzt_pl": [{"stk_cd": "A005930"}]},
                                cont_yn="Y", next_key="K2")
            return TrResult(data={"dt_stk_div_rlzt_pl": [{"stk_cd": "A005930"}]},
                            cont_yn="N", next_key="")

        with patch("kiwoom.orders.request", side_effect=fake):
            rows = korders.get_realized_by_date("005930", "20260623")

        self.assertEqual(len(rows), 2)
        self.assertEqual(calls[0]["api_id"], "ka10072")
        self.assertEqual(calls[0]["body"]["stk_cd"], "005930")
        self.assertEqual(calls[0]["body"]["strt_dt"], "20260623")
        self.assertEqual(calls[1]["next_key"], "K2")


class TestRealizedRoute(_OrdersTestBase):
    """GET /orders/realized/{ticker} — net 손익율·수수료·세금·손익금 정규화."""

    def test_date_param_routes_to_ka10072(self):
        raw = [{
            "stk_cd": "A005930", "cntr_qty": "1", "buy_uv": "1000",
            "tdy_sel_pl": "-569", "pl_rt": "-5.67",
            "tdy_trde_cmsn": "60", "tdy_trde_tax": "19",
        }]
        with patch("routers.orders.orders.get_realized_by_date", return_value=raw) as by_date, \
             patch("routers.orders.orders.get_today_realized") as today:
            body = self.client.get("/orders/realized/005930?date=20260623").json()
        by_date.assert_called_once_with("005930", "20260623")
        today.assert_not_called()
        self.assertEqual(body["pnl_pct"], -5.67)
        self.assertEqual(body["cmsn"], 60)
        self.assertEqual(body["tax"], 19)

    def test_single_row_uses_pl_rt(self):
        raw = [{
            "stk_cd": "A005930", "cntr_qty": "0000000010", "buy_uv": "0000001000",
            "tdy_sel_pl": "0000048500", "pl_rt": "+4.85",
            "tdy_trde_cmsn": "0000000150", "tdy_trde_tax": "0000001350",
        }]
        with patch("routers.orders.orders.get_today_realized", return_value=raw):
            resp = self.client.get("/orders/realized/005930")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["ticker"], "005930")
        self.assertTrue(body["found"])
        self.assertEqual(body["pnl_pct"], 4.85)
        self.assertEqual(body["sel_pl_won"], 48500)
        self.assertEqual(body["cmsn"], 150)
        self.assertEqual(body["tax"], 1350)
        self.assertEqual(body["qty"], 10)

    def test_negative_pl(self):
        raw = [{
            "stk_cd": "A005930", "cntr_qty": "0000000010", "buy_uv": "0000001000",
            "tdy_sel_pl": "-0000031500", "pl_rt": "-3.15",
            "tdy_trde_cmsn": "0000000150", "tdy_trde_tax": "0000001350",
        }]
        with patch("routers.orders.orders.get_today_realized", return_value=raw):
            body = self.client.get("/orders/realized/005930").json()
        self.assertEqual(body["pnl_pct"], -3.15)
        self.assertEqual(body["sel_pl_won"], -31500)

    def test_multi_row_recomputes_pct(self):
        # 같은 종목 2건: 손익금 합산, 손익율은 원가기준 재계산
        raw = [
            {"stk_cd": "A005930", "cntr_qty": "5", "buy_uv": "1000",
             "tdy_sel_pl": "2500", "pl_rt": "+5.00",
             "tdy_trde_cmsn": "10", "tdy_trde_tax": "90"},
            {"stk_cd": "A005930", "cntr_qty": "5", "buy_uv": "1000",
             "tdy_sel_pl": "-1500", "pl_rt": "-3.00",
             "tdy_trde_cmsn": "10", "tdy_trde_tax": "90"},
        ]
        with patch("routers.orders.orders.get_today_realized", return_value=raw):
            body = self.client.get("/orders/realized/005930").json()
        self.assertEqual(body["sel_pl_won"], 1000)
        self.assertEqual(body["cmsn"], 20)
        self.assertEqual(body["tax"], 180)
        # cost = 5*1000 + 5*1000 = 10000, pl 1000 → 10.0%
        self.assertEqual(body["pnl_pct"], 10.0)

    def test_decimal_money_fields_are_summed_without_becoming_zero(self):
        # ka10077은 분할체결의 평균원가·손익을 소수 문자열로 반환할 수 있다.
        raw = [
            {"stk_cd": "290560", "cntr_qty": "16", "buy_uv": "1348.3013699",
             "tdy_sel_pl": "863.1780822", "pl_rt": "+4.00",
             "tdy_trde_cmsn": "0", "tdy_trde_tax": "44"},
            {"stk_cd": "290560", "cntr_qty": "45", "buy_uv": "1348.3013699",
             "tdy_sel_pl": "2380.4383562", "pl_rt": "+3.92",
             "tdy_trde_cmsn": "0", "tdy_trde_tax": "126"},
            {"stk_cd": "290560", "cntr_qty": "12", "buy_uv": "1348.3013699",
             "tdy_sel_pl": "623.3835616", "pl_rt": "+3.85",
             "tdy_trde_cmsn": "0", "tdy_trde_tax": "33"},
        ]
        with patch("routers.orders.orders.get_today_realized", return_value=raw):
            body = self.client.get("/orders/realized/290560").json()
        self.assertEqual(body["sel_pl_won"], 3867)
        self.assertEqual(body["pnl_pct"], 3.93)
        self.assertEqual(body["qty"], 73)
        self.assertEqual(body["tax"], 203)

    def test_empty_not_found(self):
        with patch("routers.orders.orders.get_today_realized", return_value=[]):
            body = self.client.get("/orders/realized/005930").json()
        self.assertFalse(body["found"])
        self.assertEqual(body["pnl_pct"], 0.0)
        self.assertEqual(body["sel_pl_won"], 0)


class TestMarketOrderGuard(unittest.TestCase):
    """시장가 주문 금액 상한 — 매수만 현재가로 예상금액을 검사하고, 매도는 면제한다.

    매도까지 상한을 걸면 급등 종목의 손절/강제청산이 거부돼 포지션이 갇힌다.
    매도 수량 초과는 키움이 800033으로 거부하므로 가드가 중복으로 막을 필요가 없다.
    """

    MAX = 150_000

    def _cfg(self):
        from kiwoom.config import Config

        return Config(
            appkey="k", secretkey="s", env="paper",
            rest_host="https://mockapi.kiwoom.com", ws_host="wss://x",
            account_no="1", max_order_amount=self.MAX,
            token_cache_path=Path("/tmp/none.json"),
        )

    def _check(self, **kwargs):
        from kiwoom.guards import check_order

        base = {
            "qty": 1,
            "price": 0,
            "market": True,
            "side": "buy",
            "est_price": None,
            "enforce_amount_cap": True,
        }
        base.update(kwargs)
        check_order(self._cfg(), **base)

    def test_market_buy_over_cap_rejected(self):
        from kiwoom.guards import OrderRejected

        # 10,000원 × 20주 = 200,000 > 150,000
        with self.assertRaises(OrderRejected):
            self._check(qty=20, est_price=10_000)

    def test_market_buy_within_cap_passes(self):
        # 10,000원 × 10주 = 100,000 ≤ 150,000
        self._check(qty=10, est_price=10_000)

    def test_market_buy_without_price_rejected(self):
        from kiwoom.guards import OrderRejected

        with self.assertRaises(OrderRejected) as ctx:
            self._check(qty=1, est_price=None)
        self.assertIn("현재가", str(ctx.exception))

    def test_market_sell_exempt_from_cap(self):
        # 매도는 상한 초과 금액이어도 통과해야 한다(청산 차단 방지).
        self._check(qty=999, side="sell", est_price=10_000)

    def test_limit_sell_still_requires_positive_price(self):
        from kiwoom.guards import OrderRejected

        with self.assertRaises(OrderRejected):
            self._check(side="sell", market=False, price=0)

    def test_sell_zero_qty_rejected(self):
        from kiwoom.guards import OrderRejected

        with self.assertRaises(OrderRejected):
            self._check(qty=0, side="sell")


    def test_limit_cap_unchanged(self):
        from kiwoom.guards import OrderRejected

        self._check(qty=10, price=10_000, market=False)          # 100,000 ≤ 상한
        with self.assertRaises(OrderRejected):
            self._check(qty=20, price=10_000, market=False)      # 200,000 > 상한

    def test_manual_market_buy_skips_amount_cap_and_estimated_price(self):
        self._check(qty=1, est_price=None, enforce_amount_cap=False)

    def test_manual_limit_buy_skips_amount_cap_but_validates_price(self):
        from kiwoom.guards import OrderRejected

        self._check(qty=20, price=10_000, market=False, enforce_amount_cap=False)
        with self.assertRaises(OrderRejected):
            self._check(price=0, market=False, enforce_amount_cap=False)

    def test_manual_market_order_skips_quote_lookup(self):
        """수동 시장가는 상한 계산용 quote 장애와 무관하게 주문선까지 도달한다."""
        from kiwoom import orders as kiwoom_orders
        from kiwoom.client import TrResult
        from kiwoom.models import OrderRequest

        req = OrderRequest(
            symbol="161890", side="buy", qty=1,
            order_type="market", source="manual",
        )
        wire_result = TrResult(
            data={"ord_no": "0000001", "return_msg": "ok"},
            cont_yn="N", next_key="",
        )
        with patch("kiwoom.orders._config", return_value=self._cfg()), \
             patch("kiwoom.orders.quotes.get_quote") as quote, \
             patch("kiwoom.orders.request", return_value=wire_result) as wire:
            result = kiwoom_orders.place_order(req, enforce_amount_cap=False)

        quote.assert_not_called()
        wire.assert_called_once()
        self.assertEqual(wire.call_args.args[2]["dmst_stex_tp"], "SOR")
        self.assertTrue(result.accepted)

    def test_enforced_route_cannot_be_bypassed_by_manual_source(self):
        """자동매매 라우트는 body source가 manual이어도 상한을 유지한다."""
        from kiwoom import orders as kiwoom_orders
        from kiwoom.guards import OrderRejected
        from kiwoom.models import OrderRequest

        req = OrderRequest(
            symbol="005930", side="buy", qty=20,
            order_type="market", source="manual",
        )
        with patch("kiwoom.orders._config", return_value=self._cfg()), \
             patch("kiwoom.orders.quotes.get_quote") as quote, \
             patch("kiwoom.orders.request") as wire:
            quote.return_value.price = 10_000
            with self.assertRaises(OrderRejected):
                kiwoom_orders.place_order(req, enforce_amount_cap=True)

        quote.assert_called_once_with("005930")
        wire.assert_not_called()

    def test_quote_failure_rejects_before_wire(self):
        """자동 시장가의 현재가 조회가 실패하면 주문을 보내지 않고 거부한다."""
        from kiwoom import orders as kiwoom_orders
        from kiwoom.guards import OrderRejected
        from kiwoom.models import OrderRequest

        req = OrderRequest(
            symbol="005930", side="buy", qty=1,
            order_type="market", source="close_bet",
        )
        with patch("kiwoom.orders._config", return_value=self._cfg()), \
             patch("kiwoom.orders.quotes.get_quote", side_effect=RuntimeError("boom")), \
             patch("kiwoom.orders.request") as wire:
            with self.assertRaises(OrderRejected):
                kiwoom_orders.place_order(req, enforce_amount_cap=True)
        wire.assert_not_called()


class TestEnvFixedAtStartup(unittest.TestCase):
    """매매환경은 프로세스 시작 시 .env 로 고정 — 런타임 전환 경로가 없어야 한다.

    전환 API 는 접속 주소만 바꾸고 자격증명·계좌·실시간 체결 연결은 그대로 남겨
    혼합 상태를 만든다. FastApiMCP 가 라우트를 그대로 툴로 노출하므로 라우트가
    남아 있으면 LLM 에이전트도 환경을 뒤집을 수 있다.
    """

    def setUp(self):
        from main import app

        self.client = TestClient(app)

    def test_settings_post_is_gone(self):
        resp = self.client.post("/settings", json={"env": "real"})
        self.assertEqual(resp.status_code, 405)

    def test_update_settings_not_exposed_as_mcp_tool(self):
        schema = self.client.get("/openapi.json").json()
        ops = {
            op.get("operationId")
            for methods in schema["paths"].values()
            for op in methods.values()
            if isinstance(op, dict)
        }
        self.assertNotIn("update_settings", ops)
        self.assertIn("get_settings", ops)  # 조회는 남아야 함

    def test_no_runtime_env_setter(self):
        from kiwoom import config as cfg_mod

        self.assertFalse(hasattr(cfg_mod, "set_runtime_env"))


class TestEnvScopedCredentials(unittest.TestCase):
    """KIWOOM_ENV 한 줄로 주소·키·계좌가 함께 움직여야 한다.

    접두사 없는 이름만 쓰면 실전 키를 넣은 뒤 paper 로 되돌렸을 때
    "모의 주소 + 실전 키" 혼합 상태가 된다.
    """

    ENV_KEYS = (
        "KIWOOM_ENV",
        "KIWOOM_PAPER_APPKEY", "KIWOOM_PAPER_SECRETKEY", "KIWOOM_PAPER_ACCOUNT_NO",
        "KIWOOM_REAL_APPKEY", "KIWOOM_REAL_SECRETKEY", "KIWOOM_REAL_ACCOUNT_NO",
        "KIWOOM_APPKEY", "KIWOOM_SECRETKEY", "KIWOOM_ACCOUNT_NO",
        "KIWOON_MOCK_TR_APP_KEY", "KIWOON_MOCK_TR_APP_SECRET",
        "KIWOON_MOCK_TR_ACCOUNT_NO",
        "KIWOOM_PROFILE",
        "KIWOOM_HIGH52_REAL_APPKEY", "KIWOOM_HIGH52_REAL_SECRETKEY", "KIWOOM_HIGH52_REAL_ACCOUNT_NO",
    )

    def _load(self, **env):
        from kiwoom.config import load_config

        clean = {k: "" for k in self.ENV_KEYS}
        clean.update(env)
        with patch.dict(os.environ, clean, clear=False):
            return load_config()

    def test_real_picks_real_credentials(self):
        cfg = self._load(
            KIWOOM_ENV="real",
            KIWOOM_PAPER_APPKEY="pk", KIWOOM_PAPER_SECRETKEY="ps",
            KIWOOM_PAPER_ACCOUNT_NO="1111",
            KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs",
            KIWOOM_REAL_ACCOUNT_NO="9999",
        )
        self.assertEqual(cfg.appkey, "rk")
        self.assertEqual(cfg.account_no, "9999")
        self.assertEqual(cfg.rest_host, "https://api.kiwoom.com")

    def test_paper_picks_paper_credentials(self):
        cfg = self._load(
            KIWOOM_ENV="paper",
            KIWOOM_PAPER_APPKEY="pk", KIWOOM_PAPER_SECRETKEY="ps",
            KIWOOM_PAPER_ACCOUNT_NO="1111",
            KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs",
            KIWOOM_REAL_ACCOUNT_NO="9999",
        )
        self.assertEqual(cfg.appkey, "pk")
        self.assertEqual(cfg.account_no, "1111")
        self.assertEqual(cfg.rest_host, "https://mockapi.kiwoom.com")

    def test_legacy_names_still_work(self):
        """접두사 없는 기존 .env(KIWOON_MOCK_TR_*)도 그대로 로드된다."""
        cfg = self._load(
            KIWOOM_ENV="paper",
            KIWOON_MOCK_TR_APP_KEY="old", KIWOON_MOCK_TR_APP_SECRET="olds",
            KIWOON_MOCK_TR_ACCOUNT_NO="2222",
        )
        self.assertEqual(cfg.appkey, "old")
        self.assertEqual(cfg.account_no, "2222")

    def test_missing_credentials_raise(self):
        with self.assertRaises(RuntimeError):
            self._load(KIWOOM_ENV="real")

    def test_real_refuses_legacy_fallback(self):
        """real 은 KIWOOM_REAL_* 만 받는다 — 오타 하나로 모의 키가 실전에 실리면 안 된다."""
        with self.assertRaises(RuntimeError):
            self._load(
                KIWOOM_ENV="real",
                KIWOOM_APPKEY="old", KIWOOM_SECRETKEY="olds",
                KIWOON_MOCK_TR_APP_KEY="mk", KIWOON_MOCK_TR_APP_SECRET="ms",
                KIWOON_MOCK_TR_ACCOUNT_NO="2222",
            )

    def test_real_ignores_legacy_account_no(self):
        """키는 맞게 넣고 계좌만 레거시로 남긴 경우 — 모의 계좌번호가 새어들면 안 된다."""
        cfg = self._load(
            KIWOOM_ENV="real",
            KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs",
            KIWOON_MOCK_TR_ACCOUNT_NO="2222",
        )
        self.assertEqual(cfg.account_no, "")

    def test_no_profile_keeps_existing_names(self):
        cfg = self._load(
            KIWOOM_ENV="real",
            KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs", KIWOOM_REAL_ACCOUNT_NO="9999",
        )
        self.assertEqual(cfg.profile, "")
        self.assertEqual(cfg.appkey, "rk")

    def test_profile_picks_profile_credentials(self):
        cfg = self._load(
            KIWOOM_ENV="real", KIWOOM_PROFILE="high52",
            KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs", KIWOOM_REAL_ACCOUNT_NO="9999",
            KIWOOM_HIGH52_REAL_APPKEY="hk", KIWOOM_HIGH52_REAL_SECRETKEY="hs",
            KIWOOM_HIGH52_REAL_ACCOUNT_NO="5555",
        )
        self.assertEqual(cfg.profile, "HIGH52")
        self.assertEqual((cfg.appkey, cfg.secretkey, cfg.account_no), ("hk", "hs", "5555"))

    def test_profile_refuses_main_account_fallback(self):
        """profile 키가 비면 기존 계좌 키로 떨어지지 않고 기동이 실패해야 한다 (계좌 섞임 방지)."""
        with self.assertRaises(RuntimeError):
            self._load(
                KIWOOM_ENV="real", KIWOOM_PROFILE="HIGH52",
                KIWOOM_REAL_APPKEY="rk", KIWOOM_REAL_SECRETKEY="rs", KIWOOM_REAL_ACCOUNT_NO="9999",
            )

    def test_profile_requires_own_account_no(self):
        """계좌번호는 잔고·예수금 조회에 실린다. 비면 15:19 에야 터지므로 기동에서 막는다.

        기존 계좌 번호(KIWOOM_REAL_ACCOUNT_NO)로 떨어지지도 않아야 한다.
        """
        with self.assertRaises(RuntimeError):
            self._load(
                KIWOOM_ENV="real", KIWOOM_PROFILE="HIGH52",
                KIWOOM_REAL_ACCOUNT_NO="9999",
                KIWOOM_HIGH52_REAL_APPKEY="hk", KIWOOM_HIGH52_REAL_SECRETKEY="hs",
            )

    def test_profile_paper_refuses_legacy_fallback(self):
        with self.assertRaises(RuntimeError):
            self._load(
                KIWOOM_ENV="paper", KIWOOM_PROFILE="HIGH52",
                KIWOOM_APPKEY="old", KIWOOM_SECRETKEY="olds",
            )


if __name__ == "__main__":
    unittest.main()
