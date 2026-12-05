"""호가·체결 리서치 녹화기 — 직전 거래일 거래량 탑30 + 지수 ETF 6종의 0B+0D를 08:30~20:00 녹화.
되돌림 후보 파일(rebound_cand_<날짜>.csv)과 감시 후보 파일(rebound_watch_<날짜>.csv, 장 초반·역발상)의 종목도 60초마다 읽어 더한다.

설계: docs/done/PLAN_ORDERBOOK_RESEARCH_RECORDING.md §4·§5·§6.
실행 (etl/ 에서): uv run python scripts/run_orderbook_research_recorder.py [--date YYYYMMDD]

실매매 보호 (어떤 경우에도 지킨다):
1. broker SSE connected를 모르면 키움 웹소켓을 열지 않는다.
2. broker SSE가 끊기면(broker 상태를 모름) 키움 연결을 닫고 그날 녹화 종료. broker의 키움 연결 끊김(disconnected)은 횟수만 세고 녹화는 계속한다 — 실매매 전략은 broker 실시간 연결을 쓰지 않기 때문(2026-10-15). ⚠ 실매매가 broker 실시간 연결(/events·/realtime·체결통보 구독)을 쓰기 시작하면 이 규칙을 다시 검토할 것. etl/tests/test_realtime_users.py 가 그 순간 실패한다.
3. 녹화 연결이 close 1000으로 닫히면 충돌로 보고 그날 녹화 종료(재접속 금지). 단 그 시점 캐시 토큰이 만료면 만료로 닫힌 것으로 보고 재접속한다(2026-10-27 12:40 토큰 만료 종료 실측).
4. 토큰은 broker/.token_cache.us.json(:8003 미국 계좌 앱키) 읽기. 만료 시 :8003 `/us/deposit` 조회 1회로 broker-us 가 재발급하게 한다(키움 REST 직접 호출 없음). 앱키당 웹소켓 1개라 :8001 토큰을 쓰면 broker 재접속에 밀려난다(2026-10-26 실측). HTTP 요청은 로컬 broker(:8001) SSE 와 시작 시 상태 조회 1회뿐, 키움 REST 호출 없음. 08:30 전 만료 예정이 녹화 창 안이면 :8003 `/us/token/rotate` 로 폐기·재발급, 만료로 1000 이 오면 재접속.
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _bootstrap  # noqa: F401  (cp949 가드 + path)

import argparse
import asyncio
import csv
import json
import msvcrt
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
from datetime import datetime, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import requests

from notify import notify
from check_krx_trading_day import trading_day_status
from wl_sqlite import connect_ro
from new_etf_insight.data_paths import db_dir

KST = ZoneInfo("Asia/Seoul")

REPO_ROOT = Path(__file__).resolve().parents[2]  # new-etf_insight/
ETL_ROOT = Path(__file__).resolve().parents[1]  # etl/
OUT_DIR = db_dir() / "orderbook_research"
LOCK_PATH = OUT_DIR / "recorder.lock"

WINDOW_START = dt_time(8, 30)
WINDOW_END = dt_time(20, 0)  # KST
BROKER_URL = "http://127.0.0.1:8001"
TOKEN_CACHE = "broker/.token_cache.us.json"  # 저장소 루트 기준
US_BROKER_URL = "http://127.0.0.1:8003"
N_CODES = 30
# 지수 ETF 상시 녹화 — 초단타 리서치용 (2026-11-07 사용자 결정, 252670 은 호가 한 칸 ~1% 라 제외)
ETF_CODES = ("069500", "122630", "114800", "229200", "233740", "251340")
MAX_CODES = 200  # 녹화 대상 전체 상한 = 키움 그룹 하나당 실시간 등록 허용 수 (2026-12-05 실측: 0B+0D 200 성공·210 거부 105118)
CAND_CHECK_SEC = 60  # 되돌림 후보 파일 확인 주기
TAG_VOL30 = "vol30"
TAG_ETF = "etf"
MAX_LOOKBACK_DAYS = 5
BACKOFF = (5, 10, 20, 60)  # 초 — n번째 재접속 대기
MAX_RECONNECTS = 20  # 하루
MIN_FREE_GB = 5
DISK_CHECK_SEC = 600
FLUSH_SEC = 1.0  # sqlite 일괄 쓰기 주기
GRP_NO = "1"
TYPES = ["0B", "0D"]
TOKEN_SKEW = 600
ACK_TIMEOUT = 5.0
WS_URLS = {
    "real": "wss://api.kiwoom.com:10000/api/dostk/websocket",
    "paper": "wss://mockapi.kiwoom.com:10000/api/dostk/websocket",
}

CODE_RE = re.compile(r"^[0-9A-Z]{6}$")

BOOK_COLS = (
    ["rt", "code", "t"]
    + [f"ap{i}" for i in range(1, 11)]
    + [f"bp{i}" for i in range(1, 11)]
    + [f"aq{i}" for i in range(1, 11)]
    + [f"bq{i}" for i in range(1, 11)]
    + ["ask_tot", "bid_tot"]
)
TRADE_INSERT = "INSERT INTO trade (rt, code, t, price, qty, cum_vol, ask1, bid1) VALUES (?,?,?,?,?,?,?,?)"
BOOK_INSERT = f"INSERT INTO book ({', '.join(BOOK_COLS)}) VALUES ({', '.join('?' * len(BOOK_COLS))})"


# ── 순수 함수 ──────────────────────────────────────────────────────────

def _int(s):
    """공백·+ 제거, -는 부호 유지. 빈 문자열·파싱 불가 → None."""
    if s is None:
        return None
    t = str(s).replace(" ", "").replace("+", "")
    if t in ("", "-"):
        return None
    try:
        return int(t)
    except (ValueError, TypeError):
        return None


def _abs(s):
    v = _int(s)
    return None if v is None else abs(v)


def parse_real(msg: dict, rt: int) -> tuple[list[tuple], list[tuple]]:
    """REAL 프레임 → (trade 행, book 행). rt는 수신 시각 ns. 모르는 항목은 건너뜀."""
    trades: list[tuple] = []
    books: list[tuple] = []
    data = msg.get("data") if isinstance(msg, dict) else None
    if not isinstance(data, list):
        return trades, books
    for entry in data:
        if not isinstance(entry, dict):
            continue
        typ = entry.get("type")
        code = entry.get("item")
        vals = entry.get("values")
        if not isinstance(code, str) or not code or not isinstance(vals, dict):
            continue
        if typ == "0B":
            trades.append((
                rt, code,
                _int(vals.get("20")), _abs(vals.get("10")),
                _int(vals.get("15")), _int(vals.get("13")),
                _abs(vals.get("27")), _abs(vals.get("28")),
            ))
        elif typ == "0D":
            row = [rt, code, _int(vals.get("21"))]
            row += [_abs(vals.get(str(f))) for f in range(41, 51)]
            row += [_abs(vals.get(str(f))) for f in range(51, 61)]
            row += [_int(vals.get(str(f))) for f in range(61, 71)]
            row += [_int(vals.get(str(f))) for f in range(71, 81)]
            row += [_int(vals.get("121")), _int(vals.get("125"))]
            books.append(tuple(row))
    return trades, books


def pick_codes(db_path, today: str) -> tuple[str | None, list[str]]:
    """watchlist intraday_ranking에서 today보다 앞선 최신 date의 탑30. (source_date, codes)."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return (None, [])
    try:
        anchor = datetime.strptime(today, "%Y%m%d").date()
    except ValueError:
        return (None, [])
    try:
        with connect_ro(db_path) as con:
            row = con.execute(
                "SELECT date FROM intraday_ranking WHERE date < ? ORDER BY date DESC LIMIT 1",
                (today,),
            ).fetchone()
            if row is None or row[0] is None:
                return (None, [])
            src = str(row[0])
            try:
                if (anchor - datetime.strptime(src, "%Y%m%d").date()).days > MAX_LOOKBACK_DAYS:
                    return (None, [])
            except ValueError:
                return (None, [])
            tickers = [
                r[0] for r in con.execute(
                    "SELECT ticker FROM intraday_ranking WHERE date = ? ORDER BY rank ASC",
                    (src,),
                ).fetchall()
            ]
    except Exception:
        return (None, [])
    codes = [str(t) for t in tickers if isinstance(t, str) and CODE_RE.match(t)]
    if not codes:
        return (None, [])
    return (src, codes[:N_CODES])


