"""후보 목록을 받아 실시간 체결가(0B)를 감시하다 지정가에 닿으면 매수하고, 자리 수·시간창·미체결 취소·익절·정리까지 맡는 공용 엔진. 어떤 종목을 왜 사는지·가격·비율은 호출하는 전략이 정한다.

io 프로토콜 (호출자가 구현하는 객체):
  fills(side) -> {정규 주문번호: {"qty", "price"}} | None — "buy"/"sell" 체결 집계
  unfilled(side) -> {정규 주문번호: {"ticker", "oso_qty"}} | None — 미체결 목록
  tradable() -> {ticker: 수량} | None — 매도 가능 수량
  fills_both()/unfilled_both() — 선택. 있으면 _refresh·정리가 한 번 조회로 (buy, sell)을 받음
  buy(t, qty, price, ioc=False) -> {"order_no", "status", ...} — 지정가 매수. ioc=True 면 broker IOC(즉시 체결분만, 나머지 자동 취소) — IOC 정책 src 에만 넘김
  sell(t, qty, price) -> 주문번호 str (빈 값이면 실패) — price None 이면 시장가
  cancel(no, t) -> bool — 취소 요청 접수 여부
  subscribe(codes) / unsubscribe_all() — 실시간 체결가 등록·해제
  day_rows() -> [원장 행] — 당일 원장 행 목록
  record(rows) — 원장 행 추가
  update(t, **fields) — 원장 행 갱신

원장 행에 엔진이 읽고 쓰는 키:
  읽기: ticker·src·ord1·q1·fq1·fp1·st1·prev_close·sell_ord·sell_ord2·sell_status·sell_qty·sell_px·tp_price·reason
  쓰기: fq1·fp1·st1·sell_ord·sell_qty·sell_px·sell_status·tp_price·reason
  (행 생성은 정책 make_row 이 맡는다. None 이면 ticker·src·ord1 등 기본 키만 채운 행)

Engine(E, url, cands, policies, io, clock, ...) 에 state=공유 상태(MinuteState 등)·
late=늦은 후보 수집기(LateOpens) 주입 가능. LateOpens 는 fetch(tickers) ->
{ticker: {"open", "name"}} 호출 가능 객체로 시가를 확보해 감시에 추가한다.
"""
from __future__ import annotations

import collections
import concurrent.futures
import json
import queue
import threading
import time
import traceback
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

try:
    from scripts import chase_engine, market_session
except ImportError:  # scripts/ 직접 실행
    import chase_engine
    import market_session
try:
    from scripts.funding_engine import max_order_amount
except ImportError:  # scripts/ 직접 실행
    from funding_engine import max_order_amount
try:
    from scripts.notify import HEADLINE_FAIL, HEADLINE_OK, HEADLINE_WARN, headline
except ImportError:  # scripts/ 직접 실행
    from notify import HEADLINE_FAIL, HEADLINE_OK, HEADLINE_WARN, headline
try:
    from scripts.run_verify import normalize_order_no
except ImportError:  # scripts/ 직접 실행
    from run_verify import normalize_order_no
try:
    from scripts.trading_batch_common import REQUEST_TIMEOUT, now_seoul
except ImportError:  # scripts/ 직접 실행
    from trading_batch_common import REQUEST_TIMEOUT, now_seoul

__all__ = ["SrcPolicy", "Engine", "Clock", "WatchState", "MinuteState", "LateOpens",
           "CloseApi", "feed_line", "sse_loop", "minute_close_before",
           "ords", "sold", "buy_fill", "slots_used", "slots_filled"]

STEP_S = 0.5
HIT_WAKE_S = 0.1  # 같은 종목 가격 알림 깨우기 최소 간격
HIT_KEEP_S = 0.5  # 닿았다 돌아간 가격 유효 시간
FILL_INTERVAL_S = 30.0
CLOSE_RETRY_S = 2.0
SSE_RETRY_S = 2.0
SENT_TTL_S = 60.0
IOC_SETTLE_S = 2.0  # IOC 송신 후 이 시간 지난 조회만 결과 확정으로 봄
REFRESH_FAIL_QUIT_S = 300.0
SSE_CHANNELS = "0B,00"
FEED_GAP_S = 3.0  # 전 종목 합친 틱이 이만큼 비면 수신 공백 (정상 ≤0.5초)
# 3초 넘게 늦은 체결도 공백으로 본다
FEE = 0.00015  # strategy_snapshot 과 같은 값
SELL_TAX = 0.0020  # strategy_snapshot 과 같은 값


@dataclass(frozen=True)
class SrcPolicy:
    """src 하나에 대한 감시·주문·청산 정책. 시각은 전부 "HH:MM:SS" 문자열."""

    start: str                 # 매수 시작. 이 시각 전에는 주문 없음 (감시는 유지)
    end: str                   # 매수 끝. 이 시각부터 새 주문 없음, 감시에서 뺌
    priority: int = 0          # 같은 바퀴 동시 닿음 순서 (작을수록 먼저)
    max_orders: int | None = None   # 하루 이 src 주문 상한 (성공 기준). None 이면 무제한
    cancel_unfilled_at: str | None = None  # 이 시각에 미체결 매수 취소(체결 0 이면 st1 cancelled) + 감시 끝
    cancel_on_full: bool = False     # 체결 자리 꽉 차면 미체결 매수 취소
    tp_mult: float | None = None     # None 이면 엔진이 청산 안 함(다른 워커 몫). 값이면 체결가×tp_mult 익절 + close_at 시장가 정리
    close_at: str | None = None      # tp_mult 있을 때 정리 시각
    pre_buy: Callable[[dict, datetime], tuple[bool, str | None, bool]] | None = None
        # 닿은 순간 한 번 호출 → (살지, 메시지, 오류인지). False 면 그 종목 오늘 끝.
        # 메시지는 로그로 찍고, 오류면 stats errors 에도 넣는다
    make_row: Callable[[dict, str, str], dict] | None = None   # (cand, order_no, status) → 원장 행. None 이면 기본 행
    ioc: bool = False  # True 면 닿을 때마다 남은 수량을 IOC 로 (broker order_type "ioc"). 원장 ord1 은 쉼표 목록
    own_slots: bool = False  # True 면 공용 자리(max_slots) 계산에서 빠지고 자기 max_orders 로만 제한
    rest_s: float | None = None  # 걸어두기 초. ioc=True 에서만. None 이면 기존 IOC 와 같음


@dataclass
class _RestOrder:
    """걸어두기 주문 1건 — 종목당 최대 1개."""

    nno: str
    orig: str
    src: str
    qty: int
    limit: int
    sent_at: datetime
    cancel_at: datetime | None = None
    immediate: int | None = None
    last_try: datetime | None = None
    failed_at: datetime | None = None
    poke_at: datetime | None = None


def slots_used(rows, fills, unfilled, srcs) -> int:
    """쓴 자리 = srcs 행 중 ord1 있고 매수 체결수량 > 0 또는 미체결 매수 있음."""
    n = 0
    for r in rows or []:
        if r.get("src") not in srcs or not r.get("ord1"):
            continue
        fq, _ = buy_fill(r, fills)
        if fq > 0:
            n += 1
        elif unfilled is not None and any(
                normalize_order_no(o) in (unfilled or {})
                for o in ords(r, "ord1")):
            n += 1
    return n


def slots_filled(rows, fills, srcs) -> int:
    """체결 자리 = srcs 행 중 ord1 매수 체결수량 > 0 인 행 수."""
    n = 0
    for r in rows or []:
        if r.get("src") not in srcs or not r.get("ord1"):
            continue
        fq, _ = buy_fill(r, fills)
        if fq > 0:
            n += 1
    return n


def _at(E: str, hms: str, like: datetime) -> datetime:
    """E 날짜 hms 시각. like 가 naive 면 naive 로 (테스트용 가짜 시계 대응)."""
    dt = market_session.at(E, hms)
    return dt.replace(tzinfo=None) if like.tzinfo is None else dt


def _print_notify(msg: str) -> None:
    """notify 미지정 시 대체 — 출력만 한다."""
    print(msg, flush=True)


class Clock:
    def now(self) -> datetime:
        return now_seoul()

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def wait(self, ev: threading.Event, s: float) -> bool:
        return ev.wait(s)


class WatchState:
    """SSE 스레드 → 메인 루프 공유 상태."""

    mine = None  # 내 종목 모음. None 이면 모든 주문 알림에 조회.

    def __init__(self):
        self._lock = threading.Lock()
        self.last_px: dict[str, int] = {}
        self._poke = False
        self.on_px = None  # 가격 알림 함수 (t, px, src, ok, traded). fast 엔진이 등록
        self.recv_ts = None  # 브로커가 키움에서 받은 시각 (ISO 문자열)

    def _tell(self, t: str, px: int, src: str, ok: bool, traded) -> None:
        """가격 알림 — on_px 있으면 부르고 예외는 삼킨다. 락 없이 부른다."""
        cb = self.on_px
        if cb is None:
            return
        try:
            cb(t, px, src, ok, traded)
        except Exception:
            pass

    def update_px(self, t: str, px: int) -> None:
        with self._lock:
            self.last_px[t] = px

    def publish(self, t: str, px: int, traded=None, src: str = "키움") -> bool:
        """원자적 반영 — 기본은 그대로 저장한다."""
        self.update_px(t, px)
        self._tell(t, px, src, True, traded)
        return True

    def snapshot_px(self) -> dict[str, int]:
        with self._lock:
            return dict(self.last_px)

    def snapshot_src(self) -> dict[str, str]:
        """종목별 가격 출처 — 기본은 기록 안 한다."""
        return {}

    def alt_link(self, key, up: bool) -> None:
        """두 번째 가격 연결 상태 — 기본은 무시한다."""
        return None

    def set_poke(self) -> None:
        with self._lock:
            self._poke = True

    def take_poke(self) -> bool:
        with self._lock:
            p, self._poke = self._poke, False
            return p

    def note_trade_time(self, hms) -> None:
        """체결시각 기록 — 기본 상태는 무시한다."""
        return None

    def trade_time(self, hms):
        """체결시각 파싱 — 시계가 없어 기본은 None."""
        return None

    def update_alt(self, t: str, px: int, traded) -> None:
        """두 번째 가격 — 기본은 그대로 반영한다."""
        self.publish(t, px, traded, "토스")

    def px_src(self, t: str) -> str:
        """마지막에 반영된 가격 출처 — 기본은 키움."""
        return "키움"


def _parse_trade_time(now: datetime, hms) -> datetime | None:
    """"20" 체결시각 HHMMSS → now 날짜 그 시각. 없거나 이상하면 None."""
    try:
        s = str(hms)
        if len(s) != 6 or not s.isdigit():
            return None
        hh, mm, ss = int(s[0:2]), int(s[2:4]), int(s[4:6])
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            return None
        return now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    except Exception:
        return None


