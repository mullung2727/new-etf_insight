"""broker 조회·주문 호출 모음 — 감시·청산 워커 공용. 워커는 이 클래스를 쓰거나
상속해 source·tag 만 정한다. 테스트는 가짜 io 로 바꾼다.

메서드:
  fills(side) -> {정규 주문번호: {"qty", "price"}} | None — "buy"/"sell" 체결 집계
  fills_both() -> (매수 체결, 매도 체결) — side=all 한 번 조회로 나눔
  unfilled(side) -> {정규 주문번호: {"ticker", "oso_qty"}} | None — 미체결 목록
  unfilled_both() -> (매수 미체결, 매도 미체결) — side=all 한 번 조회로 나눔
  tradable() -> {ticker: 수량} | None — 매도 가능 수량
  sell(t, qty, price, exchange="SOR") -> 주문번호 str (빈 값이면 실패) — price None 이면 시장가
  cancel(no, t) -> bool — 취소 요청 접수 여부
"""
from __future__ import annotations

import requests

try:
    from scripts.run_close_bet_exit import cancel_via_broker
except ImportError:  # scripts/ 직접 실행
    from run_close_bet_exit import cancel_via_broker
try:
    from scripts.run_pullback_exit import fetch_balance
except ImportError:  # scripts/ 직접 실행
    from run_pullback_exit import fetch_balance
try:
    from scripts.run_pullback_verify import aggregate_fills
except ImportError:  # scripts/ 직접 실행
    from run_pullback_verify import aggregate_fills
try:
    from scripts.run_verify import fetch_order_history, normalize_order_no
except ImportError:  # scripts/ 직접 실행
    from run_verify import fetch_order_history, normalize_order_no
try:
    from scripts.trading_batch_common import REQUEST_TIMEOUT, held_quantities
except ImportError:  # scripts/ 직접 실행
    from trading_batch_common import REQUEST_TIMEOUT, held_quantities

__all__ = ["BrokerIO"]


def _io_side(name: object) -> str | None:
    """"매수"만 있으면 "buy", "매도"만 있으면 "sell", 둘 다 있거나 둘 다 없으면 None."""
    s = str(name or "")
    has_buy, has_sell = "매수" in s, "매도" in s
    if has_buy == has_sell:
        return None
    return "buy" if has_buy else "sell"


def _to_unfilled(rows) -> dict[str, dict]:
    """미체결 행 목록 → {정규 주문번호: {"ticker", "oso_qty"}}."""
    return {normalize_order_no(x["order_no"]): {"ticker": x["ticker"], "oso_qty": int(x.get("oso_qty") or 0)}
            for x in rows}


class BrokerIO:
    """broker 조회·주문 호출 모음. source 는 주문 body 의 source, tag 는 출력 앞머리."""

    def __init__(self, url: str, day: str, source: str, tag: str = "[watch]"):
        self.url, self.day = url, day
        self._source, self._tag = source, tag

    def fills(self, side: str) -> dict[str, dict] | None:
        h = fetch_order_history(self.url, self.day, side)
        return None if h is None else aggregate_fills(h)

    def fills_both(self) -> tuple[dict[str, dict] | None, dict[str, dict] | None]:
        h = fetch_order_history(self.url, self.day, "all")
        if h is None:
            return None, None
        buys: list = []
        sells: list = []
        for row in h:
            raw = row.get("raw")
            side = _io_side(raw.get("io_tp_nm") if isinstance(raw, dict) else None)
            if side is None:
                print(f"{self._tag} 체결 한 번 조회 나눔 실패 — 따로 조회")
                return self.fills("buy"), self.fills("sell")
            (buys if side == "buy" else sells).append(row)
        return aggregate_fills(buys), aggregate_fills(sells)

    def unfilled(self, side: str) -> dict[str, dict] | None:
        try:
            r = requests.get(f"{self.url}/orders/unfilled", params={"side": side}, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            return _to_unfilled(r.json())
        except Exception as exc:
            print(f"{self._tag} 미체결({side}) 조회 실패: {exc}")
            return None

    def unfilled_both(self) -> tuple[dict[str, dict] | None, dict[str, dict] | None]:
        try:
            r = requests.get(f"{self.url}/orders/unfilled", params={"side": "all"}, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            rows = r.json()
            buys: list = []
            sells: list = []
            for row in rows:
                side = _io_side(row.get("io_tp_nm"))
                if side is None:
                    print(f"{self._tag} 미체결 한 번 조회 나눔 실패 — 따로 조회")
                    return self.unfilled("buy"), self.unfilled("sell")
                (buys if side == "buy" else sells).append(row)
            return _to_unfilled(buys), _to_unfilled(sells)
        except Exception as exc:
            print(f"{self._tag} 미체결(all) 조회 실패: {exc}")
            return None, None

    def tradable(self) -> dict[str, int] | None:
        return held_quantities(fetch_balance(self.url))

    def sell(self, ticker: str, qty: int, price: int | None, exchange: str = "SOR") -> str:
        body = {"symbol": ticker, "side": "sell", "qty": qty, "order_type": "market", "source": self._source,
                "exchange": exchange}
        if price:
            body.update(order_type="limit", price=price)
        try:
            r = requests.post(f"{self.url}/orders/strategy", json=body, timeout=REQUEST_TIMEOUT)
            if r.status_code == 422:
                print(f"{self._tag} {ticker} 매도 거부: {r.json().get('detail')}")
                return ""
            r.raise_for_status()
            d = r.json()
            return str(d.get("order_no") or "") if d.get("accepted") else ""
        except Exception as exc:
            print(f"{self._tag} {ticker} 매도 실패: {exc}")
            return ""

    def cancel(self, order_no: str, ticker: str, exchange: str = "SOR") -> bool:
        return cancel_via_broker(self.url, order_no, ticker, exchange)