def with_etfs(codes: list[str]) -> list[str]:
    """탑30 뒤에 ETF_CODES 를 붙인다 (이미 있으면 한 번만)."""
    return list(codes) + [c for c in ETF_CODES if c not in codes]


def cand_path(out_dir: Path, date: str) -> Path:
    return Path(out_dir) / f"rebound_cand_{date}.csv"


def watch_cand_path(out_dir: Path, date: str) -> Path:
    return Path(out_dir) / f"rebound_watch_{date}.csv"


def read_rebound_cand(path) -> list[tuple[str, str]]:
    """되돌림 후보 csv(헤더 code,src) → [(code, "rebound_<src>")]. 파일 없음·읽기 오류·헤더 불일치 → [].
    code 가 CODE_RE 불일치이거나 src 가 {"H","F","V3","EARLY","REV"} 밖인 행은 건너뜀. 순서 유지, (code, tag) 중복 제거."""
    try:
        p = Path(path)
    except Exception:
        return []
    try:
        with p.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
            except StopIteration:
                return []
            if [h.strip() for h in header] != ["code", "src"]:
                return []
            out: list[tuple[str, str]] = []
            seen_local: set[tuple[str, str]] = set()
            for row in reader:
                if len(row) < 2:
                    continue
                code = row[0].strip()
                src = row[1].strip()
                if not CODE_RE.match(code):
                    continue
                if src not in ("H", "F", "V3", "EARLY", "REV"):
                    continue
                pair = (code, f"rebound_{src}")
                if pair not in seen_local:
                    seen_local.add(pair)
                    out.append(pair)
            return out
    except Exception:
        return []


def read_cand_files(paths) -> list[tuple[str, str]]:
    """후보 csv 여러 개를 paths 순서대로 읽어 합친다. 없는 파일은 건너뜀.
    (code, tag) 중복은 처음 것 유지. 예외를 밖으로 던지지 않는다."""
    try:
        items = list(paths or [])
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for p in items:
        try:
            pairs = read_rebound_cand(p) or []
        except Exception:
            continue
        try:
            for pair in pairs:
                if pair not in seen:
                    seen.add(pair)
                    out.append(pair)
        except Exception:
            continue
    return out