class MinuteState(WatchState):
    """분별 종가 기억 상태 — 현재 분 직전까지의 마지막 가격을 기억한다. 락 재진입 불가라 부모 update_px 를 락 안에서 부르지 않는다."""

    def __init__(self, clock):
        super().__init__()
        self._clock = clock
        self._before: dict = {}  # 분키 → 그 분 첫 틱 오기 직전 last_px (최근 3분만)
        self._seed: dict[str, int] = {}
        self._seed_min = None
        self._last_tick = None
        self._gaps: list[tuple[datetime, datetime]] = []
        self._evicted = None
        self._lag_start = None
        self._lag_max = 0.0
        self._lag_last = None
        self._newest: dict[str, datetime] = {}
        self._alt_at = None
        self._src: dict[str, str] = {}
        self._alt_links: dict = {}

    @staticmethod
    def _minkey(now: datetime) -> datetime:
        return now.replace(second=0, microsecond=0)

    def _prune_gaps(self, now: datetime) -> None:
        """5분 지난 구간 정리 — 락 안에서만 부른다."""
        cut = now - timedelta(minutes=5)
        self._gaps = [g for g in self._gaps if g[1] >= cut]

    def _store_locked(self, t: str, px: int, now: datetime) -> None:
        """가격 저장 — 락 안에서만 부른다."""
        mk = self._minkey(now)
        if (self._last_tick is not None
                and (now - self._last_tick).total_seconds() > FEED_GAP_S):
            self._gaps.append((self._last_tick, now))
            self._prune_gaps(now)
        self._last_tick = now
        if mk not in self._before:
            self._before[mk] = dict(self.last_px)
            while len(self._before) > 3:
                old = min(self._before)
                del self._before[old]
                if self._evicted is None or old > self._evicted:
                    self._evicted = old
        self.last_px[t] = px

    def update_px(self, t: str, px: int) -> None:
        now = self._clock.now()
        with self._lock:
            self._store_locked(t, px, now)

    def publish(self, t: str, px: int, traded=None, src: str = "키움") -> bool:
        """신선도 확인·_newest 갱신·가격·출처를 락 한 번에 반영. traded None 이면 확인 없이 반영."""
        now = self._clock.now()
        if traded is None:
            with self._lock:
                self._store_locked(t, px, now)
                self._src[t] = src
            self._tell(t, px, src, True, None)
            return True
        if (traded.tzinfo is None) != (now.tzinfo is None):
            traded = traded.replace(tzinfo=now.tzinfo)
        # PC 시계가 조금 늦으면 미래 체결이 정상으로 오니 60초까지는 봐준다
        if (traded - now).total_seconds() > 60:
            return False
        traded = traded.replace(microsecond=0)
        with self._lock:
            prev = self._newest.get(t)
            if prev is not None:
                if (traded.tzinfo is None) != (prev.tzinfo is None):
                    traded = traded.replace(tzinfo=prev.tzinfo)
                if traded < prev:  # 같은 초는 받아들인다
                    ok = False
                else:
                    ok = True
            else:
                ok = True
            if ok:
                self._newest[t] = traded
                self._store_locked(t, px, now)
                self._src[t] = src
        self._tell(t, px, src, ok, traded)
        return ok

    def trade_time(self, hms):
        return _parse_trade_time(self._clock.now(), hms)

    def update_alt(self, t: str, px: int, traded: datetime) -> None:
        """두 번째 가격 — 3초 넘게 늦으면 버린다."""
        now = self._clock.now()
        if (traded.tzinfo is None) != (now.tzinfo is None):
            traded = traded.replace(tzinfo=now.tzinfo)
        if (now - traded).total_seconds() > FEED_GAP_S:
            return
        with self._lock:
            self._alt_at = now
        self.publish(t, px, traded, "토스")

    def alt_link(self, key, up: bool) -> None:
        with self._lock:
            self._alt_links[key] = up

    def snapshot_src(self) -> dict[str, str]:
        with self._lock:
            return dict(self._src)

    def px_src(self, t: str) -> str:
        with self._lock:
            return self._src.get(t, "키움")

    def note_trade_time(self, hms) -> None:
        """체결시각이 늦으면 그 구간을 수신 공백으로 넣는다. 두 번째 가격이 살아 있으면 공백으로 안 본다."""
        try:
            now = self._clock.now()
            traded = _parse_trade_time(now, hms)
            if traded is None:
                return
            lag = (now - traded).total_seconds()
        except Exception:
            return
        msg = None
        try:
            with self._lock:
                alt_alive = (self._alt_at is not None
                             and (now - self._alt_at).total_seconds() <= FEED_GAP_S
                             and all(self._alt_links.values()))
                if lag > FEED_GAP_S:
                    if not alt_alive:
                        if self._gaps and self._gaps[-1][1] >= traded:
                            st = self._gaps[-1][0]
                            self._gaps[-1] = (min(st, traded), now)
                        else:
                            self._gaps.append((traded, now))
                        self._prune_gaps(now)
                    if self._lag_start is None:
                        self._lag_start = now
                        self._lag_max = lag
                        self._lag_last = now
                        msg = f"[watch] 가격 지연 시작 {now:%H:%M:%S} ({int(lag)}초)"
                    else:
                        if lag > self._lag_max:
                            self._lag_max = lag
                        self._lag_last = now
                else:
                    if (self._lag_start is not None and self._lag_last is not None
                            and (now - self._lag_last).total_seconds() >= 5.0):
                        msg = (f"[watch] 가격 지연 끝 {now:%H:%M:%S} — "
                               f"시작 {self._lag_start:%H:%M:%S}, 최대 {int(self._lag_max)}초")
                        self._lag_start = None
                        self._lag_max = 0.0
                        self._lag_last = None
        except Exception:
            return
        if msg is not None:
            try:
                print(msg, flush=True)
            except Exception:
                pass

    def seed(self, prices: dict[str, int]) -> None:
        """외부 조회로 받은 현재가 — last_px 에는 넣지 않는다 (닿음 오인 금지)."""
        now = self._clock.now()
        mk = self._minkey(now)
        with self._lock:
            self._seed = dict(prices)
            self._seed_min = mk
            if self._last_tick is None:
                self._last_tick = now

    def closes_before(self, now: datetime) -> dict[str, int]:
        """now 분 시작 전 마지막 가격. 틱은 새 분을 연 스냅샷, 시드는 다음 분부터 밑에 깐다."""
        mk = self._minkey(now)
        with self._lock:
            if self._evicted is not None and mk <= self._evicted:
                return {}
            later = [k for k in self._before if k >= mk]
            out = dict(self._before[min(later)]) if later else dict(self.last_px)
            seed, seed_min = self._seed, self._seed_min
        if seed and seed_min is not None and mk > seed_min:
            out = {**seed, **out}
        return out

    def gap_before(self, now: datetime) -> bool:
        """now 분 시작 전 1분 안에 닿는 수신 공백이 있으면 True. 진행 중 공백·틱 없음도 True.
        3초 넘게 늦은 체결도 공백으로 본다."""
        mk = self._minkey(now)
        with self._lock:
            gaps = list(self._gaps)
            last = self._last_tick
        if last is None:
            return True
        if (now - last).total_seconds() > FEED_GAP_S:
            gaps.append((last, now))
        lo = mk - timedelta(seconds=60)
        return any(a < mk and b > lo for a, b in gaps)


