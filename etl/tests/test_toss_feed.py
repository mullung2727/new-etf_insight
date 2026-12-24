"""toss_feed 단위 테스트 (가짜 websockets·requests, 실제 네트워크 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_toss_feed
"""
import asyncio
import json
import os
import threading
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from scripts import toss_feed

KEYS = {"TOSS_CLIENT_ID": "id", "TOSS_CLIENT_SECRET": "sec"}


class FakeClock:
    def __init__(self, now):
        self._now = now

    def now(self):
        return self._now


class FakeState:
    def __init__(self):
        self.calls = []
        self.alt_calls = []

    def update_alt(self, t, px, traded):
        self.calls.append((t, px, traded))

    def alt_link(self, key, up):
        self.alt_calls.append((key, up))


class FakeWS:
    """frames 소진되면 stop 걸고 쉼 — wait_for 1초 뒤 루프가 끝난다.

    gate=(conns, 기대수): 첫 recv 전에 기대 수만큼 connect 될 때까지
    0.01초씩 최대 5초 대기 — 첫 연결이 frame 을 먼저 소진하는 것 방지.
    """

    def __init__(self, stop, frames, gate=None):
        self._stop = stop
        self._frames = list(frames)
        self._gate = gate
        self._gate_done = False
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)

    async def recv(self):
        if not self._gate_done and self._gate is not None:
            self._gate_done = True
            conns, expected = self._gate
            for _ in range(500):
                if len(conns) >= expected:
                    break
                await asyncio.sleep(0.01)
        if self._frames:
            return self._frames.pop(0)
        self._stop.set()
        await asyncio.sleep(30)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeResp:
    def __init__(self, token):
        self._token = token

    def raise_for_status(self):
        pass

    def json(self):
        return {"access_token": self._token}


class FakeAsyncio:
    """toss_feed.asyncio 대용 — get_running_loop().time()만 가짜 시간.

    첫 호출 1000.0, 이후 1006.0 → 첫 발급 뒤 refresh가 5초 간격을 넘겨
    재발급한다. 나머지 속성은 실제 asyncio에 위임해 스케줄링 영향 없음.
    """

    def __init__(self):
        self._n = 0

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_running_loop(self):
        self._n += 1
        t = 1000.0 if self._n == 1 else 1006.0
        return SimpleNamespace(time=lambda: t)


class FakeSleepAsyncio:
    """toss_feed.asyncio 대용 — sleep 호출만 기록하고 바로 복귀."""

    def __init__(self):
        self.sleeps = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, s):
        self.sleeps.append(s)
        await asyncio.sleep(0)


def _msg(code="005930", px="104500", ts="2026-12-24T11:42:51.916+09:00"):
    return json.dumps({"type": "message", "topic": f"trade:kr:{code}",
                       "data": {"price": px, "volume": "10", "timestamp": ts,
                                "currency": "KRW"}})


