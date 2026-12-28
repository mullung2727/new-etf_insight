"""시세조회 — current price and order book."""

from __future__ import annotations

from typing import Any

from . import tr
from .client import request
from .models import Quote


def _to_int(val: Any) -> int | None:
    """Kiwoom prices come as strings, sometimes signed ('+1200', '-300')."""
    if val is None:
        return None
    try:
        return int(str(val).replace("+", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None


# Common keys Kiwoom uses for "current price" across TRs; first hit wins.
_PRICE_KEYS = ("cur_prc", "stk_prpr", "prpr", "last_prc")

# ka10095 1콜당 종목수 상한이 문서에 없어 보수적으로 분할(50). 실측 후 조정.
_WATCHLIST_CHUNK = 50
_MINUTE_SCOPES = {"1", "3", "5", "10", "15", "30", "45", "60"}


def _to_float(val: Any) -> float | None:
    """등락율 등 부호 포함 소수 문자열 → float ('+28.68' → 28.68)."""
    if val is None or val == "":
        return None
    try:
        return float(str(val).replace("+", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _abs_int(val: Any) -> int | None:
    """가격류 정규화 — ka10095 값은 부호가 등락방향이라 절대값이 실가격."""
    n = _to_int(val)
    return abs(n) if n is not None else None


def _signed_int(val: Any) -> int | None:
    """ka10061 음수는 '--28837'처럼 마이너스가 두 개로 온다 → 하나로 바꿔 _to_int에 위임."""
    if isinstance(val, str) and val.startswith("--"):
        val = "-" + val[2:]
    return _to_int(val)


def _strip_code(code: str) -> str:
    """ka10095는 보통 'A' 접두 없이 오지만 방어적으로 제거."""
    code = str(code).strip()
    return code[1:] if code[:1] == "A" and code[1:].isdigit() else code


def get_quote(symbol: str) -> Quote:
    """Return current price for a 6-digit symbol code (예: '005930')."""
    res = request(tr.TR_STOCK_INFO, tr.EP_STKINFO, {"stk_cd": symbol})
    data = res.data
    price = next((_abs_int(data[k]) for k in _PRICE_KEYS if k in data), None)
    return Quote(symbol=symbol, price=price, raw=data)


def get_watchlist_quotes(codes: list[str]) -> list[dict[str, Any]]:
    """복수종목 일괄시세 (ka10095). 관심종목 등록 불요·stateless — 매 콜에 코드 전달.

    codes를 `|`로 조인해 1콜에 N종목 조회. 상한 미확정이라 _WATCHLIST_CHUNK 단위 분할콜.
    가격류는 부호 제거 abs int, 등락율은 float, pred_pre_sig는 원본 문자열 유지.
    """
    cleaned = [c.strip() for c in codes if c and c.strip()]
    if not cleaned:
        return []

    out: list[dict[str, Any]] = []
    for i in range(0, len(cleaned), _WATCHLIST_CHUNK):
        chunk = cleaned[i : i + _WATCHLIST_CHUNK]
        res = request(
            tr.TR_WATCHLIST_QUOTE, tr.EP_STKINFO, {"stk_cd": "|".join(chunk)}
        )
        for it in res.data.get("atn_stk_infr", []) or []:
            out.append(
                {
                    "stk_cd": _strip_code(it.get("stk_cd", "")),
                    "cur_prc": _abs_int(it.get("cur_prc")),
                    "buy_bid": _abs_int(it.get("buy_bid")),
                    "sel_bid": _abs_int(it.get("sel_bid")),
                    "flu_rt": _to_float(it.get("flu_rt")),
                    "upl_pric": _abs_int(it.get("upl_pric")),
                    "lst_pric": _abs_int(it.get("lst_pric")),
                    "exp_cntr_pric": _abs_int(it.get("exp_cntr_pric")),
                    "pred_pre_sig": str(it.get("pred_pre_sig", "")).strip(),
                    "raw": it,
                }
            )
    return out


def get_stock_status(symbol: str) -> dict[str, Any]:
    """ka10100 종목정보 — 감리구분(정상/관리종목/거래정지/…)·투자유의(2=정리매매)·종목상태·상장일.
    판단(제외 여부)은 호출하는 전략이 한다. 여기선 필드 정리만."""
    d = request(tr.TR_STOCK_STATUS, tr.EP_STKINFO, {"stk_cd": symbol}).data
    return {
        "code": _strip_code(str(d.get("code") or symbol)),
        "name": d.get("name"),
        "audit_info": str(d.get("auditInfo") or "").strip(),
        "order_warning": str(d.get("orderWarning") or "").strip(),
        "state": str(d.get("state") or "").strip(),
        "reg_day": d.get("regDay"),
        "market_name": d.get("marketName"),
        "last_price": _abs_int(d.get("lastPrice")),
    }


_INVESTOR_FIELDS = (
    "ind_invsr", "frgnr_invsr", "orgn", "fnnc_invt", "insrnc", "invtrt",
    "etc_fnnc", "bank", "penfnd_etc", "samo_fund", "natn", "etc_corp", "natfor",
)


def get_investor_sum(symbol: str, start: str, end: str, amt_qty_tp: str = "1") -> dict[str, Any]:
    """ka10061 종목별투자자기관별합계요청 — 기간 내 투자자·기관별 순매수 합계.

    금액 단위는 스펙에 없음 — 부호(순매수/순매도)만 신뢰, 크기 단위는 실호출로 확인.
    """
    res = request(
        tr.TR_INVESTOR_SUM,
        tr.EP_STKINFO,
        {"stk_cd": symbol, "strt_dt": start, "end_dt": end,
         "amt_qty_tp": amt_qty_tp, "trde_tp": "0", "unit_tp": "1"},
    )
    rows = res.data.get("stk_invsr_orgn_tot", []) or []
    row = rows[0] if rows else {}
    out: dict[str, Any] = {k: _signed_int(row.get(k)) for k in _INVESTOR_FIELDS}
    out.update({"symbol": symbol, "start": start, "end": end, "amt_qty_tp": amt_qty_tp, "raw": row})
    return out


def get_stock_themes(symbol: str, days: int = 5) -> list[dict[str, Any]]:
    """ka90001 테마그룹별요청(종목검색) — 종목이 속한 테마와 테마 기간수익률."""
    if not 1 <= days <= 99:
        raise ValueError(f"days는 1~99 사이여야 함: {days}")
    res = request(
        tr.TR_THEME_GROUP,
        tr.EP_THEME,
        {"qry_tp": "2", "stk_cd": symbol, "date_tp": str(days),
         "thema_nm": "", "flu_pl_amt_tp": "1", "stex_tp": "1"},
    )
    out = []
    for it in res.data.get("thema_grp", []) or []:
        out.append(
            {
                "code": str(it.get("thema_grp_cd") or "").strip(),
                "name": str(it.get("thema_nm") or "").strip(),
                "stk_num": _to_int(it.get("stk_num")),
                "flu_rt": _to_float(it.get("flu_rt")),
                "period_return": _to_float(it.get("dt_prft_rt")),
                "rising": _to_int(it.get("rising_stk_num")),
                "falling": _to_int(it.get("fall_stk_num")),
                "main_stk": str(it.get("main_stk") or "").strip(),
            }
        )
    return out


def get_orderbook(symbol: str) -> dict[str, Any]:
    """Return raw 호가 (bid/ask ladder) for a symbol."""
    res = request(tr.TR_ORDERBOOK, tr.EP_MRKCOND, {"stk_cd": symbol})
    return res.data


def get_daily_chart(symbol: str, base_dt: str) -> list[dict[str, Any]]:
    """일봉 차트 (ka10081). base_dt(YYYYMMDD) 기준 과거 일봉 배열을 그대로 반환.

    각 항목: dt, open_pric, high_pric, low_pric, cur_prc(종가), trde_qty, pred_pre.
    날짜 범위 필터링은 호출측(프론트)에서 수행한다.
    """
    res = request(
        tr.TR_DAILY_CHART,
        tr.EP_CHART,
        {"stk_cd": symbol, "base_dt": base_dt, "upd_stkpc_tp": "1"},
    )
    return res.data.get("stk_dt_pole_chart_qry", [])


def get_minute_chart(
    symbol: str,
    tic_scope: str = "1",
    base_dt: str | None = None,
    *,
    cont_yn: str = "N",
    next_key: str = "",
) -> dict[str, Any]:
    """분봉 차트(ka10080) 한 페이지와 연속조회 키를 반환한다.

    tic_scope: 1, 3, 5, 10, 15, 30, 45, 60분.
    base_dt는 선택값(YYYYMMDD)이다. 다음 페이지는 직전 결과의
    cont_yn/next_key를 그대로 전달한다. 가격 부호는 원본 의미 보존을 위해 변환하지 않는다.
    """
    scope = str(tic_scope)
    if scope not in _MINUTE_SCOPES:
        raise ValueError(f"지원하지 않는 분봉 범위: {tic_scope}")
    if base_dt is not None and (len(base_dt) != 8 or not base_dt.isdigit()):
        raise ValueError("base_dt는 YYYYMMDD 형식이어야 함")

    body = {"stk_cd": symbol, "tic_scope": scope, "upd_stkpc_tp": "1"}
    if base_dt is not None:
        body["base_dt"] = base_dt
    res = request(
        tr.TR_MINUTE_CHART,
        tr.EP_CHART,
        body,
        cont_yn=cont_yn,
        next_key=next_key,
    )
    return {
        "stk_cd": res.data.get("stk_cd", symbol),
        "bars": res.data.get("stk_min_pole_chart_qry", []) or [],
        "cont_yn": res.cont_yn,
        "next_key": res.next_key,
    }


_VI_DIRECTION = {"all": "0", "up": "1", "down": "2"}


def get_vi_list(direction: str = "all") -> list[dict[str, Any]]:
    """ka10054 변동성완화장치 발동 종목. 최신 발동이 먼저 온다. 첫 페이지만 읽는다."""
    try:
        motn_drc = _VI_DIRECTION[direction]
    except KeyError:
        raise ValueError(f"direction은 all/up/down 중 하나여야 함: {direction}") from None
    res = request(
        tr.TR_VI_LIST,
        tr.EP_STKINFO,
        {
            "mrkt_tp": "000",
            "bf_mkrt_tp": "1",
            "stk_cd": "",
            "motn_tp": "0",
            "skip_stk": "000000000",
            "trde_qty_tp": "0",
            "min_trde_qty": "0",
            "max_trde_qty": "0",
            "trde_prica_tp": "0",
            "min_trde_prica": "0",
            "max_trde_prica": "0",
            "motn_drc": motn_drc,
            "stex_tp": "1",
        },
    )
    rows = res.data.get("motn_stk")
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for it in rows:
        row = dict(it)
        if "stk_cd" in row:
            row["stk_cd"] = _strip_code(row["stk_cd"])
        out.append(row)
    return out
