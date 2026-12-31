"""지정가 매수 → 정한 시각에 취소 → 익절 지정가 매도 → 보유 시간 뒤 시장가 정리. 규칙 값은 주입으로 받는다."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

from scripts.chase_engine import ClientEngineApi, cancel_confirmed
from scripts.notify import HEADLINE_FAIL, HEADLINE_OK, HEADLINE_WARN, headline
from scripts.run_pullback_exit import fetch_balance
from scripts.run_verify import normalize_order_no

FIND_S = 30
SELL_POLL_S = 15.0
SELL_RETRY_S = 5.0
SELL_MAX_TRY = 3
MKT_RETRY_S = 5.0
MKT_MAX_TRY = 3
WAIT_MAX_FAIL = 5
ZERO_MAX = 20


def _write_json(path, payload: dict) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return p


def _ticker(row: dict) -> str:
    return str(row.get("ticker") or row.get("stk_cd") or row.get("symbol")
               or row.get("code") or "").removeprefix("A")


def _num(v) -> int:
    try:
        return abs(int(str(v).replace(",", "").strip()))
    except (TypeError, ValueError):
        return 0


def _avg(rows, nos) -> tuple[int, float]:
    want = {normalize_order_no(n) for n in nos if n}
    q = tot = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if normalize_order_no(r.get("order_no")) not in want:
            continue
        c = _num(r.get("cntr_qty"))
        q += c
        tot += c * _num(r.get("cntr_uv"))
    return q, (tot / q if q else 0)


def _match(row: dict, t: str, qty: int, px: int | None, *,
           filled: bool = False) -> bool:
    """미체결 행은 ord_qty·ord_price, 체결내역 행(filled)은 raw.ord_qty·raw.ord_uv."""
    if _ticker(row) != t:
        return False
    src = row.get("raw") if filled else row
    if not isinstance(src, dict):
        return False
    if _num(src.get("ord_qty")) != qty:
        return False
    if px is None:
        return True
    return _num(src.get("ord_uv" if filled else "ord_price")) == px


class OrderApi:
    """주문 broker. dry_run이면 주문만 가짜."""

    def __init__(self, client, url: str, dry_run: bool = False) -> None:
        self._url = url
        self._dry = dry_run
        self._client = client
        self._eng = ClientEngineApi(self._client)

    def place_limit(self, t: str, side: str, qty: int, price: int) -> dict:
        return self._client.place_limit(t, side, qty, price)

    def place_market(self, t: str, side: str, qty: int) -> dict:
        return self._client.place_market(t, side, qty)

    def cancel(self, no: str, t: str) -> bool:
        return True if self._dry else self._eng.cancel(no, t)

    def unfilled(self, side: str) -> dict | None:
        return {} if self._dry else self._eng.unfilled(side)

    def history(self, date: str, side: str) -> list[dict] | None:
        return [] if self._dry else self._client.history(date, side)

    def balance(self) -> dict:
        return fetch_balance(self._url)


class TimedOrderWorker:
    """지정가 매수 뒤 정한 시각 취소·익절 매도·시장가 정리."""

    def __init__(self, E, api, clock, notify, cfg, days_dir, events, *,
                 tag, label, stage, hold_s) -> None:
        self.E = E
        self.api = api
        self.clock = clock
        self.notify = notify
        self.cfg = cfg
        self.events = events
        self.dir = Path(days_dir)
        self.name = f"{E}.dry.json" if cfg.get("dry") else f"{E}.json"
        self.st = {"E": E, "done": {}, "orders_sent": 0, "pos": {}}
        self._told: set = set()
        self._dirty = False
        self._tag = tag
        self._label = label
        self._stage = stage
        self._hold_s = hold_s

    def load(self) -> None:
        p = self.dir / self.name
        if not p.exists():
            return
        st = json.loads(p.read_text(encoding="utf-8"))
        if st.get("E") == self.E and isinstance(st.get("pos"), dict):
            self.st = st
        self._dirty = False

    def _save(self) -> None:
        if not self._dirty:
            return
        _write_json(self.dir / self.name, self.st)
        self._dirty = False

    def _log(self, ev: str, **fields) -> None:
        if self.events is not None:
            self.events.log(ev, **fields)

    def _tell(self, mark: str, result: str, body: str = "") -> None:
        if self.cfg.get("dry"):
            result = f"[dry] {result}"
        msg = headline(mark, self._label, self._stage, result,
                       body=body or f"{self._tag} {self.E}\n{result}")
        print(msg, flush=True)
        try:
            self.notify(msg)
        except Exception as exc:
            print(f"{self._tag} 알림 실패 — 계속: {exc!r}", flush=True)

    def _tell_once(self, t: str, key: str, mark: str, result: str,
                   body: str = "") -> None:
        """같은 종목·같은 오류 알림은 하루 1번. 메모리라 재시작 뒤엔 다시 알림."""
        k = (t, key)
        if k in self._told:
            return
        self._told.add(k)
        self._tell(mark, result, body)

    def _drop(self, t: str, reason: str) -> None:
        self.st["done"][t] = reason
        self.st["pos"].pop(t, None)
        self._dirty = True

    def _cancel_at(self, t, p, now) -> datetime:
        raise NotImplementedError

    def _tp(self, t, p) -> int:
        raise NotImplementedError

    def _note(self, p) -> str:
        return ""

    def _no_fill_note(self, p) -> str:
        return ""

    def _place_buy(self, t, px, qty, now, **extra) -> None:
        self.st["pos"][t] = {"t": t, "stage": "sending", **extra,
                             "px": px, "qty": qty, "no": "",
                             "find_by": (now + timedelta(seconds=FIND_S)).isoformat(),
                             "fails": 0}
        self.st["orders_sent"] += 1
        self._dirty = True
        self._save()
        t0 = time.perf_counter()
        res = self.api.place_limit(t, "buy", qty, px)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        stt = res.get("status")
        self._log("send", t=t, side="buy", qty=qty, px=px, status=stt,
                  no=res.get("order_no"), ms=ms)
        if stt in ("submitted", "dry_run"):
            p = self.st["pos"][t]
            p["stage"] = "wait"
            p["no"] = str(res.get("order_no"))
            self._dirty = True
            self._tell(HEADLINE_OK, f"매수 주문 {t}",
                       f"{self._tag} {self.E}\n{t} {qty}주 @{px:,}\n주문번호 {p['no']}")
        elif stt == "unknown":
            pass  # sending 유지 — 자리는 저장 때 이미 차지
        else:
            self.st["orders_sent"] -= 1
            self._drop(t, "거부")

    def _find_ours(self, t: str, qty: int, px: int | None, side: str):
        try:
            u = self.api.unfilled(side)
            h = self.api.history(self.E, side)
        except Exception:
            return None
        found = []
        if isinstance(u, dict):
            for no, row in u.items():
                if isinstance(row, dict) and _match(row, t, qty, px):
                    found.append(str(no))
        for row in h or []:
            if isinstance(row, dict) and _match(row, t, qty, px, filled=True):
                no = row.get("order_no")
                if no and str(no) not in found:
                    found.append(str(no))
        return found[0] if len(found) == 1 else None

    def _drive(self, t: str, now: datetime) -> None:
        stage = self.st["pos"][t].get("stage")
        if stage == "sending":
            self._drive_sending(t, now)
        elif stage == "wait":
            self._drive_wait(t, now)
        elif stage == "hold":
            self._drive_hold(t, now)
        elif stage == "settle":
            self._drive_settle(t, now)

    def _drive_all(self, now: datetime) -> None:
        for t in list(self.st["pos"]):
            try:
                self._drive(t, now)
            except Exception as exc:
                self._log("error", t=t, msg=repr(exc))
                self._tell_once(t, f"drive:{type(exc).__name__}:{exc}",
                                HEADLINE_FAIL, f"오류 {t} — 다른 종목 계속",
                                f"{self._tag} {self.E}\n{t}: {exc!r}")

    def _report_left(self) -> list:
        left = [f"{t} {(p.get('buy_qty') or p.get('qty') or 0)}주"
                for t, p in self.st["pos"].items()]
        if left:
            self._tell(HEADLINE_FAIL, f"장 종료 잔류 {len(left)}종목 — 직접 확인",
                       f"{self._tag} {self.E}\n" + ", ".join(left))
        return left

    def _drive_sending(self, t: str, now: datetime) -> None:
        p = self.st["pos"][t]
        no = self._find_ours(t, p["qty"], p["px"], "buy")
        if no:
            p["stage"] = "wait"
            p["no"] = no
            self._dirty = True
            self._log("found", t=t, no=no)
            self._tell(HEADLINE_OK, f"매수 주문 {t} (확인됨)",
                       f"{self._tag} {self.E}\n{t} {p['qty']}주 @{p['px']:,}\n주문번호 {no}")
            return
        if now >= datetime.fromisoformat(p["find_by"]):
            self._log("find_giveup", t=t)
            self._tell(HEADLINE_FAIL, f"주문 확인 불가 {t} — 직접 확인",
                       f"{self._tag} {self.E}\n{t} 매수 unknown, 30초 안에 못 찾음 — 계좌에서 직접 확인")
            self._drop(t, "찾못")

    def _drive_wait(self, t: str, now: datetime) -> None:
        p = self.st["pos"][t]
        if now < self._cancel_at(t, p, now):
            return
        ok = cancel_confirmed(self.api, p["no"], t, side="buy")
        if ok and not p.get("cancelled"):
            p["cancelled"] = True
            self._dirty = True
        u = self.api.unfilled("buy")
        h = self.api.history(self.E, "buy")
        qty = avg = 0
        late = ""
        if u is None or h is None:
            late = "조회"
        elif normalize_order_no(p["no"]) in (u or {}):
            late = "미체결"
        else:
            qty, avg = _avg(h, [p["no"]])
            if qty <= 0 and not p.get("cancelled"):
                late = "내역"  # 취소 미확인 + 0 = 내역 늦음
            elif 0 < qty < p["qty"] and not p.get("cancelled"):
                if p["fails"] + 1 > WAIT_MAX_FAIL:
                    self._tell(HEADLINE_WARN, f"부분 체결 {t} — 보이는 수량으로 진행",
                               f"{self._tag} {self.E}\n{t} {qty}/{p['qty']}주 — 취소 미확인")
                else:
                    late = "부분"
        if late == "내역":
            # 취소 확인 조회 실패가 계속돼도 미체결에 없고 체결 0이면 20번 만에 포기
            p["zero_n"] = p.get("zero_n", 0) + 1
            self._dirty = True
            if p["zero_n"] >= ZERO_MAX:
                self._log("fill", t=t, qty=0, unconfirmed=True)
                _note = self._note(p)
                _t_line = f"{t} {_note}" if _note else t
                self._tell(HEADLINE_WARN, f"미체결 {t} — 안 삼 ⚠ 취소 확인 못 함, 계좌 확인",
                           f"{self._tag} {self.E}\n{_t_line}\n"
                           f"지정가 {p['px']:,} — 취소 확인 못 함, 계좌 확인")
                self._drop(t, "미체결")
                return
        elif p.get("zero_n"):
            p["zero_n"] = 0
            self._dirty = True
        if late:
            # 미확인이면 다음 바퀴(3초 루프)에 취소 재시도 포함 재확인
            p["fails"] += 1
            self._dirty = True
            self._log("cancel", t=t, ok=ok, fails=p["fails"], why=late)
            if p["fails"] > WAIT_MAX_FAIL:
                self._tell_once(t, "wait", HEADLINE_WARN,
                                f"취소·확인 지연 {t} — 계속 시도",
                                f"{self._tag} {self.E}\n{t} 미체결 확인 안 됨 ({p['fails']}회)")
            return
        if qty <= 0:
            self._log("fill", t=t, qty=0)
            _note = self._note(p)
            _t_line = f"{t} {_note}" if _note else t
            nofill = self._no_fill_note(p)
            px_line = f"지정가 {p['px']:,}" + (f" — {nofill}" if nofill else "")
            self._tell(HEADLINE_OK, f"미체결 {t} — 안 삼",
                       f"{self._tag} {self.E}\n{_t_line}\n{px_line}")
            self._drop(t, "미체결")
            return
        p.update({"stage": "hold", "buy_qty": qty, "buy_px": avg,
                  "buy_at": now.isoformat(), "sell_no": "", "tries": 0, "tp": 0,
                  "next_sell": now.isoformat(), "next_fill": now.isoformat(),
                  "sell_find_by": "", "mkt_no": "", "mkt_qty": 0, "mkt_find_by": "",
                  "mkt_tries": 0, "next_mkt": now.isoformat()})
        self._dirty = True
        self._log("fill", t=t, qty=qty, avg=avg)
        _note = self._note(p)
        _t_line = f"{t} {_note}" if _note else t
        self._tell(HEADLINE_OK, f"체결 {t} {qty}주 @{avg:,.0f}",
                   f"{self._tag} {self.E}\n{_t_line}\n"
                   f"지정가 {p['px']:,} 체결가 {avg:,.0f}")

    def _drive_hold(self, t: str, now: datetime) -> None:
        p = self.st["pos"][t]
        if now >= datetime.fromisoformat(p["buy_at"]) + timedelta(seconds=self._hold_s):
            p["stage"] = "settle"
            self._dirty = True
            self._drive_settle(t, now)
            return
        if p.get("sell_no"):
            if now < datetime.fromisoformat(p["next_fill"]):
                return
            p["next_fill"] = (now + timedelta(seconds=SELL_POLL_S)).isoformat()
            self._dirty = True
            h = self.api.history(self.E, "sell")
            if h is None:
                return
            sold, sp = _avg(h, [p["sell_no"]])
            if sold >= p["buy_qty"]:
                self._sold_done(t, sold, sp)
            return
        if p.get("sell_find_by"):
            self._find_step(t, now, p["buy_qty"], p["tp"], "sell", "sell_no",
                            f"매도 확인 불가 {t} — 직접 확인",
                            f"{self._tag} {self.E}\n{t} 매도 unknown — {p['buy_qty']}주 직접 확인")
            return
        if now >= datetime.fromisoformat(p["next_sell"]):
            self._sell_start(t, now)

    def _find_step(self, t: str, now: datetime, qty: int, px: int | None,
                   side: str, slot: str, result: str, body: str) -> bool:
        """unknown 찾기 한 걸음. 찾거나 기한 지남(stuck) True, 대기 중 False."""
        p = self.st["pos"][t]
        key = slot[:-3] + "_find_by"
        no = self._find_ours(t, qty, px, side)
        if no:
            p[slot] = no
            p[key] = ""
            self._dirty = True
            self._log("found", t=t, no=no)
            return True
        if now >= datetime.fromisoformat(p[key]):
            p["stage"] = "stuck"
            self._dirty = True
            self._tell(HEADLINE_FAIL, result, body)
            return True
        return False

    def _sell_start(self, t: str, now: datetime) -> None:
        p = self.st["pos"][t]
        tp = self._tp(t, p)
        p["tp"] = tp
        if tp <= 0 or p["buy_qty"] <= 0:
            p["stage"] = "stuck"
            self._dirty = True
            self._tell(HEADLINE_FAIL, f"매도가 이상 {t} — 직접 확인",
                       f"{self._tag} {self.E}\n{t} 익절가 {tp} — 직접 확인")
            return
        self._dirty = True
        self._save()
        t0 = time.perf_counter()
        res = self.api.place_limit(t, "sell", p["buy_qty"], tp)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        stt = res.get("status")
        self._log("send", t=t, side="sell", qty=p["buy_qty"], px=tp, status=stt,
                  no=res.get("order_no"), ms=ms)
        if stt in ("submitted", "dry_run"):
            p["sell_no"] = str(res.get("order_no"))
        elif stt == "unknown":
            p["sell_find_by"] = (now + timedelta(seconds=FIND_S)).isoformat()
        else:
            p["tries"] += 1
            p["next_sell"] = (now + timedelta(seconds=SELL_RETRY_S)).isoformat()
            if p["tries"] > SELL_MAX_TRY:
                p["stage"] = "settle"
                self._tell(HEADLINE_WARN, f"매도 주문 실패 {t} — 시간 정리에 맡김",
                           f"{self._tag} {self.E}\n{t} 지정가 매도 {p['tries']}회 실패")
        self._dirty = True

    def _drive_settle(self, t: str, now: datetime) -> None:
        p = self.st["pos"][t]
        if now < datetime.fromisoformat(p["buy_at"]) + timedelta(seconds=self._hold_s):
            return
        if not p.get("mkt_no"):
            if p.get("mkt_find_by"):
                self._find_step(t, now, p["mkt_qty"], None, "sell", "mkt_no",
                                f"시장가 확인 불가 {t} — 직접 확인",
                                f"{self._tag} {self.E}\n{t} 시장가 unknown — 직접 확인")
                return
            if now < datetime.fromisoformat(p.get("next_mkt") or p["buy_at"]):
                return
            if p.get("sell_no"):
                h = self.api.history(self.E, "sell")
                if h is None:
                    return
                sold, sp = _avg(h, [p["sell_no"]])
                if sold >= p["buy_qty"]:
                    self._sold_done(t, sold, sp)
                    return
                if not cancel_confirmed(self.api, p["sell_no"], t, side="sell"):
                    self._log("cancel", t=t, side="sell", ok=False)
                    return
                h = self.api.history(self.E, "sell")
                if h is None:
                    return
                sold, sp = _avg(h, [p["sell_no"]])
                remain = p["buy_qty"] - sold
                if remain <= 0:
                    self._sold_done(t, sold, sp)
                    return
            else:
                remain = p["buy_qty"]
            self._dirty = True
            self._save()
            t0 = time.perf_counter()
            res = self.api.place_market(t, "sell", remain)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            stt = res.get("status")
            self._log("send", t=t, side="sell", qty=remain, px=0, status=stt,
                      no=res.get("order_no"), kind="market", ms=ms)
            if stt in ("submitted", "dry_run"):
                p["mkt_no"] = str(res.get("order_no"))
                p["mkt_qty"] = remain
            elif stt == "unknown":
                p["mkt_qty"] = remain
                p["mkt_find_by"] = (now + timedelta(seconds=FIND_S)).isoformat()
            else:
                p["mkt_tries"] = p.get("mkt_tries", 0) + 1
                if p["mkt_tries"] > MKT_MAX_TRY:
                    p["stage"] = "stuck"
                    self._tell(HEADLINE_FAIL, f"시장가 실패 {t} — 직접 확인",
                               f"{self._tag} {self.E}\n{t} 시장가 {remain}주 실패 — 직접 확인")
                else:
                    p["next_mkt"] = (now + timedelta(seconds=MKT_RETRY_S)).isoformat()
                    self._log("mkt_retry", t=t, tries=p["mkt_tries"])
            self._dirty = True
            return
        h = self.api.history(self.E, "sell")
        if h is None:
            return
        sold, sp = _avg(h, [p.get("sell_no"), p["mkt_no"]])
        if sold >= p["buy_qty"]:
            self._sold_done(t, sold, sp)

    def _sold_done(self, t: str, sold: int, sp: float) -> None:
        p = self.st["pos"][t]
        bp = p["buy_px"]
        pnl = int(round((sp - bp) * p["buy_qty"]))
        pct = (sp / bp - 1) * 100 if bp else 0
        self._log("sold", t=t, qty=sold, px=sp, pnl=pnl)
        self._tell(HEADLINE_OK, f"매도 {t} 손익 {pnl:+,}원({pct:+.1f}%) (수수료·세금 전)",
                   f"{self._tag} {self.E}\n{t} 매수 {p['buy_qty']}주 @{bp:,.0f} → 매도 @{sp:,.0f}")
        self._drop(t, "정리완료" if p["stage"] == "settle" else "매도완료")