class TossFeedTest(unittest.TestCase):
    def _run(self, codes, ws_frames, clock=None):
        """동기 실행 — FakeWS 가 frames 다 먹으면 stop 건다."""
        stop = threading.Event()
        state = FakeState()
        clock = clock or FakeClock(datetime(2026, 12, 24, 11, 42, 52))
        posts, conns, wss = [], [], []
        it = iter(ws_frames)

        def fake_post(url, data=None, timeout=None):
            posts.append((url, data, timeout))
            return FakeResp(f"T{len(posts)}")

        def fake_connect(url, additional_headers=None, open_timeout=None):
            conns.append((url, additional_headers, open_timeout))
            ws = FakeWS(stop, next(it, []), (conns, len(ws_frames)))
            wss.append(ws)
            return ws

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=fake_connect)), \
                patch("builtins.print") as mprint:
            toss_feed.run(state, stop, clock, codes=codes)
        prints = [str(c.args[0]) for c in mprint.call_args_list if c.args]
        return state, posts, conns, wss, prints

    def _wait(self, cond, timeout=10):
        deadline = time.time() + timeout
        while not cond():
            self.assertLess(time.time(), deadline, "timed out")
            time.sleep(0.01)

    def test_message_calls_update_alt(self):
        state, posts, conns, wss, prints = self._run(["005930"], [[_msg()]])
        self.assertEqual(state.calls,
                         [("005930", 104500, datetime(2026, 12, 24, 11, 42, 51, 916000))])
        url, headers, timeout = conns[0]
        self.assertEqual(url, "wss://openapi-ws.tossinvest.com/ws/v1")
        self.assertEqual(headers, {"Authorization": "Bearer T1"})
        self.assertEqual(timeout, 10)
        self.assertEqual(json.loads(wss[0].sent[0]),
                         [{"id": "1"}, {"type": "trade:kr", "codes": ["005930"]}])
        self.assertEqual(posts[0][0], "https://openapi.tossinvest.com/oauth2/token")
        self.assertEqual(posts[0][1], {"grant_type": "client_credentials", "client_id": "id",
                                       "client_secret": "sec"})
        self.assertEqual(posts[0][2], 10)
        self.assertFalse(any("T1" in p for p in prints))  # 토큰 값 출력 금지
        self.assertTrue(any("체결 1건" in p and "재접속 0회" in p for p in prints))

    def test_alnum_code_0039P0_accepted(self):
        state, *_ = self._run(["0039P0"], [[_msg(code="0039P0")]])
        self.assertEqual(state.calls,
                         [("0039P0", 104500, datetime(2026, 12, 24, 11, 42, 51, 916000))])

    def test_preopen_dropped(self):
        frames = [_msg(ts="2026-12-24T08:59:59+09:00"),
                  _msg(ts="2026-12-24T09:00:00+09:00")]
        state, *_ = self._run(["005930"], [frames])
        self.assertEqual(len(state.calls), 1)
        self.assertEqual(state.calls[0][2], datetime(2026, 12, 24, 9, 0, 0))

    def test_broken_frames_ignored(self):
        frames = ["not json", "[1, 2]", '{"type": "message", "topic": ',
                  '{"type": "message", "topic": "trade:kr:005930", "data": {}}',
                  '{"type": "message", "topic": "nope", "data": {"price": "1", "timestamp": "2026-12-24T11:42:51+09:00"}}',
                  '{"type": "weird"}',
                  _msg()]
        state, *_ = self._run(["005930"], [frames])
        self.assertEqual(len(state.calls), 1)
        self.assertEqual(state.calls[0][:2], ("005930", 104500))

    def test_no_keys_returns_at_once(self):
        stop = threading.Event()
        state = FakeState()
        with patch.dict(os.environ, {"TOSS_CLIENT_ID": "", "TOSS_CLIENT_SECRET": ""}), \
                patch.object(toss_feed.requests, "post") as mpost, \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=None)), \
                patch("builtins.print") as mprint:
            toss_feed.run(state, stop, FakeClock(datetime(2026, 12, 24, 11, 42, 52)),
                          codes=["005930"])
        mpost.assert_not_called()
        self.assertEqual(state.calls, [])
        self.assertEqual(mprint.call_count, 1)

    def test_250_codes_only_200(self):
        codes = [f"{i:06d}" for i in range(250)]
        sub = json.dumps({"type": "subscriptions", "subscribed": ["x"], "rejected": []})
        state, posts, conns, wss, prints = self._run(codes, [[sub], [sub]])
        self.assertEqual(len(conns), 2)
        self.assertEqual(len(posts), 1)  # 두 연결이 한 토큰 공유
        got = []
        for ws in wss:
            for m in ws.sent:
                got += json.loads(m)[1]["codes"]
        self.assertEqual(sorted(got), codes[:200])
        self.assertTrue(any("200종목만" in p for p in prints))

    def test_auth_revoked_two_conns_reissue_once(self):
        stop = threading.Event()
        state = FakeState()
        clock = FakeClock(datetime(2026, 12, 24, 11, 42, 52))
        codes = [f"{i:06d}" for i in range(150)]
        err = json.dumps({"type": "error", "error": {"code": "auth-revoked"}})
        posts, conns = [], []

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp(f"T{len(posts)}")

        def fake_connect(url, additional_headers=None, open_timeout=None):
            conns.append(additional_headers)
            return FakeWS(threading.Event(), [err], (conns, 2))  # stop 은 호출자가 건다

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=fake_connect)), \
                patch.object(toss_feed, "asyncio", FakeAsyncio()), \
                patch("builtins.print") as mprint:
            th = threading.Thread(target=toss_feed.run, args=(state, stop, clock),
                                  kwargs={"codes": codes}, daemon=True)
            th.start()
            self._wait(lambda: sum("auth-revoked" in str(c.args[0])
                                   for c in mprint.call_args_list if c.args) >= 2)
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 2)  # 첫 발급 + 재발급 1번
        self.assertEqual(conns[0], conns[1])  # 같은 토큰으로 시작

    def test_401_reissues_token(self):
        stop = threading.Event()
        state = FakeState()
        clock = FakeClock(datetime(2026, 12, 24, 11, 42, 52))
        posts, n = [], [0]

        class E401(Exception):
            def __init__(self):
                super().__init__("401")
                self.response = SimpleNamespace(status_code=401)

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp(f"T{len(posts)}")

        def fake_connect(url, additional_headers=None, open_timeout=None):
            n[0] += 1
            if n[0] == 1:
                raise E401()
            return FakeWS(stop, [_msg()])

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=fake_connect)), \
                patch.object(toss_feed, "asyncio", FakeAsyncio()), \
                patch("builtins.print"):
            th = threading.Thread(target=toss_feed.run, args=(state, stop, clock),
                                  kwargs={"codes": ["005930"]}, daemon=True)
            th.start()
            self._wait(lambda: len(state.calls) >= 1)
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 2)
        self.assertEqual(state.calls[0][:2], ("005930", 104500))

    def test_alt_link_order(self):
        codes = [f"{i:06d}" for i in range(150)]
        sub = json.dumps({"type": "subscriptions", "subscribed": ["x"], "rejected": []})
        state, *_ = self._run(codes, [[sub], [sub]])
        self.assertEqual(state.alt_calls[:2], [(0, False), (1, False)])
        self.assertEqual(sorted(state.alt_calls[2:]), [(0, True), (1, True)])

    def test_auth_revoked_sleeps_before_reconnect(self):
        stop = threading.Event()
        state = FakeState()
        clock = FakeClock(datetime(2026, 12, 24, 11, 42, 52))
        err = json.dumps({"type": "error", "error": {"code": "auth-revoked"}})
        posts = []

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp(f"T{len(posts)}")

        def fake_connect(url, additional_headers=None, open_timeout=None):
            return FakeWS(threading.Event(), [err])

        fake_aio = FakeSleepAsyncio()
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=fake_connect)), \
                patch.object(toss_feed, "asyncio", fake_aio), \
                patch("builtins.print"):
            th = threading.Thread(target=toss_feed.run, args=(state, stop, clock),
                                  kwargs={"codes": ["005930"]}, daemon=True)
            th.start()
            self._wait(lambda: any(s == 2 for s in fake_aio.sleeps))
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertIn(2, fake_aio.sleeps)
        self.assertIn((0, False), state.alt_calls)


if __name__ == "__main__":
    unittest.main()