class LateOpens:
    """늦은 시가(개장 VI 등) 종목 — deadline 까지 백그라운드로 시가 확보해 감시에 추가. 감시 시작을 막지 않는다.

    items: [(cand 원본 dict(ticker 포함), src)]
    make(c, src, open, name) -> dict | None — 감시 후보 dict 생성. None 이면 버림
    fetch(tickers) -> {ticker: {"open", "name"}} — 시가 조회
    """

    def __init__(self, items, make, fetch, io, clock, deadline, *,
                 tag="[watch]", interval=2.0):
        self._items = list(items)
        self._make, self._fetch, self._io = make, fetch, io
        self._clock, self._deadline = clock, deadline
        self._tag, self._interval = tag, interval
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._th: threading.Thread | None = None

    def start(self) -> None:
        if self._th is not None:
            return
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()

    def stop(self) -> None:
        self._stop.set()
        if self._th is not None:
            self._th.join(timeout=REQUEST_TIMEOUT + 5)
            if self._th.is_alive():
                print(f"{self._tag} 늦은 시가 스레드 아직 실행 중", flush=True)

    def drain(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                return out

    def _run(self) -> None:
        by_t = {c["ticker"]: (c, src) for c, src in self._items}
        made: dict[str, dict] = {}  # 시가 확보·등록 재시도 대기 — open·name 기억, 등록만 다시
        done: set[str] = set()
        sub_failed: set[str] = set()  # 등록 한 번이라도 시도해 실패 — 제외 문구 구분용
        while (len(done) < len(by_t) and not self._stop.is_set()
                and self._clock.now() < self._deadline):
            rest = [t for t in by_t if t not in done and t not in made]
            got: dict = {}
            if rest:
                try:
                    got = self._fetch(rest) or {}
                except Exception as exc:
                    print(f"{self._tag} 시가 조회 실패: {exc!r}", flush=True)
            for t in rest:
                info = got.get(t) or {}
                o = info.get("open")
                if not o:  # 0/None → 다음 바퀴
                    continue
                c, src = by_t[t]
                try:
                    d = self._make(c, src, o, info.get("name"))
                except Exception as exc:
                    print(f"{self._tag} {t} 후보 생성 실패: {exc!r}", flush=True)
                    done.add(t)
                    continue
                if d is None:
                    done.add(t)
                    continue
                made[t] = d
            for t, d in list(made.items()):
                if self._stop.is_set():
                    return
                if self._clock.now() >= self._deadline:
                    break
                try:
                    self._io.subscribe([t])
                except Exception as exc:
                    print(f"{self._tag} {t} 실시간 등록 실패: {exc!r}", flush=True)
                    sub_failed.add(t)
                    continue  # 버리지 않고 다음 바퀴에 재시도
                d["late"] = True
                self._q.put(d)
                print(f"{self._tag} {t} 늦은 시가 확보 — 감시 추가", flush=True)
                del made[t]
                done.add(t)
            if len(done) < len(by_t):
                self._stop.wait(self._interval)
        if self._stop.is_set():
            return
        for t in by_t:
            if t in done:
                continue
            if t in made:
                if t in sub_failed:
                    print(f"{self._tag} 제외(실시간 등록 실패) {t}", flush=True)
                else:
                    print(f"{self._tag} 제외(마감 지남) {t}", flush=True)
            else:
                print(f"{self._tag} 제외(시가 없음) {t}", flush=True)


def _order_ticker(payload) -> str | None:
    """주문 알림 payload → 6자 종목코드. "A005930"·"005930_AL" → "005930". 모르면 None."""
    if not isinstance(payload, dict):
        return None
    v = payload.get("9001")
    if not isinstance(v, str):
        return None
    s = v.strip().split("_", 1)[0]
    if len(s) == 7 and s.startswith("A"):
        s = s[1:]
    return s if len(s) == 6 and s.isascii() and s.isalnum() else None


def feed_line(state: WatchState, line: str) -> None:
    """SSE 한 줄 반영. 0B=현재가 저장, 00=체결 조회 신호. 모르는 줄은 무시."""
    s = (line or "").strip()
    if not s.startswith("data:"):
        return
    try:
        msg = json.loads(s[5:].strip())
    except Exception:
        return
    if not isinstance(msg, dict):
        return
    if msg.get("channel") == "00":
        t = _order_ticker(msg.get("payload"))
        if t is not None and state.mine is not None and t not in state.mine:
            return
        state.set_poke()
        return
    if msg.get("channel") != "0B":
        return
    p = msg.get("payload") or {}
    try:
        t = str(p.get("item"))
        px = abs(int(p.get("10")))
    except Exception:
        return
    try:
        state.note_trade_time(p.get("20"))
    except Exception:
        pass
    try:
        traded = state.trade_time(p.get("20"))
    except Exception:
        traded = None
    try:
        state.recv_ts = p.get("_recv_ts")
    except Exception:
        pass
    try:
        if not state.publish(t, px, traded, "키움"):
            return
    except Exception:
        return


def sse_loop(url: str, state: WatchState, stop: threading.Event, clock,
             channels: str = SSE_CHANNELS, tag: str = "[watch]") -> None:
    """SSE 수신 루프 (별도 스레드). 끊기면 잠시 뒤 재접속."""
    while not stop.is_set():
        try:
            with requests.get(f"{url}/events", params={"ch": channels},
                              stream=True, timeout=(10, 65)) as r:
                r.raise_for_status()
                for line in r.iter_lines(decode_unicode=True):
                    if stop.is_set():
                        break
                    if line:
                        feed_line(state, line)
        except Exception as exc:
            if not stop.is_set():
                print(f"{tag} SSE 끊김: {exc} — {SSE_RETRY_S:.0f}초 뒤 재접속", flush=True)
        if not stop.is_set():
            clock.sleep(SSE_RETRY_S)


def minute_close_before(url: str, day: str, t: str, now: datetime, *,
                        tag: str = "[watch]") -> int | None:
    """수신 공백 때 틱 대신 쓰는 직전 분봉 종가. 실패·이상 응답 → None."""
    try:
        r = requests.get(f"{url}/quotes/{t}/minute",
                         params={"tic_scope": 1, "base_dt": day},
                         timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        print(f"{tag} {t} 분봉 조회 실패: {exc!r}", flush=True)
        return None
    bars = data.get("bars") if isinstance(data, dict) else None
    if not isinstance(bars, list):
        return None
    hhmm = now.strftime("%H%M")
    best = None
    for b in bars:
        if not isinstance(b, dict):
            continue
        tm = str(b.get("cntr_tm") or "")
        if len(tm) < 12 or tm[:8] != day or not "0900" <= tm[8:12] < hhmm:
            continue
        try:
            px = abs(int(b.get("cur_prc")))
        except (TypeError, ValueError):
            continue
        if best is None or tm > best[0]:
            best = (tm, px)
    if best is None or best[1] == 0:
        return None
    return best[1]


class CloseApi:
    """chase_engine.cancel_confirmed 용 어댑터 — cancel·unfilled 만 쓴다."""

    def __init__(self, io, day: str):
        self._io, self._day = io, day

    def unfilled(self, side: str):
        return self._io.unfilled(side)

    def cancel(self, no: str, t: str) -> bool:
        return self._io.cancel(no, t)


def ords(row: dict, col: str | None = None) -> list[str]:
    """col 없으면 sell_ord + sell_ord2 전부 (보유·체결 합계·종가 청산용)."""
    cols = (col,) if col else ("sell_ord", "sell_ord2")
    return [o for c in cols for o in (row.get(c) or "").split(",") if o]


def sold(row: dict, sell_fills: dict) -> tuple[int, float]:
    q = v = 0
    for o in ords(row):
        f = sell_fills.get(normalize_order_no(o))
        if f:
            q, v = q + f["qty"], v + f["qty"] * f["price"]
    return q, (v / q if q else None)


def buy_fill(row, fills) -> tuple[int, float | None]:
    """ord1(쉼표 목록 가능) 매수 체결 합계 → (수량, 가중평균가). 없으면 (0, None)."""
    q = 0
    v = 0.0
    for o in ords(row, "ord1"):
        f = (fills or {}).get(normalize_order_no(o))
        if f:
            n = f.get("qty") or 0
            q += n
            v += n * (f.get("price") or 0)
    if q <= 0:
        return (0, None)
    return (q, v / q if v else None)


def _both(io, name: str):
    """(buy, sell) 한 번 조회 — io.<name>_both 있으면 그 결과, 없으면 따로 조회."""
    both = getattr(io, f"{name}_both", None)  # 재생·테스트용 가짜 io 는 _both 가 없을 수 있음
    if callable(both):
        return both()
    return getattr(io, name)("buy"), getattr(io, name)("sell")


def _record_safe(fn):
    """기록용 계산 데코레이터 — 안에서 뭐가 터져도 삼키고 매매 계속. 삼킨 건 첫 1회만 화면에."""
    def wrap(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:
            if not self._record_warned:
                self._record_warned = True
                try:
                    print(f"{self._tag} 기록 계산 실패(앞으로 조용히 버림): {exc!r}", flush=True)
                except Exception:
                    pass
            return None
    wrap.__name__ = fn.__name__
    wrap.__doc__ = fn.__doc__
    return wrap


def _step_ticker(name) -> str | None:
    """단계 이름 끝 종목 — "매수 주문 0039P0" → "0039P0". 6자리 대문자 영숫자+숫자 1개 이상. 없으면 None."""
    try:
        tok = str(name).split()[-1]
    except Exception:
        return None
    if (len(tok) == 6 and tok.isascii() and tok.isalnum()
            and tok.upper() == tok and any(c.isdigit() for c in tok)):
        return tok
    return None


class Engine:
    """감시·주문·청산 본체. 시각은 clock, broker·원장은 io 로 주입 (테스트는 가짜로).

    cands: dict 목록. 키 ticker·name·src·limit·qty·close_D·open·amt + 전략이 붙인 아무 키.
      src 는 policies 키여야 한다. 선택 키 fallback(dict: 바꿀 키들) — 첫 매수 시도에서
      pre_buy False·max_orders 상한이면 후보를 바꿔 계속 감시 (같은 바퀴엔 안 삼).
    run() 이 구독→루프→정리→요약, step(now) 이 한 바퀴 (매수·체결·자리·익절·정리).
    """

    def __init__(self, E: str, url: str, cands: list[dict], policies: dict[str, SrcPolicy],
                 io, clock, *, max_slots: int, finish_at: str,
                 tp_price: Callable[[float, float, float], int] | None = None,
                 label: dict | None = None, tag: str = "[watch]", stage: str = "watch",
                 alert_stage: str | None = None, slot: int | None = None,
                 ncand: int = 0, notify=None, day_budget: int | None = None,
                 state: WatchState | None = None,
                 late: LateOpens | None = None,
                 extra_feeds: list[Callable] | None = None,
                 events=None, fast: bool = False, bg=None):
        if tp_price is None and any(p.tp_mult is not None for p in policies.values()):
            raise ValueError("tp_mult 정책을 쓰려면 tp_price(fp, close_D, mult) 호출 가능 객체가 필요")
        for s, p in policies.items():
            if p.rest_s is not None:
                if not p.ioc:
                    raise ValueError(f"{s} rest_s 는 ioc=True 에서만")
                if p.rest_s <= 0:
                    raise ValueError(f"{s} rest_s 는 0 보다 커야 함")
        self.E, self.url = E, url
        self._io, self._clock = io, clock
        self._tag, self._stage = tag, stage
        self._alert_stage = stage if alert_stage is None else alert_stage
        self._notify = notify or _print_notify
        self._events = events  # None 이면 기록 안 함 (동작·출력 지금과 같음)
        self._at_step = "시작"  # 지금 하는 일 (예외 알림 위치용, events 없어도 유지)
        self.slot, self.ncand = slot, ncand
        self._policies = dict(policies)
        self._srcs = tuple(self._policies)
        self._own_srcs = {s for s, p in self._policies.items() if p.own_slots}
        self._shared_srcs = tuple(s for s in self._policies if s not in self._own_srcs)
        self._max_slots = max_slots
        self._tp = tp_price
        self._api = CloseApi(io, E)
        self._label = dict(label) if label else {}
        self.cands = {c["ticker"]: dict(c) for c in cands}
        unknown = sorted({c.get("src") for c in self.cands.values()} - set(self._policies),
                         key=str)
        if unknown:
            raise ValueError(f"policies 에 없는 src: {unknown}")
        for t, c in self.cands.items():
            fb = c.get("fallback")
            if (isinstance(fb, dict) and fb.get("src") is not None
                    and fb["src"] not in self._policies):
                raise ValueError(f"fallback src 미상: {t} → {fb['src']}")
        rows = {r.get("ticker"): r for r in io.day_rows() or []}
        for t, c in list(self.cands.items()):  # 재시작 — 원장이 fallback src 면 전환 상태로 복원
            fb = c.get("fallback")
            r = rows.get(t)
            if (isinstance(fb, dict) and fb and fb.get("src") is not None
                    and r is not None and r.get("ord1")
                    and r.get("src") == fb.get("src")):
                new = {**c, **fb}
                new.pop("fallback", None)
                self.cands[t] = new
        self.watching = set(self.cands)
        self._sent: dict[str, datetime] = {}  # 낸 매수 ord1(정규화) → 낸 시각. ub 갱신 사이 자리 셈·취소용
        self._sent_info: dict[str, tuple[str, str, str]] = {}  # 낸 매수 ord1(정규화) → (ticker, src, 원래 broker 주문번호)
        self._pending_cancel: dict[str, tuple[str, str]] = {}  # 미확인 매수 취소 재시도 대기 — 정규번호 → (원래번호, ticker)
        self._fresh = False  # 이번 바퀴 _refresh 가 broker 를 실제 조회했는지 (캐시 통과면 False)
        self._fill_recheck: dict[str, tuple[str, str]] = {}  # 체결 재확인 대기 — 정규번호 → (원래번호, ticker). 비어 있지 않으면 새 매수 금지
        self._tp_init = False  # 첫 _refresh 성공 때 tp_sold 초기화했는지
        self._src_n = {s: 0 for s in self._policies}  # src 별 낸 주문 수 (성공분)
        for r in io.day_rows() or []:  # 재시작해도 하루 상한 유지 — 시작 때 한 번만 원장에서 셈
            if r.get("src") in self._src_n and r.get("ord1"):
                self._src_n[r["src"]] += 1
        self._day_budget = day_budget
        self._ioc_srcs = {s for s, p in self._policies.items() if p.ioc}
        self._rest_srcs = {s for s, p in self._policies.items() if p.rest_s is not None}
        self._rest: dict[str, _RestOrder] = {}  # 종목 → 걸어두기 주문 (최대 1개)
        self._rest_init = False  # 첫 성공 조회 때 재시작 주문 심기 (1회)
        self._rest_warn: set[str] = set()  # 돈 부족 로그 보낸 종목 (1회)
        self._ioc_last: dict[str, datetime] = {}  # 종목 → 마지막 IOC 송신 시각
        self._ioc_inflight: dict[str, int] = {}  # 종목 → 아직 조회로 확인 안 된 마지막 송신 금액(qty×limit)
        self._ioc_startup: set[str] = set()  # 재시작 때 원장에 있던 IOC 종목 — 확정 조회 전 예산 지출 금지용
        self._last_fresh_at = None  # _refresh 가 broker 를 실제 조회해 성공한 시각
        probe = clock.now()
        for r in io.day_rows() or []:  # 재시작 덮어쓰기 방지 — 원장 IOC 행은 반복 경로로 (ord1 덧붙임)
            if r.get("src") in self._ioc_srcs and r.get("ord1") and r.get("ticker"):
                self._ioc_last[r["ticker"]] = probe
                self._ioc_startup.add(r["ticker"])
        self._start_dt = {s: _at(E, p.start, probe) for s, p in self._policies.items()}
        self._end_dt = {s: _at(E, p.end, probe) for s, p in self._policies.items()}
        self._cancel_dt = {s: _at(E, p.cancel_unfilled_at, probe)
                           for s, p in self._policies.items() if p.cancel_unfilled_at}
        self._cancelled: set[str] = set()
        self._cap_warned: set[str] = set()  # 주문 상한 축소 알림 보낸 종목 (종목별 1회)
        self._buy_fail_notified: set[tuple[str, str | None]] = set()  # (ticker, message) 매수 거부 알림 보낸 건 (1회)
        self._tp_srcs = {s for s, p in self._policies.items() if p.tp_mult is not None}
        self._close_dt = {s: _at(E, self._policies[s].close_at, probe)
                          for s in self._tp_srcs if self._policies[s].close_at}
        self._buy_end_dt = {}  # src 별 매수 마감 = min(end, cancel_unfilled_at, close_at)
        for s in self._policies:
            dts = [self._end_dt[s]]
            if s in self._cancel_dt:
                dts.append(self._cancel_dt[s])
            if s in self._close_dt:
                dts.append(self._close_dt[s])
            self._buy_end_dt[s] = min(dts)
        by_at: dict[str, list[str]] = {}
        for s in self._close_dt:
            by_at.setdefault(self._policies[s].close_at, []).append(s)
        self._close_groups = sorted(by_at.items())  # [(close_at, [src...])] 시각순. 같은 시각은 한 번에
        self._closed_srcs: set[str] = set()
        self._close_pending: dict[str, str] = {}  # 정리 ② 조회 실패 재시도 대기 — src → hhmm
        self._close_try_at = None  # 마지막 남은-정리 시도 시각
        self._close_hh = min((int(hms[:2]) for hms, _ in self._close_groups), default=None)
        self._finish_dt = _at(E, finish_at, probe)
        self._finish_hhmm = finish_at[:5]
        self._fast = fast
        self._bg = bg if fast else None
        self._bg_own = False
        if fast and self._bg is None:
            self._bg = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self._bg_own = True
        self._wake = threading.Event()
        self._hits: dict = {}
        self._last_hit: dict = {}
        self._below: set = set()
        self._wake_at: dict = {}
        self._job = None
        self._job_at = None
        self._job_gen = 0
        self._gen = 0
        if state is not None:
            self.state = state
        elif extra_feeds:
            self.state = MinuteState(clock)
        else:
            self.state = WatchState()
        if fast:
            self.state.on_px = self._on_px
        # 재시작하면 오늘 낸 주문 종목이 후보에 없을 수 있다. 늦은 후보는 cands 공유로 바로 반영.
        _ledger = {t: r for t, r in rows.items()
                   if r.get("src") in self._policies and r.get("ord1")}
        self.state.mine = collections.ChainMap(self.cands, _ledger)
        self._late = late
        self._extra_feeds = list(extra_feeds or [])
        self.slots_full = False
        self.finished_leftover = False
        self.done = False
        self.tp_sold: dict[str, int] = {}
        self.mkt_closed: set[str] = set()
        self.bf = self.sf = self.ub = self.us = self.trad = None
        self.last_fill_check = None
        self._refresh_fail_at = None  # 마지막 refresh 실패 시각 (다음 재시도까지 FILL_INTERVAL_S)
        self._refresh_fail_since = None  # 연속 실패 시작 시각 (finish 후 5분 실패 종료 판단)
        self._refresh_fail_warned = False  # finish 후 연속 실패 경고 발송 여부 (1회)
        self.stats: dict = {"ordered": [], "filled": set(), "tp_n": 0, "tp_tickers": set(),
                            "closed": [], "slots3": False, "errors": [], "leftover": [],
                            "fatal": None}
        if self._rest_srcs:
            self.stats["rest"] = []
        self._touched: set[str] = set()  # touch 기록한 종목
        self._skip_why: dict[str, str] = {}  # 종목 → 마지막 skip 이유
        self._fill_last: dict[str, int] = {}  # 종목 → 마지막 매수 체결 합
        self._qfail_streak = 0  # 체결 조회 연속 실패 수
        self._last_budget_left = None  # 마지막 남은 금액 (_budget_qty 가 갱신)
        self._last_used = self._last_filled = None  # 마지막 자리 수 (예외 snap 용)
        self._last_snap_at = None  # 마지막 snap 시각
        self._gap_start = None  # 수신 공백 시작 (이어짐 확인용)
        self._record_warned = False  # 기록 계산 실패 경고 보냈는지 (1회)

    @property
    def _need_fill_recheck(self) -> bool:
        """체결 재확인 대기 중인지. _fill_recheck 이 비어 있지 않으면 True (읽기 전용)."""
        return bool(self._fill_recheck)

    def _ev(self, ev: str, **fields) -> None:
        """사건 한 줄 — events 없거나 기록기가 예외를 던져도 매매 계속."""
        if self._events is None:
            return
        try:
            self._events.log(ev, **fields)
        except Exception:
            pass

    @contextmanager
    def _step(self, name: str):
        """_at_step 을 잠깐 바꾸기 — 안에서 예외가 나면 그 이름을 남기고,
        정상으로 끝나면 부르기 전 이름으로 되돌린다."""
        prev = self._at_step
        self._at_step = name
        try:
            yield
        except Exception:
            raise
        else:
            self._at_step = prev

    def _flush_events(self) -> None:
        """기록기 비우기 — events 없거나 flush 없어도(가짜 기록기) 그냥 지나간다."""
        try:
            flush = getattr(self._events, "flush", None)
        except Exception:
            return
        if not callable(flush):
            return
        try:
            flush()
        except Exception:
            pass

    def _timed(self, fn, *a, **k):
        """broker 호출 1건 시간 재기 → (결과, ms). 호출 자체는 그대로 1번."""
        t0 = time.monotonic()
        return fn(*a, **k), (time.monotonic() - t0) * 1000.0

    @_record_safe
    def _note_touch(self, t: str, src: str, px: int, limit: int, frm: str) -> None:
        """지정가에 처음 닿음 — 종목당 1회."""
        if self._events is None or t in self._touched:
            return
        self._touched.add(t)
        self._ev("touch", t=t, src=src, px=px, limit=limit, **{"from": frm})

    @_record_safe
    def _note_skip(self, t: str, why: str, used: int) -> None:
        """닿았는데 안 냄 — 같은 종목·같은 이유는 이유가 바뀔 때만."""
        if self._events is None or self._skip_why.get(t) == why:
            return
        self._skip_why[t] = why
        self._ev("skip", t=t, why=why, used=used, budget_left=self._last_budget_left)

    @_record_safe
    def _note_fills(self, rows) -> None:
        """매수 체결 합이 늘어난 종목 — 기준은 원장 fq1 (재시작 오기록 없음). 조회 없음."""
        if self._events is None:
            return
        for r in rows or []:
            if not r.get("ord1"):
                continue
            t = r.get("ticker")
            if not t:
                continue
            fq, fp = buy_fill(r, self.bf)
            prev = self._fill_last.get(t)
            if prev is None:
                prev = r.get("fq1") or 0
            if fq > prev:
                self._ev("fill", t=t, qty=fq - prev, total=fq, px=fp)
            self._fill_last[t] = fq

    @_record_safe
    def _maybe_gap(self, now: datetime) -> None:
        """가격 수신 끊김→이어짐 — 기존 gap_before 판정만 이용."""
        if self._events is None:
            return
        gb = getattr(self.state, "gap_before", None)
        if gb is None:
            return
        try:
            g = gb(now)
        except Exception:
            return
        if g and self._gap_start is None:
            self._gap_start = now
        elif not g and self._gap_start is not None:
            self._ev("gap", **{"from": f"{self._gap_start:%H:%M:%S}", "to": f"{now:%H:%M:%S}"})
            self._gap_start = None

    def _snap_live(self, now: datetime):
        """걸린 주문 목록 + 마지막 신선 조회 경과초. 조회 없음."""
        live = []
        for t, st in self._rest.items():
            fq = ((self.bf or {}).get(st.nno) or {}).get("qty") or 0
            live.append({"t": t, "limit": st.limit, "left": max(0, st.qty - fq),
                         "age_s": round((now - st.sent_at).total_seconds(), 1)})
        fresh = (round((now - self._last_fresh_at).total_seconds(), 1)
                 if self._last_fresh_at is not None else None)
        return live, fresh

    @_record_safe
    def _emit_snap(self, now, rows, used, filled) -> None:
        """그때 돈·자리·걸린 주문 한 줄. 조회 없음."""
        if self._events is None:
            return
        live, fresh = self._snap_live(now)
        self._ev("snap", used=used, filled=filled, budget_left=self._ev_budget_left(rows),
                 live=live, pending_cancel=len(self._pending_cancel),
                 watching=len(self.watching), fresh_age_s=fresh)

    @_record_safe
    def _maybe_snap(self, now, rows, used, filled) -> None:
        """매수 시간대에 10초마다 snap."""
        if self._events is None:
            return
        if not any(self._start_dt[s] <= now < self._buy_end_dt[s] for s in self._policies):
            return
        if self._last_snap_at is not None and (now - self._last_snap_at).total_seconds() < 10:
            return
        self._last_snap_at = now
        self._emit_snap(now, rows, used, filled)

    @_record_safe
    def _maybe_slow(self, t0: float, parts: dict) -> None:
        """바퀴 하나가 2초 넘게 걸리면 slow. parts 는 일별 ms."""
        if self._events is None:
            return
        total = (time.monotonic() - t0) * 1000.0
        if total <= 2000.0:
            return
        parts = {k: round(v, 1) for k, v in parts.items()}
        parts["기타"] = round(max(0.0, total - sum(parts.values())), 1)
        self._ev("slow", ms=round(total, 1), at=max(parts, key=parts.get), parts=parts)

    @_record_safe
    def _stats_summary(self) -> dict:
        """stats 요약 — 개수 위주."""
        s = self.stats
        return {"ordered": len(s["ordered"]), "filled": len(s["filled"]), "tp_n": s["tp_n"],
                "closed": len(s["closed"]), "errors": list(s["errors"]),
                "leftover": list(s["leftover"])}

    @_record_safe
    def _note_fatal(self, exc: Exception, where: str) -> None:
        """예외 중단 기록 — snap·trace·error. 뭐가 터져도 뒤의 취소에 영향 없다."""
        self._emit_snap(self._clock.now(), None, self._last_used, self._last_filled)
        trace = traceback.format_exc().strip().splitlines()[-5:]
        self._ev("error", at=where, msg=f"예외로 중단: {exc!r}", t=_step_ticker(where), trace=trace)

    def _run_feed(self, feed, stop) -> None:
        """두 번째 가격 스레드 — 안에서 죽어도 엔진에 영향 없다."""
        try:
            feed(self.state, stop, self._clock)
        except Exception:
            traceback.print_exc()

    def run(self) -> dict:
        """구독 → SSE·추가 피드 스레드 → 루프 → 해제 → 요약 알림. 반환 = stats."""
        stop = threading.Event()
        ths: list[threading.Thread] = []
        try:
            self._at_step = "시작"
            pols = {s: {"start": p.start, "end": p.end, "rest_s": p.rest_s,
                        "max_orders": p.max_orders} for s, p in self._policies.items()}
            self._ev("start", day=self.E, cands=len(self.cands), srcs=sorted(self._policies),
                     budget=self._day_budget, max_slots=self._max_slots, policies=pols)
            for t, c in self.cands.items():
                self._ev("cand", t=t, src=c.get("src"), limit=c.get("limit"), qty=c.get("qty"))
            if self.cands:
                self._io.subscribe(sorted(self.cands))
                print(f"{self._tag} {self.E} 감시 시작 {len(self.cands)}종목"
                      + (f" (slot {self.slot:,})" if self.slot is not None else ""), flush=True)
                self._warn_start_order_cap()
            else:
                print(f"{self._tag} {self.E} 감시 종목 없음 — 구독 생략", flush=True)
            if self._late is not None:
                self._late.start()
            th = threading.Thread(target=sse_loop, daemon=True,
                                  args=(self.url, self.state, stop, self._clock),
                                  kwargs={"tag": self._tag})
            th.start()
            ths.append(th)
            for feed in self._extra_feeds:
                fth = threading.Thread(target=self._run_feed, daemon=True,
                                       args=(feed, stop))
                fth.start()
                ths.append(fth)
            while not self.done:
                if self._fast:
                    self._wake.clear()
                self.step(self._clock.now())
                if not self.done:
                    if self._fast and callable(getattr(self._clock, "wait", None)):
                        self._clock.wait(self._wake, STEP_S)
                    else:
                        self._clock.sleep(STEP_S)
        except Exception as exc:
            traceback.print_exc()
            where = self._at_step
            self._note_fatal(exc, where)
            self.watching.clear()
            self._closed_srcs.update(self._close_dt)
            close_attempted = False
            try:
                for t, st in list(self._rest.items()):
                    if st.cancel_at is not None:
                        continue
                    fq = ((self.bf or {}).get(st.nno) or {}).get("qty") or 0
                    if fq >= st.qty:
                        continue
                    try:
                        self._at_step = f"걸어두기 취소 {t}"
                        ok, ms = self._timed(chase_engine.cancel_confirmed, self._api, st.orig, t, side="buy")
                        self._ev("cancel", t=t, no=st.orig, ok=ok, ms=ms, why="예외")
                        print(f"{self._tag} 예외 매수취소 {t} → {'확인' if ok else '미확인'}", flush=True)
                        if ok:
                            self._buy_cancel_ok(st.orig, t)
                    except Exception as exc3:
                        print(f"{self._tag} 예외 매수취소 {t} 실패: {exc3!r}", flush=True)
                refreshed = False
                for i in range(3):
                    if i:
                        sleep_fn = getattr(self._clock, "sleep", None) or time.sleep
                        sleep_fn(1.0)
                    # 마지막 정리 시도이므로 실패 간격 제한을 무시하고 매번 실제 조회
                    if self._refresh(self._clock.now(), force=True):
                        refreshed = True
                        break
                if refreshed:
                    hhmm = self._close_hhmm()
                    ok = self._close_srcs(set(self._close_dt), self._io.day_rows(), hhmm)
                    if not ok:
                        for s in self._close_dt:
                            self._close_pending[s] = hhmm
                    close_attempted = ok
            except Exception as exc2:
                print(f"{self._tag} 예외 정리 중 추가 예외: {exc2!r}", flush=True)
                self._ev("error", at=self._at_step, msg=f"예외 정리 중 추가 예외: {exc2!r}",
                         t=_step_ticker(self._at_step), trace=None)
            self.stats["fatal"] = repr(exc)
            self.stats["errors"].append(f"예외로 중단: {exc!r} (위치: {where})")
            if self._close_dt:
                tail = (f"{self._close_phrase()} 시도함" if close_attempted
                        else f"{self._close_phrase()} 못 함 — 수동 확인 필요")
                tail = f"신규 매수 중단, {tail}"
            else:
                tail = "신규 매수 중단"
            body = f"{self._tag} {self.E}\n예외로 중단: {exc!r} (위치: {where})\n{tail}"
            rest_left = sorted(t for t, st in self._rest.items() if st.cancel_at is None)
            if rest_left:
                body += f"\n걸어두기 취소 미확인: {','.join(rest_left)}"
            print(body, flush=True)
            self._notify(headline(HEADLINE_FAIL, "데이트레이딩", self._alert_stage,
                                  "예외로 중단", body=body))
            self._ev("end", done="예외", stats=self._stats_summary())
            self._flush_events()
            return self.stats
        finally:
            if self._late is not None:
                self._late.stop()
            stop.set()
            for th in ths:
                th.join(timeout=5)
            try:
                self._io.unsubscribe_all()
            except Exception as exc:
                print(f"{self._tag} 0B 해제 실패: {exc!r}", flush=True)
            if self._bg_own:
                self._bg.shutdown(wait=False)
        self._summarize()
        done = "조회 실패 종료" if self._refresh_fail_warned else "완료"
        self._ev("end", done=done, stats=self._stats_summary())
        self._flush_events()
        return self.stats

    def _warn_start_order_cap(self) -> None:
        """감시 시작 1회 검사 — 종목당 금액이 주문 1건 상한 넘는 종목 있으면 ⚠ 1회."""
        cap = max_order_amount()
        over = [(t, c["qty"] * c["limit"]) for t, c in self.cands.items()
                if c["qty"] * c["limit"] > cap]
        if not over:
            return
        over.sort(key=lambda kv: -kv[1])
        codes = ", ".join(t for t, _ in over[:5])
        body = (f"최대 종목당 금액 {over[0][1]:,}원 > 주문 1건 상한 {cap:,}원 — 상한까지만 삼\n"
                f"해당 {len(over)}종목: {codes}")
        self._notify(headline(HEADLINE_WARN, "데이트레이딩", self._stage,
                              "종목당 금액 > 주문 1건 상한 — 상한까지만 삼",
                              body=body))

    def step(self, now: datetime) -> None:
        """한 바퀴: 체결 조회 → 자리 → 매수 → 미체결 취소 → 익절 추적 → 정리 → 매도 추적 → 잔량 → 종료."""
        if self.done:
            return
        t0 = time.monotonic()
        parts: dict[str, float] = {}
        if self._late is not None:
            self._at_step = "늦은 후보"
            for c in self._late.drain():
                t = c["ticker"]
                if t in self.cands:
                    continue
                src = c.get("src")
                if src not in self._policies:
                    print(f"{self._tag} {t} 늦은 후보 src 미상({src}) — 무시", flush=True)
                    continue
                self.cands[t] = c
                fb = c.get("fallback")
                if (isinstance(fb, dict) and fb.get("src") is not None
                        and fb["src"] not in self._policies):
                    raise ValueError(f"fallback src 미상: {t} → {fb['src']}")
                if isinstance(fb, dict) and fb and fb.get("src") is not None:
                    for r in self._io.day_rows() or []:  # 늦은 후보도 원장이 fallback src 면 전환 상태로
                        if (r.get("ticker") == t and r.get("ord1")
                                and r.get("src") == fb.get("src")):
                            new = {**c, **fb}
                            new.pop("fallback", None)
                            self.cands[t] = new
                            c = new
                            src = new.get("src")
                            break
                self._ev("cand", t=t, src=c.get("src"), limit=c.get("limit"), qty=c.get("qty"))
                if (now < self._buy_end_dt[src] and src not in self._closed_srcs
                        and (not self.slots_full or src in self._own_srcs)):
                    self.watching.add(t)
        for t in list(self._ioc_inflight):  # 확정 전 inflight 2초 지남 → poke 로 확정 조회 앞당김
            last = self._ioc_last.get(t)
            if (last is not None and now >= last + timedelta(seconds=IOC_SETTLE_S)
                    and not self._ioc_settled(t)
                    and not self._query_covers(last + timedelta(seconds=IOC_SETTLE_S))):
                self.state.set_poke()
                break
        if self._rest_srcs:
            self._rest_poke(now)
        ok_ref, parts["체결 조회"] = self._timed(self._refresh, now)
        if not ok_ref:
            if self._rest_srcs:
                self._rest_cancels(now)
            if self._close_pending:
                self._retry_pending_close(now)
            self._maybe_slow(t0, parts)
            return
        if self._fresh:
            self._retry_cancels()
        self._at_step = "원장 읽기"
        rows = self._io.day_rows()
        self._at_step = "자리 계산"
        ub_eff = dict(self.ub or {})
        for no in self._sent:
            ub_eff.setdefault(no, {"ticker": "", "oso_qty": 0})
        for st in self._rest.values():
            ub_eff.setdefault(st.nno, {"ticker": "", "oso_qty": 0})
        filled = slots_filled(rows, self.bf, self._shared_srcs)
        used = slots_used(rows, self.bf, ub_eff, self._shared_srcs)
        if filled >= self._max_slots and not self.slots_full:
            self._on_slots_full(rows)
        self._last_used, self._last_filled = used, filled
        self._note_fills(rows)
        self._maybe_gap(now)
        self._maybe_snap(now, rows, used, filled)
        if self._rest_srcs:
            self._rest_cancels(now)
        if self.watching and not self._fill_recheck and (
                used < self._max_slots or any(
                    (self.cands.get(t) or {}).get("src") in self._own_srcs
                    for t in self.watching)):
            self._at_step = "매수"
            _, parts["매수"] = self._timed(self._try_buys, now, used)  # 체결 재확인 끝날 때까지 새 매수 금지
        self._at_step = "미체결 취소"
        for src in sorted(s for s, dt in self._cancel_dt.items()
                          if now >= dt and s not in self._cancelled):
            self._cancelled.add(src)
            self._cancel_src(src, rows)
        _, parts["익절 추적"] = self._timed(self._track_tp, rows, now)
        for hms, srcs in self._close_groups:
            if now < self._close_dt[srcs[0]] or all(s in self._closed_srcs for s in srcs):
                continue
            for t in [t for t in self.watching
                      if (self.cands.get(t) or {}).get("src") in srcs]:
                self.watching.discard(t)
            self._closed_srcs.update(srcs)
            ok_c, m_c = self._timed(self._close_srcs, set(srcs), rows, hms[:5])
            parts["정리"] = parts.get("정리", 0.0) + m_c
            if not ok_c:
                for s in srcs:
                    self._close_pending[s] = hms[:5]
                self._close_try_at = now
            rows = self._io.day_rows()
            self._note_fills(rows)
        if self._close_pending and (self._fresh or self._close_try_at is None or (now - self._close_try_at).total_seconds() >= CLOSE_RETRY_S):
            _, m_r = self._timed(self._retry_pending_close, now)
            parts["정리"] = parts.get("정리", 0.0) + m_r
            rows = self._io.day_rows()
            self._note_fills(rows)
        _, parts["매도 추적"] = self._timed(self._track_sells, rows)
        if now >= self._finish_dt and not self.finished_leftover:
            self._at_step = "잔량 확인"
            self.finished_leftover = True
            self._finish_leftover()
        if (now >= self._finish_dt and not self._pending_cancel
                and not self._fill_recheck and not self._close_pending
                and not self._rest):
            late = {(self.cands.get(t) or {}).get("src") for t in self.watching}
            late = {s for s in late if s in self._end_dt and self._end_dt[s] > self._finish_dt}
            if not late or all(now >= self._end_dt[s] for s in late):
                if self.finished_leftover:
                    self._finish_leftover()
                self.done = True
        self._maybe_slow(t0, parts)

    def _retry_pending_close(self, now: datetime) -> None:
        if not (self._close_pending and (self._fresh or self._close_try_at is None or (now - self._close_try_at).total_seconds() >= CLOSE_RETRY_S)):
            return
        self._at_step = "정리"
        self._close_try_at = now
        rows = self._io.day_rows()
        by_hhmm: dict[str, set[str]] = {}
        for s, hh in list(self._close_pending.items()):
            by_hhmm.setdefault(hh, set()).add(s)
        for hh, grp in by_hhmm.items():
            if self._close_srcs(set(grp), rows, hh):
                for s in grp:
                    self._close_pending.pop(s, None)
            rows = self._io.day_rows()

    def _query(self):
        """broker 조회 3건 — self 상태를 읽지도 쓰지도 않는다 (뒤에서 돌리기용)."""
        (ub, us), m1 = self._timed(_both, self._io, "unfilled")
        (bf, sf), m2 = self._timed(_both, self._io, "fills")
        trad, m3 = self._timed(self._io.tradable)
        return ub, us, bf, sf, trad, m1 + m2 + m3

    def _apply_query(self, now: datetime, res) -> bool:
        """조회 결과 반영 — 실패 처리·상태 반영 전부. now 는 조회를 시작한 시각."""
        ub, us, bf, sf, trad, ms = res
        if None in (bf, sf, ub, us, trad):
            self._qfail_streak += 1
            which = [n for n, v in (("unfilled_buy", ub), ("unfilled_sell", us), ("fills_buy", bf), ("fills_sell", sf), ("tradable", trad)) if v is None]
            self._ev("query_fail", which=which, ms=ms, streak=self._qfail_streak)
            self._refresh_fail_at = now
            if self._refresh_fail_since is None:
                self._refresh_fail_since = now
            if (not self._refresh_fail_warned and now >= self._finish_dt
                    and (now - max(self._finish_dt, self._refresh_fail_since)).total_seconds() >= REFRESH_FAIL_QUIT_S):
                self._refresh_fail_warned = True
                msg = f"{self._finish_hhmm} 이후 체결 조회 5분 연속 실패 — 종료"
                if self._rest:
                    msg += f" (걸어두기 {','.join(sorted(self._rest))})"
                self.stats["errors"].append(msg)
                body = f"{self._tag} {self.E}\n{msg}"
                print(body, flush=True)
                self._notify(headline(HEADLINE_WARN, "데이트레이딩", self._stage, msg, body=body))
                self.done = True
            return False
        self.bf, self.sf, self.ub, self.us, self.trad = bf, sf, ub, us, trad
        self.last_fill_check = now
        self._refresh_fail_at = None
        if self._qfail_streak:
            after = (now - self._refresh_fail_since).total_seconds() if self._refresh_fail_since is not None else 0.0
            self._ev("query_ok", after_s=after)
            self._qfail_streak = 0
        self._refresh_fail_since = None
        if not self._tp_init:
            self._tp_init = True
            self._init_tp_sold()
        if self._fill_recheck:
            for nno, (orig, t) in list(self._fill_recheck.items()):
                self._buy_cancel_ok(orig, t)
            self._fill_recheck.clear()
            if self.finished_leftover:
                self.finished_leftover = False  # 잔량 보고 갱신 — 같은 바퀴 끝에서 _finish_leftover 재실행
        self._fresh = True
        self._last_fresh_at = now
        if self._rest_srcs:
            self._rest_after_refresh(now)
        for t in [t for t in self._ioc_inflight if self._ioc_settled(t)]:
            del self._ioc_inflight[t]
        if self._ioc_srcs:
            for r in self._io.day_rows() or []:
                if r.get("src") not in self._ioc_srcs or not r.get("ord1"):
                    continue
                if r.get("src") not in self._tp_srcs:
                    continue
                t = r.get("ticker")
                if not t or t in self._ioc_inflight or r.get("st1") != "submitted":
                    continue
                if not self._ioc_settled(t):
                    continue
                fq, _ = buy_fill(r, self.bf)
                if fq == 0:
                    self._io.update(t, st1="cancelled")
        self._prune_sent(now)
        return True

    def _refresh(self, now: datetime, force: bool = False) -> bool:
        """poke(00 이벤트)거나 마지막 조회 후 일정 시간 지났으면 체결·미체결·잔고 조회.
        미체결 먼저·체결 나중 — 사이 체결은 양쪽에 잡혀 묶인 수량 많게(안전 쪽).
        하나라도 실패(None)면 False — 이번 바퀴는 건너뛴다.
        실패 후에도 다음 재시도까지 FILL_INTERVAL_S 간격 (poke 여도 지킴, force 면 무시).
        finish_at 이후 5분 연속 실패면 경고 1회 + done 으로 끝낸다."""
        self._fresh = False
        self._at_step = "체결 조회"
        if self._job is not None:
            if force:
                try:
                    self._job.result()
                except Exception:
                    pass
                self._job = None
            elif self._can_bg(now) and not self._job.done():
                return self.bf is not None  # 조회 중 — 직전 값으로 매수 계속
            else:
                job, at, gen = self._job, self._job_at, self._job_gen
                self._job = None
                res = job.result()  # 안 끝났으면 여기서 기다림. 조회 예외는 지금처럼 위로
                if gen == self._gen:
                    return self._apply_query(at, res)  # 기준 시각은 조회를 시작한 시각
                self.state.set_poke()  # 도중에 취소·정리가 있었음 — 버리고 바로 새로 조회
        poke = self.state.take_poke()
        if (not force and self._refresh_fail_at is not None
                and (now - self._refresh_fail_at).total_seconds() < FILL_INTERVAL_S):
            return False
        if (not force and not poke and self.last_fill_check is not None
                and (now - self.last_fill_check).total_seconds() < FILL_INTERVAL_S):
            return self.bf is not None
        if self._can_bg(now) and not force:
            self._job_at, self._job_gen = now, self._gen
            self._job = self._bg.submit(self._query)
            self._job.add_done_callback(lambda _f: self._wake.set())
            return self.bf is not None
        return self._apply_query(now, self._query())

    def _can_bg(self, now: datetime) -> bool:
        """뒤에서 조회해도 되는 때인지 — 첫 조회·정리·취소·마감은 동기."""
        if not self._fast or self.bf is None:
            return False
        if self._close_pending or self._fill_recheck:
            return False
        if not self.watching:
            return False
        if not any(self._start_dt[s] <= now < self._buy_end_dt[s]
                   for s in self._policies):
            return False
        for s, dt in self._cancel_dt.items():
            if now >= dt and s not in self._cancelled:
                return False
        for s, dt in self._close_dt.items():
            if now >= dt and s not in self._closed_srcs:
                return False
        return True

    def _query_covers(self, t0: datetime) -> bool:
        """t0 뒤에 시작한 조회가 돌고 있는지."""
        return self._job is not None and self._job_at >= t0

    def _rest_after_refresh(self, now: datetime) -> None:
        """신선한 조회 뒤 걸어두기 처리 — 첫 성공 때 재시작 주문 심기·끝난 주문 정리."""
        if not self._rest_init:
            self._rest_init = True
            for r in self._io.day_rows() or []:
                if r.get("src") not in self._rest_srcs:
                    continue
                t = r.get("ticker")
                ol = ords(r, "ord1")
                if not t or t in self._rest or not ol:
                    continue
                q1 = r.get("q1")
                if q1 is None or buy_fill(r, self.bf)[0] >= q1:
                    continue
                ub = self.ub or {}
                pick = next((o for o in reversed(ol)
                             if normalize_order_no(o) in ub), ol[-1])
                nno = normalize_order_no(pick)
                other = sum(((self.bf or {}).get(normalize_order_no(o)) or {}).get("qty") or 0
                            for o in ol if o != pick)
                limit = r.get("e1") or (self.cands.get(t) or {}).get("limit") or 0
                rs = self._policies[r["src"]].rest_s
                tot = ((self.bf or {}).get(nno) or {}).get("qty") or 0
                self._rest[t] = _RestOrder(nno, pick, r["src"], q1 - other, limit,
                                           now - timedelta(seconds=rs), immediate=tot)
        for t, st in list(self._rest.items()):
            tot = ((self.bf or {}).get(st.nno) or {}).get("qty") or 0
            if st.immediate is None and now >= st.sent_at + timedelta(seconds=IOC_SETTLE_S):
                st.immediate = tot
            base = st.cancel_at if st.cancel_at is not None else st.failed_at
            if tot >= st.qty or (base is not None
                                 and now >= base + timedelta(seconds=IOC_SETTLE_S)
                                 and st.nno not in (self.ub or {})):
                imm = st.immediate if st.immediate is not None else tot
                rq = max(0, tot - imm)
                miss = max(0, st.qty - tot)
                print(f"{self._tag} {t} 걸어두기 끝: 주문 {st.qty}주 · 바로 {imm}주 · 걸어서 {rq}주 · 못 산 {miss}주", flush=True)
                self._ev("rest_end", t=t, no=st.orig, limit=st.limit, qty=st.qty, now=imm, rest=rq, miss=miss)
                self.stats["rest"].append({"ticker": t, "qty": st.qty, "now": imm, "rest": rq, "miss": miss})
                del self._rest[t]
                self._forget_sent(st.nno)

    def _ioc_settled(self, t: str) -> bool:
        """IOC 확정 여부 — 송신 IOC_SETTLE_S 뒤 조회가 있어야 확정 (체결 반영 지연 대비)."""
        if t in self._rest:
            return False
        last = self._ioc_last.get(t)
        return (self._last_fresh_at is not None and last is not None
                and self._last_fresh_at >= last + timedelta(seconds=IOC_SETTLE_S))

    def _prune_sent(self, now: datetime) -> None:
        """_refresh 성공 직후 _sent 정리. ub에 있거나 bf 체결수량 > 0 이면 broker 조회가
        반영했으니 ub/bf로 세고 뺌. 넣은 지 일정 시간이 지나도 ub·bf 어디에도 없으면
        거부·취소된 주문으로 보고 뺌 (자리를 영원히 막지 않게)."""
        ub, bf = self.ub or {}, self.bf or {}
        rest_nos = {st.nno for st in self._rest.values()}
        for no, ts in list(self._sent.items()):
            info = self._sent_info.get(no)
            if no in rest_nos:
                continue  # 걸어두기 — 끝날 때까지 자리 유지
            if (info is not None and self._last_fresh_at is not None
                    and info[1] in self._ioc_srcs
                    and self._last_fresh_at >= ts + timedelta(seconds=IOC_SETTLE_S)):
                self._forget_sent(no)  # IOC 는 송신 2초 뒤 조회면 확정 — 0체결이 60초 자리 막지 않게
                continue
            if no in ub or ((bf.get(no) or {}).get("qty") or 0) > 0:
                self._forget_sent(no)
            elif no not in bf and (now - ts).total_seconds() >= SENT_TTL_S:
                self._forget_sent(no)

    def _forget_sent(self, nno: str) -> None:
        """_sent·_sent_info 함께 지우기."""
        self._sent.pop(nno, None)
        self._sent_info.pop(nno, None)

    def _err(self, msg: str, t: str | None = None) -> None:
        """오류 1줄 — 출력 + stats errors + error 사건."""
        print(f"{self._tag} {msg}", flush=True)
        self.stats["errors"].append(msg)
        self._ev("error", at=self._at_step, msg=msg, t=t, trace=None)

    def _buy_failed(self, t: str, res: dict) -> None:
        """매수 실패 — 오류 기록 + 같은 종목·같은 message 면 첫 1회만 ❌ 즉시 알림."""
        self._err(f"{t} 매수 실패: {res.get('status')} {res.get('message')}", t=t)
        key = (t, res.get("message"))
        if key in self._buy_fail_notified:
            return
        self._buy_fail_notified.add(key)
        self._notify(headline(HEADLINE_FAIL, "데이트레이딩", self._stage,
                              f"{t} 매수 거부",
                              body=f"{res.get('status')} {res.get('message')}"))

    def _init_tp_sold(self) -> None:
        """재시작 뒤 익절 이중 주문 방지 — 첫 _refresh 성공 때 한 번, tp src 행마다
        tp_sold[t] 가 없으면 이미 묶인 수량(매도 체결 + 미체결 매도 oso)으로 초기화."""
        for r in self._io.day_rows() or []:
            if r.get("src") not in self._tp_srcs:
                continue
            t = r.get("ticker")
            if not t or t in self.tp_sold:
                continue
            bound, _ = sold(r, self.sf or {})
            for o in ords(r):
                u = (self.us or {}).get(normalize_order_no(o))
                if u:
                    bound += u.get("oso_qty") or 0
            self.tp_sold[t] = bound

    def _close_hhmm(self) -> str:
        """가장 이른 정리 시각 "HH:MM". 정리 없음이면 빈 값."""
        return self._close_groups[0][0][:5] if self._close_groups else ""

    def _close_phrase(self) -> str:
        """정리 문구 (가장 이른 정리 시각 + " 정리"). 정리 없음이면 "정리"."""
        return f"{self._close_hh}시 정리" if self._close_hh is not None else "정리"

    def _after_phrase(self, src: str) -> str:
        """정리 지난 뒤 시장가 문구 (그 src 정리 시각 + "후"). 정리 시각 없으면 "정리후"."""
        hms = self._policies[src].close_at
        return f"{int(hms[:2])}시후" if hms else "정리후"

    def _sent_targets(self, srcs: set[str]) -> list[tuple[str, str, str]]:
        # cancel_confirmed 는 cancel 요청 성공 + 미체결 목록에 없으면 확인으로 보므로 아직 목록에 안 뜬 주문도 처리된다
        # 번호는 원래 broker 주문번호(0 채움 그대로) — broker 취소 호출용. 중복 제거는 호출자가 정규화해서 한다
        out = []
        for nno in self._sent:
            info = self._sent_info.get(nno)
            if info is None:
                continue
            t, s, orig = info
            if s in srcs:
                out.append((orig, t, s))
        return out

    def _buy_cancel_ok(self, no: str, t: str) -> None:
        """매수 취소 확인 공통 처리 — _sent 정리 + 체결 0 이면 st1 cancelled.
        원장 행이 있으면 ord1 합산 체결 기준, 행이 없으면 취소된 번호 하나 기준."""
        self._gen += 1
        nno = normalize_order_no(no)
        self._forget_sent(nno)
        st = self._rest.get(t)
        if st is not None and st.nno == nno:
            if st.cancel_at is None:
                st.cancel_at = self._clock.now()
            if self.ub is not None:
                self.ub.pop(nno, None)
        for r in self._io.day_rows() or []:
            if r.get("ticker") == t:
                if buy_fill(r, self.bf)[0] == 0:
                    self._io.update(t, st1="cancelled")
                return
        if ((self.bf.get(nno) or {}).get("qty") or 0) == 0:
            self._io.update(t, st1="cancelled")

    def _buy_cancel_fail(self, no: str, t: str) -> None:
        """매수 취소 미확인 — 재시도 대기 등록. stats errors 는 처음 한 번만."""
        nno = normalize_order_no(no)
        for st in self._rest.values():
            if st.nno == nno and st.failed_at is None:
                st.failed_at = self._clock.now()
        if nno not in self._pending_cancel:
            self._pending_cancel[nno] = (no, t)
            self.stats["errors"].append(f"{t} 매수 취소 미확인 — 다음 바퀴 재시도")

    def _cancel_buys(self, srcs: set[str], rows: list[dict], what: str, why: str) -> None:
        """srcs 미체결 매수 취소 — rows 해당 행 + _sent 주문, 정규번호로 중복 제거."""
        targets: list[tuple[str, str]] = []
        seen: set[str] = set()
        for r in rows or []:
            if r.get("src") not in srcs or not r.get("ord1"):
                continue
            for no in ords(r, "ord1"):
                nno = normalize_order_no(no)
                if nno not in (self.ub or {}) or nno in seen:
                    continue
                seen.add(nno)
                targets.append((no, r["ticker"]))
        for no, t, src in self._sent_targets(srcs):
            nno = normalize_order_no(no)
            if nno not in seen:
                seen.add(nno)
                targets.append((no, t))
        for no, t in targets:
            with self._step(f"매수 취소 {t}"):
                ok, ms = self._timed(chase_engine.cancel_confirmed, self._api, no, t, side="buy")
                self._ev("cancel", t=t, no=no, ok=ok, ms=ms, why=why)
                print(f"{self._tag} {what} {t} → {'확인' if ok else '미확인'}", flush=True)
                if ok:
                    self._buy_cancel_ok(no, t)
                else:
                    self._buy_cancel_fail(no, t)

    def _market_sell(self, r: dict, t: str, q: int, label: str, phrase: str) -> bool:
        """시장가 정리 매도 — 성공이면 tp_sold·mkt_closed·원장 갱신, 실패면 오류 기록."""
        with self._step(f"정리 {t}"):
            self._gen += 1
            mno, ms = self._timed(self._io.sell, t, q, None)
            self._ev("sell", t=t, qty=q, px=None, ms=ms, no=mno or None, ok=bool(mno), why="정리")
            if mno:
                self.tp_sold[t] = self.tp_sold.get(t, 0) + q
                self.mkt_closed.add(t)
                self._io.update(t, sell_ord=",".join(ords(r, "sell_ord") + [mno]),
                                sell_status="close_ordered", reason="close")
                print(f"{self._tag} [{label}] {phrase} {t} {q}주 → {mno}", flush=True)
                return True
            self._err(f"{t} {phrase} 실패 {q}주", t=t)
            return False

    def _retry_cancels(self) -> None:
        """_pending_cancel 재시도. ub·_sent 둘 다 없으면 끝난 걸로 보고 제거."""
        if not self._pending_cancel:
            return
        for nno, (orig, t) in list(self._pending_cancel.items()):
            if nno not in (self.ub or {}) and nno not in self._sent:
                del self._pending_cancel[nno]
                continue
            with self._step(f"매수 취소 {t}"):
                ok, ms = self._timed(chase_engine.cancel_confirmed, self._api, orig, t, side="buy")
                self._ev("cancel", t=t, no=orig, ok=ok, ms=ms, why="재시도")
                print(f"{self._tag} 매수취소 재시도 {t} → {'확인' if ok else '미확인'}",
                      flush=True)
                if ok:
                    self._gen += 1
                    del self._pending_cancel[nno]
                    bf_fresh = self._io.fills("buy")
                    if bf_fresh is None:
                        self._fill_recheck[nno] = (orig, t)
                    else:
                        self.bf = bf_fresh
                        self._buy_cancel_ok(orig, t)

    def _rest_note_budget(self, t: str, want: int, q: int) -> None:
        """돈 부족 1회 알림 — 재시작 확정 대기 탓이면 찍지 않는다."""
        if not self._rest_srcs or self._day_budget is None or self._ioc_startup:
            return
        if q < want and t not in self._rest_warn:
            self._rest_warn.add(t)
            print(f"{self._tag} {t} 돈 부족: 원하던 {want}주 → {q}주", flush=True)

    def _rest_poke(self, now: datetime) -> None:
        """걸어두기 확정 조회 앞당김 — 바로 체결 읽기·취소 뒤 판단·재시작 확정."""
        for t, st in list(self._rest.items()):
            if st.cancel_at is None:
                if st.immediate is not None:
                    continue
                base = st.sent_at
                if (now >= base + timedelta(seconds=IOC_SETTLE_S)
                        and (self._last_fresh_at is None
                             or self._last_fresh_at < base + timedelta(seconds=IOC_SETTLE_S))
                        and not self._query_covers(base + timedelta(seconds=IOC_SETTLE_S))):
                    self.state.set_poke()
                    return
            else:
                base = st.cancel_at
                if (now >= base + timedelta(seconds=IOC_SETTLE_S)
                        and (self._last_fresh_at is None
                             or self._last_fresh_at < base + timedelta(seconds=IOC_SETTLE_S))
                        and not self._query_covers(base + timedelta(seconds=IOC_SETTLE_S))):
                    if st.poke_at is None or (now - st.poke_at).total_seconds() >= 2:
                        st.poke_at = now
                        self.state.set_poke()
                        return
        for t in list(self._ioc_startup):
            if t in self._rest:
                continue
            if (self.cands.get(t) or {}).get("src") not in self._rest_srcs:
                continue
            last = self._ioc_last.get(t)
            if (last is not None and now >= last + timedelta(seconds=IOC_SETTLE_S)
                    and not self._ioc_settled(t)
                    and not self._query_covers(last + timedelta(seconds=IOC_SETTLE_S))):
                self.state.set_poke()
                return

    def _rest_cancels(self, now: datetime) -> None:
        """걸어두기 취소 — 산 지 rest_s 지났거나 매수 취소 시각 지남. 조회 실패 바퀴에도 돈다."""
        for t, st in list(self._rest.items()):
            if st.cancel_at is not None or st.nno in self._pending_cancel:
                continue
            rs = self._policies[st.src].rest_s
            if rs is None:
                continue
            rest_due = now >= st.sent_at + timedelta(seconds=rs)
            cdt = self._cancel_dt.get(st.src)
            cancel_due = cdt is not None and now >= cdt
            if not (rest_due or cancel_due):
                continue
            if (cancel_due and not rest_due and st.src not in self._cancelled
                    and self._refresh_fail_at is None):
                continue  # 조회 되는 바퀴 취소 시각분은 _cancel_src 가 처리 — 중복 취소 방지
            if st.last_try is not None and (now - st.last_try).total_seconds() < 1:
                continue
            fq = ((self.bf or {}).get(st.nno) or {}).get("qty") or 0
            if fq >= st.qty:
                continue
            with self._step(f"걸어두기 취소 {t}"):
                ok, ms = self._timed(chase_engine.cancel_confirmed, self._api, st.orig, t, side="buy")
                self._ev("cancel", t=t, no=st.orig, ok=ok, ms=ms, why="시간" if rest_due else "마감")
                if ok:
                    self._buy_cancel_ok(st.orig, t)
                else:
                    st.last_try = self._clock.now()
                    if st.failed_at is None:
                        st.failed_at = st.last_try
                        self.stats["errors"].append(f"{t} 매수 취소 미확인 — 다음 바퀴 재시도")
                    self.state.set_poke()

    def _on_slots_full(self, rows: list[dict]) -> None:
        """체결 자리 가득 참 (한 번만): 감시 중단 + cancel_on_full src 미체결 매수 취소.
        own_slots src 종목은 감시에 남기고 그 src 미체결 매수는 취소하지 않는다."""
        self.slots_full = True
        self.stats["slots3"] = True
        if self._own_srcs:
            self.watching = {t for t in self.watching
                             if (self.cands.get(t) or {}).get("src") in self._own_srcs}
        else:
            self.watching.clear()
        print(f"{self._tag} 자리 {self._max_slots} 도달 — 감시 중단·미체결 매수 취소", flush=True)
        full_srcs = {s for s, p in self._policies.items()
                     if p.cancel_on_full and s not in self._own_srcs}
        self._cancel_buys(full_srcs, rows, f"자리{self._max_slots} 취소", "자리참")

    def _spent_amount(self, rows) -> float:
        """쓴 금액 합 = IOC 행 체결금액 + 비 IOC 행 q1×e1 + 미확인 IOC 송신금액 + 걸어두기 잔량.
        _budget_qty 와 사건 기록이 같이 씀 (식 1벌). rows 필수 — 추가 조회 없음."""
        spent = 0
        for r in rows or []:
            if r.get("src") not in self._srcs:
                continue
            if r.get("src") in self._ioc_srcs:
                fq, fp = buy_fill(r, self.bf)
                if fq > 0 and fp:
                    spent += fq * fp
            elif r.get("st1") in ("submitted", "partial", "filled") and r.get("q1") and r.get("e1"):
                spent += r["q1"] * r["e1"]
        spent += sum(self._ioc_inflight.values())
        for st in self._rest.values():
            fq = ((self.bf or {}).get(st.nno) or {}).get("qty") or 0
            spent += max(0, st.qty - fq) * st.limit
        return spent

    def _budget_qty(self, c: dict, want: int) -> int:
        """하루 총액 상한 안에서 살 수량. day_budget None 이면 want 그대로.
        재시작 때 원장에 있던 IOC 행이 하나라도 확정 전이면 0 (확정 조회 전 새 지출 금지)."""
        if self._day_budget is None:
            self._last_budget_left = None
            return want
        if self._ioc_startup:
            self._ioc_startup = {t for t in self._ioc_startup if not self._ioc_settled(t)}
            if self._ioc_startup:
                self._last_budget_left = None
                return 0
        left = max(0, self._day_budget - self._spent_amount(self._io.day_rows() or []))
        self._last_budget_left = left
        return min(want, int(left // c["limit"]))

    def _ev_budget_left(self, rows) -> float | None:
        """사건용 남은 금액. rows 없으면 마지막 값 (추가 조회 없이)."""
        if rows is None:
            return self._last_budget_left
        if self._day_budget is None:
            return None
        return max(0, self._day_budget - self._spent_amount(rows))

    def _cap_order_qty(self, c: dict, q: int) -> int:
        """주문 1건 상한 안에서 살 수량. 줄었으면 그 종목 첫 1회만 알림."""
        limit = c["limit"]
        cap = max_order_amount()
        cap_q = cap // limit
        if q <= cap_q:
            return q
        t = c["ticker"]
        if t not in self._cap_warned:
            self._cap_warned.add(t)
            body = (f"{q:,}주 {q * limit:,}원 → {cap_q:,}주 {cap_q * limit:,}원 "
                    f"(MAX_ORDER_AMOUNT {cap:,})")
            print(f"{self._tag} {t} 주문 상한으로 줄임: {body}", flush=True)
            self._notify(headline(HEADLINE_WARN, "데이트레이딩", self._stage,
                                  f"{t} 주문 상한으로 줄임", body=body))
        return min(q, cap_q)

    def _apply_fallback(self, t: str, c: dict) -> bool:
        """첫 매수 시도 실패(pre_buy False·max_orders 상한) 때 후보 교체.
        fallback 있으면 {**c, **fallback}(fallback 키 제거)로 바꾸고 True.
        원장에 ord1 있는 종목은 안 바꿈(False) — fallback 없는 후보와 같은 처리.
        slots_full 뒤 공용 src 전환이면 감시에서 뺌."""
        fb = c.get("fallback")
        if not isinstance(fb, dict) or not fb:
            return False
        for r in self._io.day_rows() or []:
            if r.get("ticker") == t and r.get("ord1"):
                return False
        new = {**c, **fb}
        new.pop("fallback", None)
        self.cands[t] = new
        if self.slots_full and new.get("src") not in self._own_srcs:
            self.watching.discard(t)
        else:
            self.watching.add(t)
        return True

    def _record_ioc_send(self, t: str, src: str, order_no: str, qty: int,
                         limit: int, sent_at: datetime, is_rest: bool) -> None:
        """IOC 송신 기록 — 걸어두기면 주문 상태, 아니면 미확인 금액."""
        nno = normalize_order_no(order_no)
        self._sent[nno] = sent_at
        self._sent_info[nno] = (t, src, order_no)
        self._ioc_last[t] = sent_at
        if is_rest:
            self._rest[t] = _RestOrder(nno, order_no, src, qty, limit, sent_at)
        else:
            self._ioc_inflight[t] = qty * limit

    def _on_px(self, t: str, px: int, src: str, ok: bool, traded) -> None:
        """가격 알림 (가격 스레드에서 불림) — 주문·조회·원장 접근 금지."""
        c = self.cands.get(t)
        lim = c.get("limit") if c else None
        if lim is None:
            return
        key = (t, src)
        if px > lim:
            self._below.discard(key)
            return
        now = self._clock.now()
        new = key not in self._below
        if new:
            self._below.add(key)
            self._ev("hit", t=t, px=px, limit=lim, late=not ok,
                     traded=traded.strftime("%H:%M:%S") if traded is not None else None,
                     recv=self.state.recv_ts if src == "키움" else None,
                     **{"from": src})
        if not ok or t not in self.watching:
            return
        self._hits[t] = self._last_hit[t] = (px, src, now)
        prev = self._wake_at.get(t)
        if new or prev is None or (now - prev).total_seconds() >= HIT_WAKE_S:
            self._wake_at[t] = now
            self._wake.set()

    def _hit_fields(self, t: str) -> dict:
        """주문 직전 가격 알림 — fast·기록 있을 때만 hit_* 4개. 예외 없이."""
        try:
            if not self._fast:
                return {}
            h = self._last_hit.get(t)
            if h is None:
                return {}
            return {"hit_px": h[0], "hit_from": h[1],
                    "hit_at": h[2].strftime("%H:%M:%S.%f")[:-3],
                    "querying": self._job is not None}
        except Exception:
            return {}

    def _try_buys(self, now: datetime, used: int) -> None:
        """닿으면 매수. priority 순, 공용 src 는 used + 이번 바퀴 성공분 < max_slots 일 때만.
        own_slots src 는 공용 자리와 무관하게 자기 max_orders 로만 제한. 매수 마감
        (min(end, cancel_unfilled_at, close_at)) 지난 src·닿은 종목은 감시에서 뺌
        (자리·상한에 막힌 것만 유지). IOC 정책은 닿을 때마다 남은 수량을 IOC 로 반복 송신."""
        px = self.state.snapshot_px()
        srcs = self.state.snapshot_src()
        if self._fast:
            hits, self._hits = self._hits, {}
        else:
            hits = {}
        t0 = self._clock.now()
        k = 0
        rows_by_t: dict | None = None  # IOC 반복용 원장 캐시 (필요할 때만 조회)
        for t in sorted(self.watching,
                        key=lambda t: (self._policies[self.cands[t]["src"]].priority, t)):
            c = self.cands[t]
            src = c.get("src")
            pol = self._policies[src]
            own = pol.own_slots
            if now < self._start_dt[src]:
                continue
            if now >= self._buy_end_dt[src]:
                self.watching.discard(t)
                continue
            last = px.get(t)
            frm = srcs.get(t, "키움")
            if last is None or last > c["limit"]:
                h = hits.get(t)
                if h is None or h[0] > c["limit"] or (t0 - h[2]).total_seconds() > HIT_KEEP_S:
                    continue
                last, frm = h[0], h[1]  # 확인 사이에 닿았다 돌아간 가격
            self._note_touch(t, src, last, c["limit"], frm)
            if pol.ioc and t not in self._ioc_last:
                # IOC 첫 송신: 기존 순서 그대로, 감시만 유지 (discard 안 함)
                if not own and used + k >= self._max_slots:
                    self._note_skip(t, "자리", used + k)
                    continue
                if pol.max_orders is not None and self._src_n[src] >= pol.max_orders:
                    self._note_skip(t, "상한", used)
                    self._apply_fallback(t, c)
                    continue
                if pol.pre_buy is not None:
                    with self._step(f"매수 판정 {t}"):
                        ok, msg, is_err = pol.pre_buy(c, now)
                        self._ev("judge", t=t, ok=ok, msg=msg, err=is_err)
                        if not ok:
                            if msg is not None:
                                if is_err:
                                    self._err(msg)
                                else:
                                    print(f"{self._tag} {msg}", flush=True)
                            if not self._apply_fallback(t, c):
                                self.watching.discard(t)
                            continue
                if now + (self._clock.now() - t0) >= self._buy_end_dt[src]:
                    self._note_skip(t, "마감", used)
                    continue
                q = self._budget_qty(c, c["qty"])
                self._rest_note_budget(t, c["qty"], q)
                q = self._cap_order_qty(c, q)
                if q <= 0:
                    self._note_skip(t, "돈", used)
                    continue
                print(f"{self._tag} {t} 닿음 {last:,} ≤ {c['limit']:,} ({frm})", flush=True)
                is_rest = pol.rest_s is not None
                with self._step(f"매수 주문 {t}"):
                    hit = self._hit_fields(t)
                    res, ms = self._timed(self._io.buy, t, q, c["limit"]) if is_rest else self._timed(self._io.buy, t, q, c["limit"], ioc=True)
                    self._ev("send", t=t, qty=q, limit=c["limit"], kind="limit" if is_rest else "ioc", ms=ms, status=res.get("status"), no=res.get("order_no"), msg=res.get("message"), **hit)
                    if res.get("status") in ("submitted", "dry_run") and res.get("order_no"):
                        self.stats["ordered"].append(t)
                        self._skip_why.pop(t, None)
                        if not own:
                            k += 1
                        self._src_n[src] += 1
                        self._record_ioc_send(t, src, res["order_no"], q, c["limit"],
                                              self._clock.now(), is_rest)
                        if pol.make_row is not None:
                            row = pol.make_row(c, res["order_no"], res["status"])
                        else:
                            row = self._default_row(c, res["order_no"], res["status"])
                        self._io.record([row])
                    else:
                        self._buy_failed(t, res)
                        self.watching.discard(t)
                continue
            if pol.ioc:
                # IOC 반복 송신: 확정 조회됐고 1초 지났고 남은 수량 있으면 재송신
                if not self._ioc_settled(t):
                    self._note_skip(t, "대기중", used)
                    continue
                if (now - self._ioc_last[t]).total_seconds() < 1:
                    self._note_skip(t, "대기중", used)
                    continue
                if rows_by_t is None:
                    rows_by_t = {r.get("ticker"): r for r in self._io.day_rows() or []}
                row = rows_by_t.get(t)
                if row is None:
                    self._note_skip(t, "대기중", used)
                    continue
                fq0, _ = buy_fill(row, self.bf)
                want = c["qty"] - fq0
                if want <= 0:
                    self.watching.discard(t)
                    continue
                if not own and used + k >= self._max_slots and fq0 == 0:
                    self._note_skip(t, "자리", used + k)
                    continue  # 체결 0 은 자리 안 잡고 있음 — 자리 꽉 차면 건너뜀
                q = self._budget_qty(c, want)
                self._rest_note_budget(t, want, q)
                q = self._cap_order_qty(c, q)
                if q <= 0:
                    self._note_skip(t, "돈", used)
                    continue
                if now + (self._clock.now() - t0) >= self._buy_end_dt[src]:
                    self._note_skip(t, "마감", used)
                    self.watching.discard(t)
                    continue
                is_rest = pol.rest_s is not None
                with self._step(f"매수 주문 {t}"):
                    hit = self._hit_fields(t)
                    res, ms = self._timed(self._io.buy, t, q, c["limit"]) if is_rest else self._timed(self._io.buy, t, q, c["limit"], ioc=True)
                    self._ev("send", t=t, qty=q, limit=c["limit"], kind="limit" if is_rest else "ioc", ms=ms, status=res.get("status"), no=res.get("order_no"), msg=res.get("message"), **hit)
                    if res.get("status") in ("submitted", "dry_run") and res.get("order_no"):
                        self._skip_why.pop(t, None)
                        if fq0 == 0 and not own:
                            k += 1  # 체결 0 재송신도 이번 바퀴 자리 차지 (부분 체결은 이미 자리 있음)
                        self._record_ioc_send(t, src, res["order_no"], q, c["limit"],
                                              self._clock.now(), is_rest)
                        self._io.update(t, ord1=",".join(ords(row, "ord1") + [res["order_no"]]))
                    else:
                        self._buy_failed(t, res)
                        self._ioc_last[t] = self._clock.now()
                continue
            if not own and used + k >= self._max_slots:
                self._note_skip(t, "자리", used + k)
                continue
            if pol.max_orders is not None and self._src_n[src] >= pol.max_orders:
                self._note_skip(t, "상한", used)
                self._apply_fallback(t, c)
                continue
            self.watching.discard(t)
            if pol.pre_buy is not None:
                with self._step(f"매수 판정 {t}"):
                    ok, msg, is_err = pol.pre_buy(c, now)
                    self._ev("judge", t=t, ok=ok, msg=msg, err=is_err)
                    if not ok:
                        if msg is not None:
                            if is_err:
                                self._err(msg)
                            else:
                                print(f"{self._tag} {msg}", flush=True)
                        self._apply_fallback(t, c)  # 성공하면 감시 복귀 (위에서 뺀 것)
                        continue
            if now + (self._clock.now() - t0) >= self._buy_end_dt[src]:
                # pre_buy 사이 마감 지남 — 마감 지난 것과 같은 처리 (감시 끝·주문 없음)
                self._note_skip(t, "마감", used)
                continue
            q = self._budget_qty(c, c["qty"])
            self._rest_note_budget(t, c["qty"], q)
            q = self._cap_order_qty(c, q)
            if q <= 0:
                self._note_skip(t, "돈", used)
                print(f"{self._tag} {t} 하루 총액 남은 금액 부족 — 안 삼", flush=True)
                continue
            print(f"{self._tag} {t} 닿음 {last:,} ≤ {c['limit']:,} ({frm})", flush=True)
            with self._step(f"매수 주문 {t}"):
                hit = self._hit_fields(t)
                res, ms = self._timed(self._io.buy, t, q, c["limit"])
                self._ev("send", t=t, qty=q, limit=c["limit"], kind="limit", ms=ms, status=res.get("status"), no=res.get("order_no"), msg=res.get("message"), **hit)
                if res.get("status") in ("submitted", "dry_run") and res.get("order_no"):
                    self.stats["ordered"].append(t)
                    self._skip_why.pop(t, None)
                    if not own:
                        k += 1
                    self._src_n[src] += 1
                    no = normalize_order_no(res["order_no"])
                    self._sent[no] = now
                    self._sent_info[no] = (t, src, res["order_no"])
                    row_c = c if q == c["qty"] else {**c, "qty": q}  # 예산에 줄었으면 줄인 수량을 원장에 (원본 c 그대로)
                    if pol.make_row is not None:
                        row = pol.make_row(row_c, res["order_no"], res["status"])
                    else:
                        row = self._default_row(row_c, res["order_no"], res["status"])
                    self._io.record([row])
                else:
                    self._buy_failed(t, res)

    def _default_row(self, c: dict, order_no: str, st: str) -> dict:
        """make_row 없을 때 기본 원장 행."""
        return {"date": self.E, "ticker": c["ticker"], "name": c.get("name"),
                "src": c.get("src"), "prev_close": c.get("close_D"),
                "open_price": c.get("open"), "slot": c.get("amt"),
                "e1": c.get("limit"), "q1": c.get("qty"),
                "ord1": order_no, "st1": st}

    def _cancel_src(self, src: str, rows: list[dict]) -> None:
        """cancel_unfilled_at: 미체결 매수 취소(체결 0 이면 st1 cancelled → 자리 풀림) + src 감시 끝."""
        hhmm = self._policies[src].cancel_unfilled_at[:5]
        lbl = self._label.get(src, src)
        self._cancel_buys({src}, rows, f"{hhmm} {lbl} 매수취소", "시간")
        for t in [t for t in self.watching if (self.cands.get(t) or {}).get("src") == src]:
            self.watching.discard(t)

    def _track_tp(self, rows: list[dict], now: datetime) -> None:
        """tp_mult src 체결 반영(fq1·fp1·st1) + 새로 늘어난 체결수량만큼 익절 지정가 매도.
        정리 시각 도달한 미정리 src 는 지정가 안 내고 건너뜀 — 같은 바퀴 정리 루프가 처리."""
        self._at_step = "익절 추적"
        for r in rows:
            src = r.get("src")
            if src not in self._tp_srcs or not r.get("ord1"):
                continue
            t = r["ticker"]
            self._at_step = f"익절 추적 {t}"
            label = self._label.get(src, "")
            fq, fp = buy_fill(r, self.bf)
            if fq > 0:
                self.stats["filled"].add(t)
                if fq != (r.get("fq1") or 0):
                    st = "filled" if fq >= (r.get("q1") or 0) else "partial"
                    self._io.update(t, fq1=fq, fp1=fp, st1=st)
                    print(f"{self._tag} [{label}] {t} 매수 체결 {fq}주 @{fp:,} → {st}", flush=True)
            delta = fq - self.tp_sold.get(t, 0)
            if delta > 0 and fp:
                if src in self._closed_srcs:
                    if src in self._close_pending:
                        continue  # tp_sold 아직 안 맞춰짐 — 재시도가 처리
                    trad_fresh = self._io.tradable()
                    if trad_fresh is None:
                        continue
                    self.trad = trad_fresh
                    q = min(delta, (self.trad or {}).get(t, 0))
                    if q <= 0:
                        continue
                    self._market_sell(r, t, q, label, f"{self._after_phrase(src)} 시장가")
                    continue
                if src in self._close_dt and now >= self._close_dt[src]:
                    continue  # 정리 시각 도달 — 같은 바퀴 정리 루프가 시장가로 처리
                tp = self._tp(fp, r["prev_close"], self._policies[src].tp_mult)
                no, ms = self._timed(self._io.sell, t, delta, tp)
                self._ev("sell", t=t, qty=delta, px=tp, ms=ms, no=no or None, ok=bool(no), why="익절")
                if no:
                    self.tp_sold[t] = self.tp_sold.get(t, 0) + delta
                    self.stats["tp_n"] += 1
                    self.stats["tp_tickers"].add(t)
                    self._io.update(t, sell_ord=",".join(ords(r, "sell_ord") + [no]),
                                    tp_price=tp, sell_status="tp_open")
                    print(f"{self._tag} [{label}] {t} 익절 매도 {delta}주 @{tp:,} → {no}", flush=True)
                else:
                    self._err(f"{t} 익절 매도 실패 {delta}주 @{tp:,}", t=t)

    def _close_srcs(self, srcs: set[str], rows: list[dict], hhmm: str) -> bool:
        """정리: ① 매수 취소·미체결 매도 새로 조회·익절 취소 확인 → ② 잔고·체결 한 번 조회 → ③ 행별 시장가(낸 종목 건너뜀).
        정리 대상 아닌 src 는 안 건드림. 조회 실패·익절 취소 미확인 있으면 False, 끝까지 가면 True."""
        self._at_step = "정리"
        print(f"{self._tag} {(hhmm + ' ') if hhmm else ''}정리 시작", flush=True)
        for s in sorted(srcs):
            self._cancel_buys({s}, rows, f"[{self._label.get(s, '')}] {hhmm} 매수취소", "마감")
        us = self._io.unfilled("sell")
        if us is None:
            self._err("미체결 매도 조회 실패 — 시장가 안 냄")
            return False
        self.us = us
        unconfirmed: set[str] = set()
        for r in rows:
            if r.get("src") not in srcs or not r.get("ord1"):
                continue
            t = r["ticker"]
            if t in self.mkt_closed:
                continue  # 시장가 낸 종목 — 재호출 때 시장가 주문 취소 방지 (③도 건너뜀)
            label = self._label.get(r.get("src"), "")
            confirmed = True
            for o in ords(r):
                if normalize_order_no(o) not in (self.us or {}):
                    continue
                with self._step(f"익절 취소 {t}"):
                    ok, ms = self._timed(chase_engine.cancel_confirmed, self._api, o, t, side="sell")
                    self._ev("cancel", t=t, no=o, ok=ok, ms=ms, why="익절취소")
                    print(f"{self._tag} [{label}] {hhmm} 익절취소 {t} {o} → {'확인' if ok else '미확인'}",
                          flush=True)
                    confirmed = confirmed and ok
            if not confirmed:
                unconfirmed.add(t)
                self._err(f"{t} 익절 취소 미확인 — 시장가 안 냄", t=t)
        trad = self._io.tradable()
        bf, sf = _both(self._io, "fills")
        if trad is None:
            self._err("매도가능 조회 실패 — 시장가 안 냄")
            return False
        # 매도 쪽 오래된 값은 min(..., trad) 의 새 매도가능 수량이 상한이라 초과 매도 없음. 캐시는 30초까지 묵을 수 있어 새 체결 누락 가능 → 새 조회 성공 전엔 정리 완료로 안 침.
        used_cache = False
        if bf is None:
            if self.bf is not None:
                bf = self.bf
                used_cache = True
                print(f"{self._tag} 매수 체결 조회 실패 — 직전 값 사용", flush=True)
            else:
                self._err("매수 체결 조회 실패 — 시장가 안 냄")
                return False
        if sf is None:
            if self.sf is not None:
                sf = self.sf
                used_cache = True
                print(f"{self._tag} 매도 체결 조회 실패 — 직전 값 사용", flush=True)
            else:
                self._err("매도 체결 조회 실패 — 시장가 안 냄")
                return False
        self.trad, self.bf, self.sf = trad, bf, sf
        self._gen += 1
        for r in rows:
            if r.get("src") not in srcs or not r.get("ord1"):
                continue
            t = r["ticker"]
            if t in unconfirmed:
                continue
            if t in self.mkt_closed:
                continue
            label = self._label.get(r.get("src"), "")
            fq, _ = buy_fill(r, self.bf)
            sold_q, _ = sold(r, self.sf)
            self.tp_sold[t] = sold_q  # 취소된 익절분은 판 걸로 치지 않음 — 남은 수량은 다음 바퀴가 처리
            q = min(fq - sold_q, (self.trad or {}).get(t, 0))
            if q <= 0:
                continue
            if self._market_sell(r, t, q, label, f"{hhmm} 시장가"):
                self.stats["closed"].append(t)
        if unconfirmed or used_cache:
            return False
        return True

    def _track_sells(self, rows: list[dict]) -> None:
        """매도 체결 반영. 다 팔리면 filled (reason: 시장가 정리 있었으면 close·아니면 tp)."""
        self._at_step = "매도 추적"
        for r in rows:
            if r.get("src") not in self._tp_srcs or not r.get("ord1"):
                continue
            t = r["ticker"]
            self._at_step = f"매도 추적 {t}"
            fq, _ = buy_fill(r, self.bf)
            if fq <= 0:
                continue
            sold_q, spx = sold(r, self.sf)
            if sold_q != (r.get("sell_qty") or 0):
                if sold_q > (r.get("sell_qty") or 0):
                    self._ev("sold", t=t, qty=sold_q, px=spx)
                self._io.update(t, sell_qty=sold_q, sell_px=spx)
            if sold_q >= fq and r.get("sell_status") != "filled":
                reason = "close" if t in self.mkt_closed else "tp"
                self._io.update(t, sell_status="filled", reason=reason)
                print(f"{self._tag} [{self._label.get(r.get('src'), '')}] {t} 청산 완료 ({reason}) "
                      f"{sold_q}주 @ {spx:,.0f}", flush=True)

    def _finish_leftover(self) -> None:
        """finish_at 잔량 확인. 남으면 ⚠ (원장 sell_status 그대로 둔다). 재실행 땐 바뀐 경우에만 알림."""
        left = []
        for r in self._io.day_rows():
            if r.get("src") not in self._tp_srcs or not r.get("ord1"):
                continue
            fq, _ = buy_fill(r, self.bf)
            sold_q, _ = sold(r, self.sf)
            if fq - sold_q > 0:
                left.append((r["ticker"], fq - sold_q))
        prev = self.stats.get("leftover")
        self.stats["leftover"] = left
        if left and left != prev:
            what = ", ".join(f"{t} {q}주" for t, q in left)
            hhmm = self._finish_hhmm
            body = (f"{self._tag} {self.E}\n{hhmm} 보유 잔량: {what}\n"
                    "원장 그대로 둠 (verify 16:00 carried 처리)")
            print(body, flush=True)
            self._notify(headline(HEADLINE_WARN, "데이트레이딩", self._alert_stage,
                                  f"{hhmm} 보유 잔량 {len(left)}종목", body=body))

    def _settle(self) -> list[dict]:
        """당일 정산 — 원장 매수체결 행마다 매도기준 손익 추정."""
        out = []
        for r in self._io.day_rows() or []:
            if r.get("src") not in self._policies or not r.get("ord1"):
                continue
            bq, bp = buy_fill(r, self.bf)
            if bq == 0:
                bq = r.get("fq1") or 0
                bp = r.get("fp1")
            if bq <= 0:
                continue
            sq = r.get("sell_qty") or 0
            sp = r.get("sell_px")
            if sq == 0:
                pnl, pct = 0, 0.0
            elif not bp or not sp:
                pnl, pct = None, None
            else:
                pnl = int(round(sq * sp * (1 - FEE - SELL_TAX) - sq * bp * (1 + FEE)))
                pct = pnl / (sq * bp) * 100
            t = r.get("ticker")
            name = r.get("name") or (self.cands.get(t) or {}).get("name") or t
            out.append({"ticker": t, "name": name, "bq": bq, "bp": bp, "sq": sq,
                        "sp": sp, "pnl": pnl, "pct": pct, "left": max(0, bq - sq)})
        return out

    def _ticker_label(self, t: str) -> str:
        lb = self._label.get((self.cands.get(t) or {}).get("src"))
        return f"{t}[{lb}]" if lb else t

    def _summarize(self) -> None:
        s = self.stats
        ordered = s["ordered"]
        errs = s["errors"]
        lines = [f"{self._tag} {self.E}",
                 f"후보 {self.ncand} · 감시 {len(self.cands)}종목"
                 + (f" ({','.join(self._ticker_label(t) for t in sorted(self.cands))})" if self.cands else ""),
                 f"주문 {len(ordered)}종목" + (f" ({','.join(self._ticker_label(t) for t in ordered)})" if ordered else "")]
        try:
            rows = self._settle()
        except Exception as exc:
            rows = None
            lines.append(f"정산 계산 실패: {exc!r}")
            result = "정산 계산 실패"
        if rows is None:
            pass
        elif not rows:
            result = "매매 없음" if not ordered else f"주문 {len(ordered)}·체결 없음"
        else:
            total = sum(r["pnl"] for r in rows if r["pnl"] is not None)
            cost = sum(r["sq"] * r["bp"] for r in rows
                       if r["pnl"] is not None and r["sq"] and r["bp"])
            nsold = sum(1 for r in rows if r["sq"] > 0)
            nbad = sum(1 for r in rows if r["pnl"] is None)
            nhold = sum(1 for r in rows if r["left"] > 0)
            for r in rows:
                tl = self._ticker_label(r["ticker"])
                bp_s = f"{r['bp']:,.0f}" if r["bp"] else "?"
                if r["sq"] == 0:
                    line = f"{r['name']}({tl}) {r['bq']:,}주 {bp_s} → 미매도"
                elif r["pnl"] is None:
                    sp_s = f"{r['sp']:,.0f}" if r["sp"] else "?"
                    line = f"{r['name']}({tl}) {r['bq']:,}주 {bp_s} → {sp_s} · 손익 계산불가"
                else:
                    line = (f"{r['name']}({tl}) {r['bq']:,}주 {bp_s} → {r['sp']:,.0f} "
                            f"· {r['pnl']:+,}원 ({r['pct']:+.2f}%)")
                if r["left"] > 0:
                    line += f" · 남은 {r['left']:,}주"
                lines.append(line)
            if cost > 0:
                pct = total / cost * 100
                lines.append(f"합계 약 {total:+,}원 (매수금의 {pct:+.1f}%, 수수료·세금 뺀 추정)")
            else:
                lines.append(f"합계 약 {total:+,}원 (수수료·세금 뺀 추정)")
            result = f"정산 약 {total:+,}원"
            if cost > 0:
                result += f" (매수금의 {total / cost * 100:+.1f}%)"
            result += f" · {nsold}종목"
            if nbad:
                result += f"·계산불가 {nbad}"
            if nhold:
                result += f"·보유 {nhold}종목"
        if errs:
            result += f"·오류 {len(errs)}"
        lines.append(f"자리 {self._max_slots} 도달: {'예' if s['slots3'] else '아니오'}")
        if s["leftover"]:
            lines.append("잔량: " + ", ".join(f"{t} {q}주" for t, q in s["leftover"]))
        lines += [f"오류: {e}" for e in errs]
        mark = HEADLINE_WARN if (rows is None or errs or s["leftover"]
                                or (rows and any(r["pnl"] is None for r in rows))) else HEADLINE_OK
        body = "\n".join(lines)
        print(body, flush=True)
        self._notify(headline(mark, "데이트레이딩", self._stage, result, body=body))
