"""토스증권 웹소켓 국내 체결가 — 두 번째 가격. 주문·계좌 API 호출 없음."""
import asyncio
import json
import os
from datetime import datetime, time as dtime, timedelta, timezone
import requests
try:
    import websockets
except ImportError:
    websockets = None
_TOKEN_URL = "https://openapi.tossinvest.com/oauth2/token"
_WS_URL = "wss://openapi-ws.tossinvest.com/ws/v1"
_KST = timezone(timedelta(hours=9))

class _Token:
    """두 연결 공유 — 클라이언트당 1개라 Lock 으로 재발급 1번·5초 간격."""
    def __init__(self, cid, secret):
        self._cid, self._secret = cid, secret
        self._tok, self._at = None, None
        self._lock = asyncio.Lock()
    async def get(self):
        async with self._lock:
            if self._tok is None:
                await self._issue()
            return self._tok
    async def refresh(self, failed):
        async with self._lock:
            if failed != self._tok:
                return
            if self._at is not None and asyncio.get_running_loop().time() - self._at < 5:
                return
            try:
                await self._issue()
            except Exception:
                return
    async def _issue(self):
        r = await asyncio.to_thread(requests.post, _TOKEN_URL, data={"grant_type": "client_credentials", "client_id": self._cid, "client_secret": self._secret}, timeout=10)
        r.raise_for_status()
        self._tok = r.json()["access_token"]
        self._at = asyncio.get_running_loop().time()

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
                        await tok.refresh(mine)
                        state.alt_link(idx, False)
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