def start_tags(top_codes: list[str]) -> list[tuple[str, str]]:
    """시작 대상 tag: top_codes 각각 (code,"vol30"), ETF_CODES 각각 (code,"etf"). 둘 다면 두 행. 순서: vol30 먼저."""
    return [(c, TAG_VOL30) for c in top_codes] + [(c, TAG_ETF) for c in ETF_CODES]


def load_token(root: Path, now: float) -> tuple[str | None, str | None, str]:
    """broker 토큰 캐시 읽기만. (ws_url, token, reason). 예외를 밖으로 던지지 않는다."""
    try:
        want = (os.environ.get("KIWOOM_ENV") or "paper").strip().lower() or "paper"
        raw = (Path(root) / TOKEN_CACHE).read_text(encoding="utf-8")
        cache = json.loads(raw)
        if not isinstance(cache, dict):
            return (None, None, "cache_unreadable")
        env = str(cache.get("env", "")).strip().lower()
        token = cache.get("token")
        if not token or not isinstance(token, str):
            return (None, None, "cache_unreadable")
        if env != want:
            return (None, None, "env_mismatch")
        try:
            exp = float(cache.get("expires_at") or 0)
        except (TypeError, ValueError):
            exp = 0
        if exp - TOKEN_SKEW <= now:
            return (None, None, "expired")
        return (WS_URLS.get(want, WS_URLS["paper"]), token, "ok")
    except Exception:
        return (None, None, "cache_unreadable")


def _refresh_us_token() -> None:
    """broker-us(:8003)에 /us/deposit 1회 조회 → broker-us 가 US 토큰을 재발급해 캐시를 갱신한다."""
    try:
        requests.get(US_BROKER_URL + "/us/deposit", timeout=10)
    except Exception:
        pass


def _rotate_us_token() -> None:
    """:8003에 토큰 폐기·재발급 1회 요청 → 캐시 만료가 24시간 뒤로 미뤄진다."""
    try:
        requests.post(US_BROKER_URL + "/us/token/rotate", timeout=20)
    except Exception:
        pass


