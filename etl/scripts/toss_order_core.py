"""토스 1주 주문 코어 — 신호를 받아 1주씩 주문·추적.

규칙(tp·close·추가 거절)은 주입으로 받는다. 이 모듈은 규칙 값을 모른다.
기록 파일이 곧 상태다. "주문 접수 여부를 모르는 경우"를 절대 "안 됐다"로
치지 않는다 — 모르면 UNKNOWN 으로 두고 찾아낸 뒤에만 다음 단계로 간다.
"""
from __future__ import annotations

import json
import os
import statistics
import time
from collections import namedtuple
from datetime import datetime
from pathlib import Path

import requests

try:
    from scripts import market_session, toss_feed
except ImportError:  # scripts/ 직접 실행
    import market_session
    import toss_feed
try:
    from scripts.notify import HEADLINE_OK, HEADLINE_WARN, headline
except ImportError:  # scripts/ 직접 실행
    from notify import HEADLINE_OK, HEADLINE_WARN, headline

BASE = "https://openapi.tossinvest.com/api/v1"
TIMEOUT = 5.0
KST = market_session.KST
REJECTED_STATUS = (400, 403, 404, 422)
REFRESH_BLOCK_S = 600
DONE_ST = ("IDLE", "DONE", "STUCK")  # flat 판정
FINAL = ("CANCELED", "REJECTED")

Placed = namedtuple("Placed", ["kind", "order_id", "code", "ms"])
# kind: ok(200) / rejected(400·403·404·422) / unknown(그 외 전부 — 접수 여부 모름)


