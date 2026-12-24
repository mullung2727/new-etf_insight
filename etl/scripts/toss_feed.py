"""토스증권 국내 체결가 — 두 번째 가격. 주문·계좌 API 호출 없음."""
import asyncio
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
import requests
try:
    import websockets
except ImportError:
    websockets = None
_TOKEN_URL = "https://openapi.tossinvest.com/oauth2/token"
_WS_URL = "wss://openapi-ws.tossinvest.com/ws/v1"
_PRICE_URL = "https://openapi.tossinvest.com/api/v1/prices"
_KST = timezone(timedelta(hours=9))
_MEM = [None, None]
_LAST = [0.0]
_TM = threading.Lock()

def _token_path():
    return Path(__file__).resolve().parents[2] / "broker" / ".token_cache.toss.json"

def _lock_for(p):
    return p.with_name(p.name + ".lock")

def _read_file(p):
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d.get("token"), d.get("expires_at"), False
    except FileNotFoundError:
        return None, None, False
    except (OSError, ValueError) as e:
        print(f"[toss] 토큰 파일 읽기 실패: {type(e).__name__}", flush=True)
        return None, None, True

def _write_file(p, t, exp):
    for i in range(5):
        try:
            tmp = p.parent / (p.name + ".tmp")
            tmp.write_text(json.dumps({"token": t, "expires_at": exp}), encoding="utf-8")
            return os.replace(str(tmp), str(p))
        except OSError as e:
            time.sleep(0.2) if i < 4 else print(f"[toss] 토큰 파일 쓰기 실패: {type(e).__name__}", flush=True)