def rotate_if_short(root: Path, now: float, end_epoch: float, rotate_fn=None) -> bool:
    """캐시 토큰이 녹화 창 안에 만료 예정이면 회전 1회. 성공 시 True. 예외를 밖으로 던지지 않는다."""
    try:
        if load_token(root, now)[2] != "ok":
            return False  # 만료·없음은 fresh_token 이 처리
        data = json.loads((Path(root) / TOKEN_CACHE).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        try:
            exp = float(data.get("expires_at") or 0)
        except (TypeError, ValueError):
            return False
        if exp - TOKEN_SKEW > end_epoch:
            return False
        rotate = rotate_fn if rotate_fn is not None else _rotate_us_token
        rotate()
        return True
    except Exception:
        return False


# broker-us 는 웹소켓을 안 열어 기동 때 토큰을 안 받는다 → 캐시가 없을 수도 있다 (PR #131 리뷰)
REFRESH_REASONS = ("expired", "cache_unreadable")


def fresh_token(root: Path, now_fn=time.time, refresh_fn=None) -> tuple:
    """load_token + 만료·캐시 없음이면 갱신 1회 후 재시도. 예외를 밖으로 던지지 않는다."""
    r = load_token(root, now_fn())
    if r[2] not in REFRESH_REASONS:
        return r
    refresh = refresh_fn if refresh_fn is not None else _refresh_us_token
    try:
        refresh()
    except Exception:
        pass
    return load_token(root, now_fn())


def close_action(code, reconnects_so_far: int, token_expired: bool = False) -> str:
    if code == 1000 and not token_expired:
        return "stop_kicked"
    if reconnects_so_far >= MAX_RECONNECTS:
        return "stop_limit"
    return "reconnect"


def backoff(n: int) -> int:
    return BACKOFF[min(n, len(BACKOFF) - 1)]


def disk_ok(path: Path) -> bool:
    return shutil.disk_usage(path).free >= MIN_FREE_GB * 1024**3


# ── 저장 ───────────────────────────────────────────────────────────────

def open_day_db(path: Path) -> sqlite3.Connection:
    """일 파일 C: sqlite. 이미 있으면 이어 쓴다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE IF NOT EXISTS trade (rt INTEGER, code TEXT, t INTEGER,"
        " price INTEGER, qty INTEGER, cum_vol INTEGER, ask1 INTEGER, bid1 INTEGER)"
    )
    defs = ", ".join(f"{c} {'TEXT' if c == 'code' else 'INTEGER'}" for c in BOOK_COLS)
    con.execute(f"CREATE TABLE IF NOT EXISTS book ({defs})")
    con.execute(
        "CREATE TABLE IF NOT EXISTS gaps (conn TEXT, start_rt INTEGER, end_rt INTEGER, reason TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS codes (code TEXT, tag TEXT, added_rt INTEGER, PRIMARY KEY (code, tag))"
    )
    con.commit()
    return con


# ── broker 감시 ────────────────────────────────────────────────────────

class BrokerWatch(threading.Thread):
    """broker system SSE 감시. disconnected 는 횟수만 세고 녹화는 멈추지 않는다.
    SSE 스트림 자체가 끊기면 재연결 없이 sse_lost 기록 후 종료(녹화기는 그날 종료)."""

    def __init__(self, url: str = BROKER_URL, state_fn=None) -> None:
        super().__init__(daemon=True, name="research-broker-watch")
        self._base = url.rstrip("/")
        self._url = self._base + "/events?ch=system"
        if state_fn is not None:
            self._state_fn = state_fn
        else:
            base = self._base

            def _default_state():
                return requests.get(base + "/realtime/orderbook", timeout=5).json()

            self._state_fn = _default_state
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._connected_evt = threading.Event()
        self._connected = False
        self._disconnects: int = 0
        self.sse_lost_at: float | None = None
        self._ever_opened = False

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def wait_connected(self, timeout: float) -> bool:
        return self._connected_evt.wait(timeout)

    def disconnect_count(self) -> int:
        with self._lock:
            return self._disconnects

    def sse_lost(self) -> bool:
        with self._lock:
            return self.sse_lost_at is not None

    def stop(self) -> None:
        self._stop_evt.set()

    def _mark_connected(self) -> None:
        with self._lock:
            self._connected = True
        self._connected_evt.set()

    def _mark_disconnected(self) -> None:
        with self._lock:
            self._disconnects += 1

    def _mark_lost(self) -> None:
        with self._lock:
            if self.sse_lost_at is None:
                self.sse_lost_at = time.time()

    def run(self) -> None:
        session = requests.Session()
        while not self._stop_evt.is_set():
            in_stream = False
            try:
                with session.get(self._url, stream=True, timeout=(5, 75)) as resp:
                    resp.raise_for_status()
                    try:
                        st = self._state_fn()
                    except Exception:
                        self._mark_lost()
                        return
                    if not isinstance(st, dict) or st.get("connected") is not True:
                        self._mark_lost()
                        return
                    self._mark_connected()
                    in_stream = True
                    with self._lock:
                        self._ever_opened = True
                    for line in resp.iter_lines(decode_unicode=True):
                        if self._stop_evt.is_set():
                            return
                        if not line:
                            continue
                        s = line.strip() if isinstance(line, str) else line
                        if not s.startswith("data:"):
                            continue
                        payload = s[5:].strip()
                        if not payload:
                            continue
                        try:
                            data = json.loads(payload)
                        except ValueError:
                            continue
                        if not isinstance(data, dict):
                            continue
                        payload = data.get("payload")
                        t = payload.get("type") if isinstance(payload, dict) else None
                        # {"channel":"system","payload":{"type":"connected"}} 무시 (시작 시 상태 조회로 이미 판정)
                        if t == "disconnected":
                            self._mark_disconnected()
                # 붙은 뒤 스트림이 끝나면 broker 상태를 모름 → 양보
                self._mark_lost()
                return
            except Exception:
                if in_stream or self._ever_opened:
                    self._mark_lost()
                    return
                if self._stop_evt.is_set():
                    return
                self._stop_evt.wait(2.0)  # 첫 연결 전 실패만 재시도


# ── 키움 세션 ──────────────────────────────────────────────────────────

def _default_connect(url):
    import websockets

    return websockets.connect(url, open_timeout=10)


def login_frame(token: str) -> dict:
    return {"trnm": "LOGIN", "token": token}


def reg_frame(codes, types=TYPES, grp_no: str = GRP_NO) -> dict:
    return {
        "trnm": "REG",
        "grp_no": grp_no,
        "refresh": "1",
        "data": [{"item": list(codes), "type": list(types)}],
    }


def remove_frame(codes, types=TYPES, grp_no: str = GRP_NO) -> dict:
    return {
        "trnm": "REMOVE",
        "grp_no": grp_no,
        "data": [{"item": list(codes), "type": list(types)}],
    }


class Session:
    """키움 웹소켓 1개. 단일 recv task, LOGIN/REG/REMOVE는 Future로 응답 대기."""

    def __init__(self, url: str, token: str, connect_fn=None, on_real=None) -> None:
        self.url = url
        self.token = token
        self._connect_fn = connect_fn or _default_connect
        self._on_real = on_real
        self.ws = None
        self._recv_task: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._closed = asyncio.Event()
        self._closing = False
        self.close_code = None
        self.close_reason: str | None = None

    @property
    def server_closed(self) -> bool:
        return self._closed.is_set() and not self._closing

    async def connect(self) -> None:
        self.ws = await self._connect_fn(self.url)
        self._closed.clear()
        self._closing = False
        self.close_code = None
        self.close_reason = None
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        try:
            async for raw in self.ws:
                text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                trnm = msg.get("trnm")
                if trnm == "PING":
                    try:
                        await self.ws.send(raw)  # 받은 원문 그대로 즉시 echo
                    except Exception:
                        pass
                elif trnm == "REAL":
                    if self._on_real is not None:
                        try:
                            self._on_real(text, msg)
                        except Exception:
                            pass
                elif trnm in ("LOGIN", "REG", "REMOVE"):
                    fut = self._pending.pop(trnm, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.close_code is None:
                self.close_code = getattr(exc, "code", None)
                rsn = getattr(exc, "reason", None)
                self.close_reason = str(rsn if rsn is not None else exc)[:300]
        finally:
            try:
                if self.ws is not None and self.close_code is None:
                    self.close_code = getattr(self.ws, "close_code", None)
                    rc = getattr(self.ws, "close_reason", None)
                    if rc is not None:
                        self.close_reason = str(rc)[:300]
            except Exception:
                pass
            self._closed.set()
            for fut in list(self._pending.values()):
                if not fut.done():
                    try:
                        fut.set_exception(RuntimeError("ws closed"))
                    except Exception:
                        pass
            self._pending.clear()

    async def _request(self, frame: dict, expect: str) -> dict:
        fut = asyncio.get_running_loop().create_future()
        self._pending[expect] = fut
        await self.ws.send(json.dumps(frame, ensure_ascii=False))
        closed_task = asyncio.create_task(self._closed.wait())
        try:
            try:
                done, _ = await asyncio.wait_for(
                    asyncio.wait({fut, closed_task}, return_when=asyncio.FIRST_COMPLETED),
                    ACK_TIMEOUT,
                )
            except asyncio.TimeoutError:
                raise
            finally:
                self._pending.pop(expect, None)
            if fut in done:
                return fut.result()
            raise RuntimeError("ws closed")
        finally:
            if not closed_task.done():
                closed_task.cancel()

    async def login(self):
        resp = await self._request(login_frame(self.token), "LOGIN")
        return resp.get("return_code"), resp.get("return_msg")

    async def reg(self, codes, types=TYPES, grp_no: str = GRP_NO):
        resp = await self._request(reg_frame(codes, types, grp_no), "REG")
        return resp.get("return_code"), resp.get("return_msg")

    async def remove(self, codes, types=TYPES, grp_no: str = GRP_NO):
        resp = await self._request(remove_frame(codes, types, grp_no), "REMOVE")
        return resp.get("return_code"), resp.get("return_msg")

    async def settle(self, timeout: float = 5.0) -> None:
        try:
            await asyncio.wait_for(self._closed.wait(), timeout)
        except Exception:
            pass

    async def close(self) -> None:
        self._closing = True
        try:
            if self.ws is not None:
                try:
                    await self.ws.close()
                except Exception:
                    pass
        finally:
            if self._recv_task is not None:
                try:
                    await asyncio.wait_for(self._recv_task, timeout=3.0)
                except Exception:
                    try:
                        self._recv_task.cancel()
                    except Exception:
                        pass
            self.ws = None


class _ConnLost(Exception):
    def __init__(self, code):
        super().__init__(f"conn lost: {code}")
        self.code = code


async def _wait_backoff(secs: int, watch, sleep, now_fn, wend) -> str | None:
    """backoff 대기. 1초마다 broker·시각 확인. 중단 사유 있으면 반환."""
    for _ in range(int(secs)):
        await sleep(1.0)
        if watch.sse_lost():
            return "broker_sse_lost"
        if now_fn().time() >= wend:
            return "window_end"
    return None


async def run_recording(
    *,
    date: str,
    codes: list[str],
    db_path,
    watch,
    connect_fn=None,
    load_token_fn=None,
    notify_fn=None,
    sleep_fn=None,
    now_ns_fn=None,
    now_fn=None,
    disk_ok_fn=None,
    out_dir=None,
    window_end=None,
    token_expired_fn=None,
    flush_sec: float = FLUSH_SEC,
    disk_check_sec: float = DISK_CHECK_SEC,
    tags: list[tuple[str, str]] | None = None,
    cand_file=None,
    cand_check_sec: float = CAND_CHECK_SEC,
    read_cand_fn=None,
) -> dict:
    """녹화 루프. window_end면 조용히, 그 외 종료면 batch 알림 1회."""
    codes = list(codes)
    db_path = Path(db_path)
    out = Path(out_dir) if out_dir is not None else db_path.parent
    wend = window_end or WINDOW_END
    notify_f = notify_fn or notify
    disk_f = disk_ok_fn or disk_ok
    token_f = load_token_fn or (lambda: fresh_token(REPO_ROOT))
    expired_f = token_expired_fn or (lambda: load_token(REPO_ROOT, time.time())[2] == "expired")

    def _expired() -> bool:
        try:
            return bool(expired_f())
        except Exception:
            return False
    now_f = now_fn or (lambda: datetime.now(KST))
    now_ns = now_ns_fn or time.time_ns
    sleep = sleep_fn or asyncio.sleep
    read_cand = read_cand_fn or read_rebound_cand
    res = {"reason": "", "trade": 0, "book": 0, "reconnects": 0, "broker_drops": 0, "added": 0}

    def _finish(reason: str) -> dict:
        res["reason"] = reason
        res["broker_drops"] = watch.disconnect_count()
        if reason != "window_end":
            try:
                notify_f(
                    f"[orderbook_research] {date} 녹화 중단: {reason}"
                    f" (trade {res['trade']}, book {res['book']}, 재접속 {res['reconnects']},"
                    f" broker 끊김 {res['broker_drops']})",
                    channel="batch",
                )
            except Exception:
                pass
        return res

    if not disk_f(out):
        return _finish("disk_low")
    if not watch.is_connected():
        return _finish("broker_sse_lost")  # broker 상태를 모르면 키움을 열지 않음
    if now_f().time() >= wend:
        return _finish("window_end")

    con = open_day_db(db_path)
    try:
        seen: set[tuple[str, str]] = set()
        try:
            for _r in con.execute("SELECT code, tag FROM codes"):
                seen.add((_r[0], _r[1]))
        except Exception:
            pass
        pending_tags: list[tuple[str, str]] = []
        if tags:
            try:
                _rt0 = now_ns()
                con.executemany(
                    "INSERT OR IGNORE INTO codes VALUES (?,?,?)",
                    [(c, t, _rt0) for c, t in tags],
                )
                con.commit()
            except Exception as exc:
                try:
                    con.rollback()
                except Exception:
                    pass
                print(f"[orderbook_research] {date} 시작 codes 기록 실패: {exc!r}")
                pending_tags = [p for p in tags if p not in seen]
            else:
                for _p in tags:
                    seen.add(_p)
        tbuf: list[tuple] = []
        bbuf: list[tuple] = []

        def _flush() -> None:
            if tbuf:
                con.executemany(TRADE_INSERT, tbuf)
                res["trade"] += len(tbuf)
                tbuf.clear()
            if bbuf:
                con.executemany(BOOK_INSERT, bbuf)
                res["book"] += len(bbuf)
                bbuf.clear()
            con.commit()

        def _on_real(text, msg) -> None:
            try:
                tr, bk = parse_real(msg, now_ns())
            except Exception:
                return
            tbuf.extend(tr)
            bbuf.extend(bk)

        def _gap(s: int, e: int, why: str) -> None:
            con.execute("INSERT INTO gaps VALUES (?,?,?,?)", ("research", s, e, why))
            con.commit()

        async def _shut(sess) -> None:
            if sess is not None:
                try:
                    await sess.close()
                except Exception:
                    pass

        n = 0
        gap_start: int | None = None
        gap_code = None
        last_flush = time.monotonic()
        last_disk = time.monotonic()
        last_cand = time.monotonic()
        while True:
            ws_url, token, why = token_f()
            sess = None
            if why == "ok":
                sess = Session(ws_url, token, connect_fn=connect_fn, on_real=_on_real)
                try:
                    await sess.connect()
                    lcode, _ = await sess.login()
                    if lcode not in (0, "0"):
                        raise _ConnLost(None)
                    rcode, _ = await sess.reg(codes)
                    if rcode not in (0, "0"):
                        raise _ConnLost(None)
                except _ConnLost as cl:
                    code = cl.code
                    await sess.settle()
                    if code is None:
                        code = sess.close_code
                    if gap_start is None:
                        gap_start, gap_code = now_ns(), code
                    action = close_action(code, n, token_expired=(code == 1000 and _expired()))
                    if action == "reconnect":
                        stop = await _wait_backoff(backoff(n), watch, sleep, now_f, wend)
                        await _shut(sess)
                        if stop is not None:
                            _gap(gap_start, now_ns(), stop)
                            _flush()
                            return _finish(stop)
                        n += 1
                        res["reconnects"] = n
                        continue
                    _gap(gap_start, now_ns(), action)
                    _flush()
                    await _shut(sess)
                    return _finish(action)
                except Exception:
                    await sess.settle()
                    code = sess.close_code
                    if gap_start is None:
                        gap_start, gap_code = now_ns(), code
                    await _shut(sess)
                    action = close_action(code, n, token_expired=(code == 1000 and _expired()))
                    if action == "reconnect":
                        stop = await _wait_backoff(backoff(n), watch, sleep, now_f, wend)
                        if stop is not None:
                            _gap(gap_start, now_ns(), stop)
                            _flush()
                            return _finish(stop)
                        n += 1
                        res["reconnects"] = n
                        continue
                    _gap(gap_start, now_ns(), action)
                    _flush()
                    return _finish(action)
            else:
                # 재접속 시 토큰 재독 실패도 끊김과 같은 처리
                if gap_start is None:
                    gap_start, gap_code = now_ns(), None
                action = close_action(None, n)
                if action == "reconnect":
                    stop = await _wait_backoff(backoff(n), watch, sleep, now_f, wend)
                    if stop is not None:
                        _gap(gap_start, now_ns(), stop)
                        _flush()
                        return _finish(stop)
                    n += 1
                    res["reconnects"] = n
                    continue
                _gap(gap_start, now_ns(), action)
                _flush()
                return _finish(action)

            if gap_start is not None:
                _gap(gap_start, now_ns(), f"close_{gap_code}")
                gap_start, gap_code = None, None
            last_flush = time.monotonic()
            last_disk = time.monotonic()
            last_cand = time.monotonic() - cand_check_sec
            term = None
            while True:
                await sleep(1.0)
                if watch.sse_lost():
                    term = "broker_sse_lost"
                    break
                if now_f().time() >= wend:
                    try:
                        await sess.remove(codes)
                    except Exception:
                        pass
                    term = "window_end"
                    break
                if time.monotonic() - last_disk >= disk_check_sec:
                    last_disk = time.monotonic()
                    if not disk_f(out):
                        term = "disk_low"
                        break
                if time.monotonic() - last_flush >= flush_sec:
                    _flush()
                    last_flush = time.monotonic()
                if (cand_file is not None or pending_tags) and time.monotonic() - last_cand >= cand_check_sec:
                    last_cand = time.monotonic()
                    if pending_tags:
                        try:
                            _rt = now_ns()
                            con.executemany(
                                "INSERT OR IGNORE INTO codes VALUES (?,?,?)",
                                [(_c, _t, _rt) for _c, _t in pending_tags],
                            )
                            con.commit()
                        except Exception as exc:
                            try:
                                con.rollback()
                            except Exception:
                                pass
                            print(f"[orderbook_research] {date} 시작 codes 기록 실패 — 다음 확인 때 재시도: {exc!r}")
                        else:
                            for _p in pending_tags:
                                seen.add(_p)
                            pending_tags = []
                    pairs = []
                    if cand_file is not None:
                        try:
                            pairs = read_cand(cand_file) or []
                        except Exception:
                            pairs = []
                    if pairs:
                        _clean: list[tuple[str, str]] = []
                        for _p in pairs:
                            try:
                                _c, _t = _p
                            except Exception:
                                continue
                            if (_c, _t) not in _clean:
                                _clean.append((_c, _t))
                        new_pairs: list[tuple[str, str]] = [_p for _p in _clean if _p not in seen]
                        new_codes: list[str] = []
                        for _c, _t in _clean:
                            if _c not in codes and _c not in new_codes:
                                new_codes.append(_c)
                        if len(codes) + len(new_codes) > MAX_CODES:
                            _allowed = MAX_CODES - len(codes)
                            if _allowed < 0:
                                _allowed = 0
                            _excluded = new_codes[_allowed:]
                            new_codes = new_codes[:_allowed]
                            if _excluded:
                                print(f"[orderbook_research] {date} 상한 {MAX_CODES} 초과 — 제외: {_excluded}")
                                _exc_set = set(_excluded)
                                new_pairs = [_p for _p in new_pairs if _p[0] not in _exc_set]
                        if new_pairs or new_codes:
                            if new_codes:
                                try:
                                    _rcode, _ = await sess.reg(new_codes)
                                except Exception:
                                    _rcode = None
                                if _rcode not in (0, "0"):
                                    print(f"[orderbook_research] {date} 되돌림 후보 추가 등록 실패: {new_codes}")
                                    _fail_set = set(new_codes)
                                    new_pairs = [_p for _p in new_pairs if _p[0] not in _fail_set]
                                    new_codes = []
                            if new_pairs:
                                try:
                                    _rt = now_ns()
                                    con.executemany(
                                        "INSERT OR IGNORE INTO codes VALUES (?,?,?)",
                                        [(_c, _t, _rt) for _c, _t in new_pairs],
                                    )
                                    con.commit()
                                except Exception as exc:
                                    try:
                                        con.rollback()
                                    except Exception:
                                        pass
                                    print(f"[orderbook_research] {date} codes 기록 실패 — 다음 확인 때 재시도: {exc!r}")
                                else:
                                    for _p in new_pairs:
                                        seen.add(_p)
                            if new_codes:
                                codes.extend(new_codes)
                                res["added"] += len(new_codes)
                                print(f"[orderbook_research] {date} 되돌림 후보 추가: {new_codes}")
                if sess.server_closed:
                    _flush()
                    break
            if term is not None:
                if gap_start is not None:
                    _gap(gap_start, now_ns(), term)
                    gap_start = None
                _flush()
                await _shut(sess)
                return _finish(term)
            code = sess.close_code
            await _shut(sess)
            if gap_start is None:
                gap_start, gap_code = now_ns(), code
            action = close_action(code, n, token_expired=(code == 1000 and _expired()))
            if action == "reconnect":
                stop = await _wait_backoff(backoff(n), watch, sleep, now_f, wend)
                if stop is not None:
                    _gap(gap_start, now_ns(), stop)
                    _flush()
                    return _finish(stop)
                n += 1
                res["reconnects"] = n
                continue
            _gap(gap_start, now_ns(), action)
            _flush()
            return _finish(action)
    finally:
        try:
            con.close()
        except Exception:
            pass


# ── main ───────────────────────────────────────────────────────────────

def _acquire_lock(path: Path):
    """첫 바이트 비차단 잠금. 성공하면 열린 핸들, 이미 잠겼으면 None."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def _selfcheck() -> int:
    assert _int(" 0") == 0
    assert _int("") is None
    assert _int("+12345") == 12345
    assert _int("-3") == -3
    assert _abs("-1722000") == 1722000
    assert _abs("") is None
    tr, bk = parse_real(
        {"trnm": "REAL", "data": [{"type": "0B", "item": "005930", "values": {
            "20": "090001", "10": "-1722000", "15": "-3",
            "13": "+12345", "27": "+1723000", "28": "-1722000"}}]},
        7,
    )
    assert tr == [(7, "005930", 90001, 1722000, -3, 12345, 1723000, 1722000)], tr
    assert bk == []
    tr2, bk2 = parse_real(
        {"trnm": "REAL", "data": [
            {"type": "0D", "item": "005930", "values": {
                "21": "090002", "41": "+1750000", "51": "-1749000",
                "61": " 0", "62": "", "66": "5", "121": "100", "125": "200"}},
            {"type": "XX", "item": "005930", "values": {}},
            {"type": "0B", "values": {"20": "090001"}},
        ]},
        9,
    )
    assert tr2 == []
    assert len(bk2) == 1
    b = bk2[0]
    assert (b[0], b[1], b[2]) == (9, "005930", 90002), b[:3]
    assert b[3] == 1750000 and b[13] == 1749000, (b[3], b[13])
    assert b[23] == 0 and b[24] is None, (b[23], b[24])
    assert b[-2] == 100 and b[-1] == 200, b[-2:]
    assert close_action(1000, 0) == "stop_kicked"
    assert close_action(1006, 0) == "reconnect"
    assert close_action(None, 19) == "reconnect"
    assert close_action(1006, 20) == "stop_limit"
    assert [backoff(i) for i in range(6)] == [5, 10, 20, 60, 60, 60]
    assert start_tags(["069500", "005930"]) == [("069500", "vol30"), ("005930", "vol30"), ("069500", "etf"), ("122630", "etf"), ("114800", "etf"), ("229200", "etf"), ("233740", "etf"), ("251340", "etf")]
    print("selfcheck ok")
    return 0


def _pre_stop(watch, date: str, reason: str) -> int:
    try:
        watch.stop()
    except Exception:
        pass
    if reason == "window_end":
        print(f"[orderbook_research] {date} {reason} (녹화 창 종료)")
        return 0
    msg = f"[orderbook_research] {date} 녹화 중단: {reason} (trade 0, book 0, 재접속 0)"
    print(msg)
    try:
        notify(msg, channel="batch")
    except Exception:
        pass
    return 3


def _run(date: str, today: str) -> int:
    is_open, why = trading_day_status(date)
    if not is_open:
        print(f"[orderbook_research] {date} 휴장 ({why})")
        return 0
    now = datetime.now(KST)
    if date != today or now.time() >= WINDOW_END:
        print(f"[orderbook_research] {date} 녹화 창 아님 (now={now:%H:%M})")
        return 0
    src, top = pick_codes(db_dir() / "watchlist.sqlite3", date)
    if not top:
        # 순위가 없어도 지수 ETF 는 녹화한다 (PR #156 리뷰)
        msg = f"[orderbook_research] {date} 종목 없음(source_date={src}) — ETF만 녹화"
        print(msg)
        notify(msg, channel="batch")
    codes = with_etfs(top)
    tags = start_tags(top)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not disk_ok(OUT_DIR):
        msg = f"[orderbook_research] {date} 녹화 중단: disk_low"
        print(msg)
        notify(msg, channel="batch")
        return 3
    watch = BrokerWatch(BROKER_URL)
    watch.start()
    if not watch.wait_connected(60):
        msg = f"[orderbook_research] {date} 녹화 중단: broker_sse_lost (SSE 미연결)"
        print(msg)
        try:
            watch.stop()
        except Exception:
            pass
        notify(msg, channel="batch")
        return 3
    end_epoch = datetime.combine(now.date(), WINDOW_END).replace(tzinfo=KST).timestamp()
    if rotate_if_short(REPO_ROOT, time.time(), end_epoch):
        print(f"[orderbook_research] {date} 토큰 회전 (녹화 창 안 만료 예정)")
    start_dt = datetime.combine(now.date(), WINDOW_START).replace(tzinfo=KST)
    while datetime.now(KST) < start_dt:
        time.sleep(1)
        if watch.sse_lost():
            return _pre_stop(watch, date, "broker_sse_lost")
    deadline = time.monotonic() + 30 * 60
    while True:
        ws_url, token, why = fresh_token(REPO_ROOT)
        if why == "ok":
            break
        if why != "expired" or time.monotonic() >= deadline:
            msg = f"[orderbook_research] {date} 녹화 중단: token_{why}"
            print(msg)
            try:
                watch.stop()
            except Exception:
                pass
            notify(msg, channel="batch")
            return 3
        for _ in range(60):
            time.sleep(1)
            if watch.sse_lost():
                return _pre_stop(watch, date, "broker_sse_lost")
            if datetime.now(KST).time() >= WINDOW_END:
                return _pre_stop(watch, date, "window_end")
    db_path = OUT_DIR / f"orderbook_raw_{date}.sqlite3"
    res = asyncio.run(run_recording(date=date, codes=codes, db_path=db_path, watch=watch, tags=tags, cand_file=(cand_path(OUT_DIR, date), watch_cand_path(OUT_DIR, date)), read_cand_fn=read_cand_files))
    try:
        watch.stop()
    except Exception:
        pass
    print(f"[orderbook_research] {date} done reason={res['reason']}"
          f" trade={res['trade']} book={res['book']} reconnects={res['reconnects']}"
          f" broker_drops={res['broker_drops']} added={res['added']}")
    return 0 if res["reason"] == "window_end" else 3


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="호가·체결 리서치 녹화 (0B+0D, 08:30~20:00)")
    ap.add_argument("--date", default=None, help="YYYYMMDD (기본 오늘 KST)")
    ap.add_argument("--selfcheck", action="store_true")
    args = ap.parse_args(argv)
    if args.selfcheck:
        return _selfcheck()
    load_dotenv(REPO_ROOT / ".env")
    today = datetime.now(KST).strftime("%Y%m%d")
    date = args.date or today
    try:
        datetime.strptime(date, "%Y%m%d")
    except ValueError:
        print(f"[orderbook_research] bad --date: {date}")
        return 1
    lock = _acquire_lock(LOCK_PATH)
    if lock is None:
        print("[orderbook_research] already running")
        return 0
    try:
        return _run(date, today)
    except Exception:
        traceback.print_exc()
        try:
            notify(f"[orderbook_research] {date} 예외 종료", channel="batch")
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