def _num(v):
    """숫자·숫자 문자열 → float, 아니면 None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip().replace(",", ""))
        except ValueError:
            return None
    return None


def _epoch(v):
    """epoch(초·ms·문자열) 또는 ISO 시각 → epoch 초, 모르면 None."""
    n = _num(v)
    if n is not None:
        return n / 1000.0 if n > 1e12 else n
    if isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.timestamp() if dt.tzinfo else dt.replace(tzinfo=KST).timestamp()
    return None


def _order_id(o) -> str:
    if isinstance(o, str):
        return o
    if not isinstance(o, dict):
        return ""
    for k in ("orderId", "order_id", "id"):
        if o.get(k):
            return str(o[k])
    return ""


def _exec(o: dict) -> dict:
    e = o.get("execution")
    return e if isinstance(e, dict) else {}


def _filled(o: dict) -> float:
    v = _num(_exec(o).get("filledQuantity", o.get("filledQuantity")))
    return v if v is not None else 0.0


def _avgpx(o: dict):
    v = _num(o.get("averageFilledPrice"))
    return v if v is not None else _num(_exec(o).get("averageFilledPrice"))


def _fees(o: dict) -> tuple[float, float]:
    e = _exec(o)
    return _num(e.get("commission")) or 0.0, _num(e.get("tax")) or 0.0


def _status(o: dict) -> str:
    return str(o.get("status") or "").upper()


class TossApi:
    """토스 주문 API. Session 하나 재사용, 토큰은 toss_feed 공용 캐시."""

    def __init__(self, cid: str, secret: str, session=None):
        self._cid, self._secret = cid, secret
        self._sess = session or requests.Session()
        self._tok: str | None = None
        self._acct: str | None = None
        self.last_call = 0.0  # 마지막 API 호출 epoch — ping 생략 판단용
        self._no_refresh_until = 0.0

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self._tok}"}
        if self._acct:
            h["X-Tossinvest-Account"] = self._acct
        return h

    def _call(self, method: str, path: str, params=None, body=None):
        """(status|None, result|None, err). 401 이면 토큰 새로 받아 한 번만 재시도."""
        if self._tok is None:
            self._tok = toss_feed._token_get(self._cid, self._secret)
        url = BASE + path
        for i in range(2):
            self.last_call = time.time()
            try:
                if method == "GET":
                    r = self._sess.get(url, headers=self._headers(), params=params,
                                       timeout=TIMEOUT)
                else:
                    r = self._sess.post(url, headers=self._headers(), json=body,
                                        timeout=TIMEOUT)
            except Exception as e:
                return None, None, f"{type(e).__name__}: {e}"[:200]
            if r.status_code == 401 and i == 0:
                if time.time() < self._no_refresh_until:
                    try:
                        ftok = toss_feed._read_file(toss_feed._token_path())[0]
                    except Exception:
                        return r.status_code, *_parse(r)
                    if ftok and ftok != self._tok:
                        self._tok = ftok
                        continue
                    return r.status_code, *_parse(r)
                try:
                    self._tok = toss_feed._token_refresh(self._cid, self._secret, self._tok)
                except Exception as e:
                    self._no_refresh_until = time.time() + REFRESH_BLOCK_S
                    return None, None, f"token: {type(e).__name__}"[:200]
                continue
            if r.status_code == 401 and i == 1:
                self._no_refresh_until = time.time() + REFRESH_BLOCK_S
            return r.status_code, *_parse(r)
        return None, None, "unreachable"  # 도달 불가 — 타입 안심용

    def connect(self) -> None:
        """BROKERAGE 계좌가 정확히 1개여야 함. 토큰·계좌번호는 절대 출력 안 함."""
        st, res, err = self._call("GET", "/accounts")
        if st != 200 or res is None:
            raise RuntimeError(f"계좌 조회 실패: {err}")
        items = res if isinstance(res, list) else (
            res.get("items", []) if isinstance(res, dict) else [])
        accts = [a for a in items
                 if isinstance(a, dict) and a.get("accountType") == "BROKERAGE"]
        if len(accts) != 1:
            raise RuntimeError(f"BROKERAGE 계좌 {len(accts)}개 — 1개여야 함")
        self._acct = str(accts[0].get("accountSeq") or accts[0].get("accountNo") or "")
        if not self._acct:
            raise RuntimeError("계좌 번호 없음")

    def holdings(self) -> set[str]:
        st, res, err = self._call("GET", "/holdings")
        if st != 200 or not isinstance(res, dict):
            raise RuntimeError(f"보유 조회 실패: {err}")
        return {str(a.get("symbol")) for a in (res.get("items") or [])
                if isinstance(a, dict) and a.get("symbol")}

    def buying_power(self) -> int:
        st, res, err = self._call("GET", "/buying-power", params={"currency": "KRW"})
        if st != 200 or not isinstance(res, dict):
            raise RuntimeError(f"구매력 조회 실패: {err}")
        return int(res.get("cashBuyingPower") or 0)

    def place(self, symbol: str, side: str, price: int | None, cid: str) -> Placed:
        """1주 주문. unknown 은 같은 clientOrderId 로 0.3초 간격 최대 2번 더 시도."""
        body = {"clientOrderId": cid, "symbol": symbol, "side": side,
                "orderType": "LIMIT" if price is not None else "MARKET",
                "timeInForce": "DAY", "quantity": "1"}
        if price is not None:
            body["price"] = str(int(price))
        try:
            if self._tok is None:
                self._tok = toss_feed._token_get(self._cid, self._secret)
        except Exception as e:
            return Placed("unknown", "", f"token: {type(e).__name__}"[:200], 0)
        t0, ms, err = time.time(), 0, ""
        for i in range(3):
            if i:
                time.sleep(0.3)
            st, res, err = self._call("POST", "/orders", body=body)
            if i == 0:
                ms = int((time.time() - t0) * 1000)
            if st == 200:
                oid = _order_id(res)
                if oid:
                    return Placed("ok", oid, "", ms)
                err = err or "주문번호 없음"
            elif st in REJECTED_STATUS:
                if i == 0:
                    return Placed("rejected", "", err, ms)
                return Placed("unknown", "", err, ms)  # 앞선 시도가 접수됐을지 모름
        return Placed("unknown", "", err, ms)

    def order(self, order_id: str) -> dict | None:
        """원주문 조회. 실패하면 None — 호출자는 아무것도 바꾸지 않는다."""
        try:
            st, res, err = self._call("GET", f"/orders/{order_id}")
        except Exception:
            return None
        return res if st == 200 and isinstance(res, dict) else None

    def cancel(self, order_id: str) -> bool:
        """취소 요청. 확인은 원주문 조회로 (취소 응답의 orderId 는 새 번호라 버림)."""
        try:
            st, res, err = self._call("POST", f"/orders/{order_id}/cancel", body={})
        except Exception:
            return False
        return st == 200

    def find(self, symbol: str, side: str, since_epoch: float, known_ids,
             price: int | None, until_epoch=None) -> tuple:
        """OPEN·CLOSED 목록에서 내 주문 찾기. (조회 성공 여부, 주문|None)."""
        if not since_epoch:
            return False, None  # 시각 모름 — 알림으로만 남김
        end = max(since_epoch, until_epoch or since_epoch) + 60
        try:
            day = datetime.fromtimestamp(since_epoch, KST).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return False, None
        known = set(known_ids or ())
        found = {}
        closed_more = False
        for st in ("OPEN", "CLOSED"):
            try:
                code, res, err = self._call(
                    "GET", "/orders",
                    params={"status": st, "symbol": symbol, "from": day,
                            "to": day, "limit": 100})
            except Exception:
                return False, None
            if code != 200 or not isinstance(res, dict):
                return False, None
            items = res.get("orders")
            if not isinstance(items, list):
                return False, None
            if st == "CLOSED" and res.get("hasNext"):
                closed_more = True
            for o in items:
                if not isinstance(o, dict) or not _order_id(o):
                    continue
                if _order_id(o) in known:
                    continue
                if o.get("symbol") != symbol or o.get("side") != side:
                    continue
                if _num(o.get("quantity")) != 1:
                    continue
                ts = _epoch(o.get("orderedAt"))
                if ts is None or ts < since_epoch - 5 or ts > end:
                    continue
                if price is not None:
                    if o.get("orderType") != "LIMIT":
                        continue
                    if _num(o.get("price")) != _num(price):
                        continue
                elif o.get("orderType") != "MARKET":
                    continue
                found[_order_id(o)] = (ts, o)  # 같은 번호는 나중(CLOSED) 것
        if len(found) >= 2:
            return False, None  # 어느 것인지 모름 — 조회 실패와 같게
        if not found:
            return (False, None) if closed_more else (True, None)
        found = sorted(found.values(), key=lambda x: x[0])
        return True, found[0][1]

    def ping(self) -> None:
        try:
            self.buying_power()
        except Exception:
            pass


def _parse(r) -> tuple:
    """(result|None, err). 오류는 상태 + error.code/message + 본문 앞 200자."""
    try:
        d = r.json()
    except Exception:
        return None, f"HTTP {r.status_code} 응답 깨짐: {r.text[:200]}"
    if not isinstance(d, dict):
        return None, f"HTTP {r.status_code} 응답 깨짐: {str(d)[:200]}"
    if r.status_code == 200:
        return d.get("result"), ""
    e = d.get("error") or {}
    if not isinstance(e, dict):
        return None, f"HTTP {r.status_code} {r.text[:200]}".strip()[:300]
    return None, f"HTTP {r.status_code} {e.get('code', '')} {e.get('message', '')} {r.text[:200]}".strip()[:300]


class Mirror:
    """종목별 상태 기계. st(dict)는 JSON 그대로 — 기록 파일이 곧 상태다."""

    def __init__(self, E: str, api, clock, journal_path, notify, enabled_fn,
                 skip=None, *, tp_for, close_ts, check=None, ev_paths=None,
                 tag="[토스1주]"):
        self.E = E
        self.api = api
        self.clock = clock
        self.journal_path = Path(journal_path)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        self.notify = notify
        self.enabled_fn = enabled_fn
        self.skip = set(skip or ())
        self.states: dict[str, dict] = {}
        self.signals: set[str] = set()  # 통과한 신호 종목
        self.filled: set[str] = set()   # 매수 체결 종목
        self._close_ts: dict[str, float] = {}
        self._seq = 0
        self._log_need_nl_check = True  # 첫 기록·직전 실패 다음에만 끝줄바꿈 검사
        self._log_fail_notified = False  # 기록 실패 알림 하루 1회
        self.buy_ms: list = []  # ok 로 끝난 매수 주문 왕복 ms — 재주문 포함
        self._tp_for = tp_for
        self._close_ts_fn = close_ts
        self._check_fn = check or (lambda msg: None)
        self._ev_paths = ev_paths
        self.tag = tag

    def _close_ts_for(self, src: str) -> float:
        if src not in self._close_ts:
            self._close_ts[src] = self._close_ts_fn(src)
        return self._close_ts[src]

    def _cid(self, t: str, now: float, purpose: str) -> str:
        self._seq += 1
        return f"tm{self.E}{t}{purpose}{int(now * 1000)}{self._seq}"

    def _log(self, ev: str, t, **kw) -> bool:
        line = {"ts": self.clock.time(), "ev": ev, "t": t}
        line.update(kw)
        st = self.states.get(t)
        line["st"] = dict(st) if isinstance(st, dict) else None
        prefix = ""
        if self._log_need_nl_check:
            try:
                with open(self.journal_path, "rb") as rf:
                    rf.seek(-1, 2)
                    last = rf.read(1)
                    if last and last != b"\n":
                        prefix = "\n"
            except (FileNotFoundError, OSError, ValueError):
                pass
        try:
            with open(self.journal_path, "a", encoding="utf-8") as f:
                if prefix:
                    f.write(prefix)
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:
            print(f"{self.tag} 기록 실패 — 계속: {exc!r}", flush=True)
            self._log_need_nl_check = True
            return False
        self._log_need_nl_check = False
        return True

    def _alert(self, mark: str, result: str, body: str = "") -> None:
        try:
            self.notify(headline(mark, "데이트레이딩", "토스 1주", result,
                                 body=body or f"{self.tag} {self.E}\n{result}"))
        except Exception as exc:
            print(f"{self.tag} 알림 실패: {exc!r}", flush=True)

    def _filter(self, msg, recv: float):
        """통과면 None, 걸리면 사유."""
        if not isinstance(msg, dict):
            return "형식"
        t = msg.get("t")
        if msg.get("E") != self.E:
            return "날짜다름"
        if not (isinstance(t, str) and len(t) == 6 and t.isalnum()):
            return "티커"
        if _num(msg.get("limit")) is None or _num(msg.get("limit")) <= 0:
            return "limit"
        try:
            close_ts = self._close_ts_for(msg.get("src"))
        except KeyError:
            return "src모름"
        why_extra = self._check_fn(msg)
        if why_extra:
            return why_extra
        ts = _num(msg.get("ts"))
        if ts is None or recv - ts > 2:
            return "오래됨"
        if recv >= close_ts:
            return "정리지남"
        try:
            if not self.enabled_fn():
                return "꺼짐"
        except Exception:
            return "꺼짐"
        if t in self.skip:
            return "보유"
        if self.states.get(t, {}).get("st", "IDLE") != "IDLE":
            return "중복"
        return None

    def on_signal(self, msg, recv: float) -> None:
        t = msg.get("t") if isinstance(msg, dict) else None
        why = self._filter(msg, recv)
        if why:
            self._log("drop", t, why=why)
            return
        st = self.states.get(t) or {}
        sig_ts = _num(msg.get("ts"))
        st.update({"st": "BUYING", "src": msg.get("src"), "close_D": msg.get("close_D"),
                   "rng20": msg.get("rng20"), "limit": int(_num(msg.get("limit"))),
                   "hold_s": _num(msg.get("hold_s")) or 1.0, "sig_ts": sig_ts,
                   "sig_age_ms": int((recv - sig_ts) * 1000),
                   "buy_cid": self._cid(t, recv, "B"), "buy_no": None,
                   "buy_at": recv, "buy_ms": None, "buy_px": None,
                   "buy_filled_at": None, "fee_b": 0.0, "tax_b": 0.0,
                   "find_miss": 0, "next": 0.0})
        st.setdefault("rejects", 0)
        st.setdefault("ids", [])  # 새 신호에도 유지 — 옛 주문번호 제외용
        st.pop("unknown_notified", None)  # 새 신호 — 확인불가 알림 리셋
        self.states[t] = st
        self.signals.add(t)
        # 주문 전 먼저 기록 — 여기서 멈추면 UNKNOWN
        if not self._log("signal", t, src=st["src"]):
            st["st"] = "IDLE"
            if not self._log_fail_notified:
                self._log_fail_notified = True
                self._alert(HEADLINE_WARN, f"{t} 기록 실패 — 매수 안 함",
                            f"{self.tag} {self.E}\n{t} 기록 실패 — 주문 안 냄")
            return
        p = self.api.place(t, "BUY", st["limit"], st["buy_cid"])
        st["buy_ms"] = p.ms
        if p.kind == "ok":
            st["buy_no"] = p.order_id
            self._add_id(st, p.order_id)
            self.buy_ms.append(p.ms)
            st["next"] = self.clock.time() + float(st["hold_s"] or 0)
            self._log("buy", t, ms=p.ms, age_ms=st["sig_age_ms"], no=p.order_id)
        elif p.kind == "rejected":
            st["rejects"] = st.get("rejects", 0) + 1
            st["st"] = "DONE" if st["rejects"] >= 3 else "IDLE"
            self._log("buy_reject", t, ms=p.ms, code=p.code, n=st["rejects"])
        else:
            st["st"] = "UNKNOWN"
            st["unknown_of"] = {"to": "BUYING", "since": recv, "cid": st["buy_cid"],
                                "until": self.clock.time()}
            st["next"] = self.clock.time() + 2
            self._log("buy_unknown", t, ms=p.ms, code=p.code)

    def tick(self, now: float) -> None:
        """0.05초마다. now 는 epoch 초."""
        for t in sorted(self.states):
            st = self.states[t]
            s = st.get("st")
            if s in DONE_ST or s is None:
                continue
            if now < float(st.get("next") or 0):
                continue
            fn = {"BUYING": self._tick_buying, "BUY_CANCEL": self._tick_buy_cancel,
                  "HELD": self._tick_held, "TP_OPEN": self._tick_tp_open,
                  "TP_CANCEL": self._tick_tp_cancel, "MKT_OPEN": self._tick_mkt_open,
                  "UNKNOWN": self._tick_unknown}.get(s)
            if fn is None:
                continue
            try:
                fn(t, st, now)
            except Exception as exc:
                st["next"] = now + 1
                print(f"{self.tag} {t} {s} 예외 — 계속: {exc!r}", flush=True)
                if not st.get("exc_notified"):
                    st["exc_notified"] = True
                    self._alert(HEADLINE_WARN, f"{t} 처리 예외",
                                f"{self.tag} {self.E}\n{t} {s} 예외 — 1초 뒤 재시도: {exc!r}"[:500])

    def _to_held(self, t: str, st: dict, o: dict) -> None:
        st["st"] = "HELD"
        st["buy_px"] = _avgpx(o)
        est = st["buy_px"] is None
        if est:
            st["buy_px"] = st.get("limit")  # 체결가 모름 — 지정가로 추정
        st["buy_filled_at"] = _exec(o).get("filledAt")
        st["fee_b"], st["tax_b"] = _fees(o)
        st["next"] = 0.0
        self.filled.add(t)
        self._log("buy_fill", t, px=st["buy_px"], at=st["buy_filled_at"],
                  fee=st["fee_b"], tax=st["tax_b"], px_est=est)

    def _tick_buying(self, t: str, st: dict, now: float) -> None:
        o = self.api.order(st["buy_no"])
        if o is None:
            st["next"] = now + 0.5
            self._log("qfail", t, which="buy")
            return
        if _filled(o) >= 1:
            self._to_held(t, st, o)
            return
        self.api.cancel(st["buy_no"])
        st["st"] = "BUY_CANCEL"
        st["cancel_at"] = now
        st["next"] = now + 0.3
        self._log("buy_cancel", t)

    def _tick_buy_cancel(self, t: str, st: dict, now: float) -> None:
        o = self.api.order(st["buy_no"])
        if o is None:
            st["next"] = now + 0.5
            self._log("qfail", t, which="buy_cancel")
            return
        if _filled(o) >= 1:
            self._to_held(t, st, o)
            return
        if _status(o) in FINAL:
            st["st"] = "IDLE"
            st["next"] = 0.0
            self._log("buy_cancelled", t, status=_status(o))
            return
        if now - float(st.get("cancel_at") or 0) >= 5:
            self.api.cancel(st["buy_no"])
            st["cancel_at"] = now
            self._log("buy_recancel", t)
        st["next"] = now + 0.5

    def _tick_held(self, t: str, st: dict, now: float) -> None:
        mkt = now >= self._close_ts_for(st["src"])
        px = None if mkt else self._tp_for(st["src"], st["buy_px"], st["close_D"],
                                           st.get("rng20"))
        st["sell_kind"] = "mkt" if mkt else "tp"
        st["sell_cid"] = self._cid(t, now, "S")
        st["sell_px_plan"] = px
        st["sell_no"] = None
        st["sell_ms"] = None
        st["sell_at"] = now
        st.pop("unknown_notified", None)  # 새 매도 — 확인불가 알림 리셋
        st["st"] = "MKT_OPEN" if mkt else "TP_OPEN"
        # 1주뿐이라 두 번 팔리지 않음, 못 파는 쪽이 더 위험 — 기록 실패해도 판다
        if not self._log("sell_intent", t, kind=st["sell_kind"], px=px):  # place 전 기록
            if not self._log_fail_notified:
                self._log_fail_notified = True
                self._alert(HEADLINE_WARN, f"{t} 기록 실패 — 매도는 계속",
                            f"{self.tag} {self.E}\n{t} 기록 실패 — 매도는 계속")
        p = self.api.place(t, "SELL", px, st["sell_cid"])
        st["sell_ms"] = p.ms
        if p.kind == "ok":
            st["sell_no"] = p.order_id
            self._add_id(st, p.order_id)
            st["st"] = "MKT_OPEN" if mkt else "TP_OPEN"
            st["next"] = now + (1 if mkt else 3)
            self._log("sell", t, kind=st["sell_kind"], px=px, ms=p.ms, no=p.order_id)
        elif p.kind == "rejected":
            st["st"] = "HELD"  # intent 취소 — 아래 재시도·STUCK 규칙은 그대로
            if not st.get("sell_notified"):
                st["sell_notified"] = True
                self._alert(HEADLINE_WARN, f"{t} 매도 거부",
                            f"{self.tag} {self.E}\n{t} 매도 거부 — 10초 뒤 재시도: {p.code}")
            if mkt:
                st["mkt_rejects"] = st.get("mkt_rejects", 0) + 1
                if st["mkt_rejects"] >= 5:
                    self._to_stuck(t, st, p.code)
                    return
            st["next"] = now + 10 if mkt else min(now + 10, self._close_ts_for(st["src"]))
            self._log("sell_reject", t, kind=st["sell_kind"], ms=p.ms, code=p.code)
        else:
            st["st"] = "UNKNOWN"
            st["unknown_of"] = {"to": "MKT_OPEN" if mkt else "TP_OPEN",
                                "since": now, "cid": st["sell_cid"],
                                "until": self.clock.time()}
            st["find_miss"] = 0
            st["next"] = now + 2
            self._log("sell_unknown", t, kind=st["sell_kind"], ms=p.ms, code=p.code)

    def _to_stuck(self, t: str, st: dict, code) -> None:
        st["st"] = "STUCK"
        self._log("stuck", t, code=code)
        self._alert(HEADLINE_WARN, f"{t} 직접 팔아야 함",
                    f"{self.tag} {self.E}\n{t} 시장가 5번 거부 — 직접 팔아야 함")

    def _pnl(self, st: dict):
        if st.get("buy_px") is None or st.get("sell_px") is None:
            return None
        return int(st["sell_px"] - st["buy_px"] - (st.get("fee_b") or 0)
                   - (st.get("tax_b") or 0) - (st.get("fee_s") or 0)
                   - (st.get("tax_s") or 0))

    def _to_done(self, t: str, st: dict, o: dict) -> None:
        st["st"] = "DONE"
        st["sell_px"] = _avgpx(o) or st.get("sell_px_plan")
        st["sell_filled_at"] = _exec(o).get("filledAt")
        st["fee_s"], st["tax_s"] = _fees(o)
        st["next"] = 0.0
        self._log("sell_fill", t, kind=st.get("sell_kind"), px=st["sell_px"],
                  at=st["sell_filled_at"], fee=st["fee_s"], tax=st["tax_s"],
                  pnl=self._pnl(st))

    def _tick_tp_open(self, t: str, st: dict, now: float) -> None:
        o = self.api.order(st["sell_no"])
        if o is None:
            st["next"] = now + 3
            self._log("qfail", t, which="tp")
            return
        if _filled(o) >= 1:
            self._to_done(t, st, o)
            return
        if _status(o) in FINAL:
            st["st"] = "HELD"
            st["next"] = min(now + 10, self._close_ts_for(st["src"]))
            self._log("tp_cancelled", t, status=_status(o))
            return
        if now >= self._close_ts_for(st["src"]):
            self.api.cancel(st["sell_no"])
            st["st"] = "TP_CANCEL"
            st["cancel_at"] = now
            st["next"] = now + 0.3
            self._log("tp_cancel", t)
            return
        st["next"] = now + 3

    def _tick_tp_cancel(self, t: str, st: dict, now: float) -> None:
        o = self.api.order(st["sell_no"])
        if o is None:
            st["next"] = now + 0.5
            self._log("qfail", t, which="tp_cancel")
            return
        if _filled(o) >= 1:
            self._to_done(t, st, o)
            return
        if _status(o) in FINAL:
            st["st"] = "HELD"
            st["next"] = 0.0
            self._log("tp_cancelled", t, status=_status(o))
            return
        if now - float(st.get("cancel_at") or 0) >= 5:
            self.api.cancel(st["sell_no"])
            st["cancel_at"] = now
            self._log("tp_recancel", t)
        st["next"] = now + 0.5

    def _tick_mkt_open(self, t: str, st: dict, now: float) -> None:
        o = self.api.order(st["sell_no"])
        if o is None:
            st["next"] = now + 1
            self._log("qfail", t, which="mkt")
            return
        if _filled(o) >= 1:
            self._to_done(t, st, o)
            return
        if _status(o) in FINAL:
            st["mkt_rejects"] = st.get("mkt_rejects", 0) + 1
            if st["mkt_rejects"] >= 5:
                self._to_stuck(t, st, _status(o))
                return
            st["st"] = "HELD"
            st["next"] = now + 10
            self._log("mkt_cancelled", t, status=_status(o), n=st["mkt_rejects"])
            return
        st["next"] = now + 1

    def _add_id(self, st: dict, oid: str) -> None:
        ids = st.setdefault("ids", [])
        if oid and oid not in ids:
            ids.append(oid)

    def _known_ids(self) -> set:
        out = set()
        for st in self.states.values():
            out.update(st.get("ids") or ())
        return out

    def _tick_unknown(self, t: str, st: dict, now: float) -> None:
        uo = st.get("unknown_of") or {}
        to = uo.get("to") or "BUYING"
        side = "BUY" if to == "BUYING" else "SELL"
        px = st.get("limit") if side == "BUY" else st.get("sell_px_plan")
        ok, o = self.api.find(t, side, float(uo.get("since") or 0),
                              self._known_ids(), px, uo.get("until"))
        if not ok:
            st["next"] = now + 2
            self._log("qfail", t, which="find")
            since = float(uo.get("since") or 0)
            if not since:  # 시각 모름 — 처음 확인한 시각 기준
                since = float(uo.setdefault("first", now))
            if now - since >= 60 and not st.get("unknown_notified"):
                st["unknown_notified"] = True
                kind = "매수" if side == "BUY" else "매도"
                self._alert(HEADLINE_WARN, f"{t} 주문 확인 안 됨",
                            f"{self.tag} {self.E}\n{t} {kind} 주문 확인 안 됨 — "
                            f"토스 앱에서 확인, 프로그램은 계속 확인 중")
            return
        if o is None or not _order_id(o):
            st["find_miss"] = st.get("find_miss", 0) + 1
            if st["find_miss"] < 15:
                st["next"] = now + 2
                return
            if side == "BUY":
                if st["find_miss"] == 15:
                    self._log("giveup_buy", t)
                    self._alert(HEADLINE_WARN, f"{t} 매수 확인 불가 — 계속 확인 중, 새로 안 삼",
                                f"{self.tag} {self.E}\n{t} 매수 주문을 못 찾음(15회) — 계속 확인 중, 새로 안 삼")
                st["next"] = now + 30
            else:
                # 1주만 가진 종목이라 앞 매도가 살아 있으면 거래소가 거부한다
                st["st"] = "HELD"
                st["next"] = 0.0
                self._log("giveup_sell", t)
            return
        if side == "BUY":
            st["buy_no"] = _order_id(o)
        else:
            st["sell_no"] = _order_id(o)
        self._add_id(st, _order_id(o))
        st["st"] = to
        st["find_miss"] = 0
        st["next"] = 0.0
        st["unknown_of"] = None
        self._log("found", t, no=_order_id(o), to=to)

    def revive(self) -> None:
        """같은 날 기록 파일에서 종목 상태 되살리기. 깨진 줄은 무시."""
        try:
            raw = self.journal_path.read_bytes()
        except FileNotFoundError:
            return
        last = {}
        buys = []
        for bln in raw.splitlines():
            try:
                d = json.loads(bln.decode("utf-8"))
            except ValueError:
                continue
            if d.get("ev") == "buy" and isinstance(d.get("ms"), (int, float)):
                buys.append(d["ms"])
            if d.get("t") and isinstance(d.get("st"), dict):
                last[d["t"]] = d["st"]
        self.buy_ms = buys
        for t, st in last.items():
            need = {"BUYING": "buy_no", "BUY_CANCEL": "buy_no", "TP_OPEN": "sell_no",
                    "TP_CANCEL": "sell_no", "MKT_OPEN": "sell_no"}.get(st.get("st"))
            if need and not st.get(need):  # 주문을 쓰려다 멈춤 — 접수 여부 모름
                if need == "buy_no":
                    to, since = "BUYING", st.get("buy_at") or 0
                else:
                    to = "MKT_OPEN" if st.get("sell_kind") == "mkt" else "TP_OPEN"
                    since = st.get("sell_at") or st.get("buy_at") or 0
                st["st"] = "UNKNOWN"
                st["unknown_of"] = {"to": to, "since": since}
                st["find_miss"] = 0
            if st.get("st") == "UNKNOWN" and not isinstance(st.get("unknown_of"), dict):
                st["unknown_of"] = {"to": "BUYING", "since": 0}
                st["find_miss"] = 0
            if st.get("st") not in DONE_ST:
                st["next"] = 0.0
            self.states[t] = st
            self.signals.add(t)
            if st.get("buy_px") is not None:
                self.filled.add(t)

    def flat(self) -> bool:
        return all(st.get("st") in DONE_ST for st in self.states.values())

    def unfinished(self) -> list:
        return sorted(t for t, st in self.states.items()
                      if st.get("st") not in DONE_ST)

    def _kiwoom_stats(self, ev_paths):
        """두 감시 기록에서 (send ms 목록, fill 종목). 둘 다 못 읽으면 (None, None)."""
        if ev_paths is None:
            ev_paths = self._ev_paths
        if ev_paths is None:
            return None, None
        ms, filled, any_ok = [], set(), False
        for p in ev_paths:
            try:
                lines = Path(p).read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            any_ok = True
            for ln in lines:
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                if d.get("ev") == "send" and d.get("status") == "submitted" \
                        and isinstance(d.get("ms"), (int, float)):
                    ms.append(d["ms"])
                if d.get("ev") == "fill" and d.get("t"):
                    filled.add(d["t"])
        if not any_ok:
            return None, None
        return ms, filled

    def summary(self, ev_paths=None) -> tuple:
        """(mark, result, body)."""
        rows, pnl_total = [], 0
        ms_toss = [ms for ms in self.buy_ms if isinstance(ms, (int, float))]
        for t in sorted(self.signals):
            st = self.states.get(t) or {}
            p = self._pnl(st)
            if p is not None:
                pnl_total += p
            rows.append((t, st, p))
        kms, kfill = self._kiwoom_stats(ev_paths)
        bad = [t for t in sorted(self.signals)
               if (self.states.get(t) or {}).get("st") not in DONE_ST]
        stuck = [t for t in sorted(self.signals)
                 if (self.states.get(t) or {}).get("st") == "STUCK"]
        mark = HEADLINE_WARN if (bad or stuck) else HEADLINE_OK
        if not self.signals:
            result = "신호 없음"
        else:
            result = (f"신호 {len(self.signals)} · 체결 {len(self.filled)} · "
                      f"손익 {pnl_total:+,}원")
        lines = [f"{self.tag} {self.E}",
                 f"신호 {len(self.signals)}종목 · 매수체결 {len(self.filled)}종목 · "
                 f"손익 {pnl_total:+,}원(수수료·세금 차감)"]
        lines.append(f"토스 주문 왕복 중앙 {int(statistics.median(ms_toss)):,}ms"
                     if ms_toss else "토스 주문 왕복 중앙 없음")
        if kms is None:
            lines.append("키움 기록 없음")
        elif kms:
            lines.append(f"키움 매수 주문 중앙 {int(statistics.median(kms)):,}ms")
        else:
            lines.append("키움 매수 주문 없음")
        for t, st, p in rows:
            kt = ("키움체결" if t in kfill else "키움미체결") if kms is not None else "키움모름"
            bp, sp = st.get("buy_px"), st.get("sell_px")
            sig, bat = _epoch(st.get("sig_ts")), _epoch(st.get("buy_filled_at"))
            tail = "" if sig is None or bat is None \
                else f" 체결{int((bat - sig) * 1000):,}ms"
            if bp is None:
                lines.append(f"{t} {st.get('src') or '?'} 미체결 {kt}{tail}")
            elif sp is None:
                lines.append(f"{t} {st.get('src') or '?'} 매수 {int(bp):,} 보유중 {kt}{tail}")
            else:
                lines.append(f"{t} {st.get('src') or '?'} 매수 {int(bp):,} "
                             f"매도 {int(sp):,} 손익 {p:+,} {kt}{tail}")
        if bad:
            lines.append(f"미완료: {','.join(bad)}")
        if stuck:
            lines.append(f"STUCK: {','.join(stuck)}")
        return mark, result, "\n".join(lines)


class Clock:
    def now(self) -> datetime:
        return datetime.now(KST)

    def time(self) -> float:
        return time.time()