@contextmanager
def _locked(lp, timeout=15):
    lp.parent.mkdir(parents=True, exist_ok=True)
    h = open(lp, "a+b")
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt; h.seek(0); msvcrt.locking(h.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl; fcntl.flock(h.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise TimeoutError("toss token lock")
                time.sleep(0.05)
        yield
    finally:
        h.close()

def _fresh(exp):
    return isinstance(exp, (int, float)) and exp - time.time() > 8 * 3600

def _issue(cid, secret):
    r = requests.post(_TOKEN_URL, data={"grant_type": "client_credentials", "client_id": cid, "client_secret": secret}, timeout=10)
    r.raise_for_status()
    d = r.json()
    _LAST[0] = time.monotonic()
    return d["access_token"], time.time() + d.get("expires_in", 86400)

def _save(t, exp):
    _MEM[0], _MEM[1] = t, exp
    return t

def _token_get(cid, secret):
    with _TM:
        if _MEM[0] and _fresh(_MEM[1]):
            return _MEM[0]
        p = _token_path()
        t, exp, brk = _read_file(p)
        if t and _fresh(exp):
            return _save(t, exp)
        if brk and _MEM[0] and isinstance(_MEM[1], (int, float)) and _MEM[1] > time.time():
            return _MEM[0]
        with _locked(_lock_for(p)):
            t, exp, brk = _read_file(p)
            if t and _fresh(exp):
                return _save(t, exp)
            if brk and _MEM[0] and isinstance(_MEM[1], (int, float)) and _MEM[1] > time.time():
                return _MEM[0]
            t, exp = _issue(cid, secret)
            _write_file(p, t, exp)
            return _save(t, exp)

def _token_refresh(cid, secret, failed):
    with _TM:
        p = _token_path()
        with _locked(_lock_for(p)):
            t, exp, brk = _read_file(p)
            if t and t != failed and isinstance(exp, (int, float)) and exp > time.time():
                return _save(t, exp)
            if brk and _MEM[0] and _MEM[0] != failed and isinstance(_MEM[1], (int, float)) and _MEM[1] > time.time():
                return _MEM[0]
            if time.monotonic() - _LAST[0] < 5:
                return _MEM[0] or failed
            t, exp = _issue(cid, secret)
            _write_file(p, t, exp)
            return _save(t, exp)

class _Token:
    """두 연결 공유 — 파일로 프로세스 간 공유, 5초 간격."""
    def __init__(self, cid, secret):
        self._cid, self._secret = cid, secret
        self._lock = asyncio.Lock()
    async def get(self):
        async with self._lock:
            return await asyncio.to_thread(_token_get, self._cid, self._secret)
    async def refresh(self, failed):
        try:
            async with self._lock:
                return await asyncio.to_thread(_token_refresh, self._cid, self._secret, failed)
        except Exception as e:
            print(f"[toss] 재발급 실패: {type(e).__name__}", flush=True)

def _traded(clock, ts):
    try:
        dt = datetime.fromisoformat(ts)
    except Exception:
        return None
    kst = (dt.replace(tzinfo=_KST) if dt.tzinfo is None else dt).astimezone(_KST)
    if kst.time() < dtime(9, 0):
        return None
    return kst.replace(tzinfo=None) if clock.now().tzinfo is None else kst

def _frame(tag, state, clock, raw, stats, idx):
    try:
        msg = json.loads(raw)
        typ = msg.get("type")
    except Exception:
        return None
    if typ == "message":
        try:
            code = str(msg.get("topic") or "").split(":")[-1]
            data = msg.get("data") or {}
            traded = _traded(clock, data["timestamp"])
            if not (len(code) == 6 and code.isalnum()) or traded is None:
                return None
            stats[0] += 1
            state.update_alt(code, int(float(data["price"])), traded)
        except Exception:
            pass
    if typ == "subscriptions":
        print(f"{tag} 구독 {len(msg.get('subscribed') or [])}건 거부 {len(msg.get('rejected') or [])}건", flush=True)
        state.alt_link(idx, True)
        return None
    if typ == "error":
        code = (msg.get("error") or {}).get("code")
        print(f"{tag} 오류: {code}", flush=True)
        return "auth" if code == "auth-revoked" else None
    return None

async def _conn(tag, state, stop, clock, tok, codes, stats, idx):
    mine = None
    while not stop.is_set():
        try:
            mine = await tok.get()
            async with websockets.connect(_WS_URL, additional_headers={"Authorization": f"Bearer {mine}"}, open_timeout=10) as ws:
                await ws.send(json.dumps([{"id": "1"}, {"type": "trade:kr", "codes": codes}]))
                ping = asyncio.get_running_loop().time() + 60
                while not stop.is_set():
                    if asyncio.get_running_loop().time() >= ping:
                        await ws.send("PING")
                        ping = asyncio.get_running_loop().time() + 60
                    try:
                        raw = await asyncio.wait_for(ws.recv(), 1)
                    except asyncio.TimeoutError:
                        continue
                    if _frame(tag, state, clock, raw, stats, idx) == "auth":
                        state.alt_link(idx, False)
                        await tok.refresh(mine)
                        await asyncio.sleep(2)
                        break
        except Exception as exc:
            state.alt_link(idx, False)
            stats[1] += 1
            print(f"{tag} 끊김: {type(exc).__name__} — 2초 뒤 재접속", flush=True)
            if getattr(getattr(exc, "response", None), "status_code", None) == 401:
                await tok.refresh(mine)
            await asyncio.sleep(2)

async def _main(tag, state, stop, clock, cid, secret, codes):
    tok, stats = _Token(cid, secret), [0, 0]
    groups = [codes[i:i + 100] for i in range(0, len(codes), 100)][:2]
    for i in range(len(groups)):
        state.alt_link(i, False)
    await asyncio.gather(*(_conn(tag, state, stop, clock, tok, g, stats, i) for i, g in enumerate(groups)))
    print(f"{tag} 끝 체결 {stats[0]}건 재접속 {stats[1]}회", flush=True)

def run(state, stop, clock, *, codes, tag="[toss]"):
    cid, secret = os.environ.get("TOSS_CLIENT_ID"), os.environ.get("TOSS_CLIENT_SECRET")
    if websockets is None or not cid or not secret:
        print(f"{tag} 토스 사용 안 함 — 키움만 진행", flush=True)
        return
    codes = list(dict.fromkeys(codes))
    if len(codes) > 200:
        print(f"{tag} {len(codes)}종목 중 200종목만 구독", flush=True)
        codes = codes[:200]
    asyncio.run(_main(tag, state, stop, clock, cid, secret, codes))

def _poll_worker(state, stop, clock, tag, cid, secret, grp, idx, n, interval, res):
    sess = requests.Session()
    key = ("poll", idx)
    url = f"{_PRICE_URL}?symbols={','.join(grp)}"
    last, errs = {}, {}
    tok, prev = None, None
    nxt = time.monotonic() + idx * (interval / n)
    while not stop.is_set():
        d = nxt - time.monotonic()
        if d > 0 and stop.wait(d):
            break
        now = time.monotonic()
        if prev is not None:
            res[2] = max(res[2], now - prev)
        prev = now
        try:
            if tok is None:
                tok = _token_get(cid, secret)
            r = sess.get(url, headers={"Authorization": f"Bearer {tok}"}, timeout=3)
            if r.status_code == 401:
                tok = _token_refresh(cid, secret, tok)
                res[1] += 1
                state.alt_link(key, False)
            elif r.status_code == 429:
                res[1] += 1
                state.alt_link(key, False)
                if stop.wait(1):
                    break
            else:
                r.raise_for_status()
                rows = r.json().get("result") or []
                for row in rows:
                    sym = str(row.get("symbol") or "")
                    ts = row.get("timestamp")
                    if not sym or ts is None:
                        continue
                    try:
                        px = int(float(row.get("lastPrice")))
                    except (TypeError, ValueError):
                        continue
                    if last.get(sym) == (px, ts):
                        continue
                    last[sym] = (px, ts)
                    traded = _traded(clock, ts)
                    if traded is None:
                        continue
                    state.update_alt(sym, px, traded)
                res[0 if rows else 1] += 1
                state.alt_link(key, bool(rows))
        except Exception as e:
            res[1] += 1
            state.alt_link(key, False)
            nm = type(e).__name__
            if now - errs.get(nm, 0) >= 10:
                errs[nm] = now
                print(f"{tag} 오류: {nm}", flush=True)
        finally:
            nxt += interval
            if nxt < time.monotonic():
                nxt = time.monotonic() + interval

def poll(state, stop, clock, *, codes, tag="[toss-poll]", interval=0.5):
    cid, secret = os.environ.get("TOSS_CLIENT_ID"), os.environ.get("TOSS_CLIENT_SECRET")
    if not cid or not secret:
        print(f"{tag} 토스 사용 안 함 — 키움만 진행", flush=True)
        return
    if len(codes) > 600:
        print(f"{tag} {len(codes)}종목 중 600종목만 조회", flush=True)
        codes = codes[:600]
    grps = [codes[i:i + 200] for i in range(0, len(codes), 200)]
    for i in range(len(grps)):
        state.alt_link(("poll", i), False)
    res = [[0, 0, 0.0] for _ in grps]
    ths = [threading.Thread(target=_poll_worker, args=(state, stop, clock, tag, cid, secret, g, i, len(grps), interval, res[i]), daemon=True) for i, g in enumerate(grps)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    print(f"{tag} 끝 조회 {sum(r[0] for r in res)}건 실패 {sum(r[1] for r in res)}회 최대간격 {max([r[2] for r in res] + [0.0]):.1f}s", flush=True)
