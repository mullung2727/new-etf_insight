"""toss_feed 단위 테스트 (가짜 websockets·requests·Session, 실제 네트워크 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_toss_feed
"""
import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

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
    def __init__(self, token, expires_in=None):
        self._token = token
        self._exp = expires_in

    def raise_for_status(self):
        pass

    def json(self):
        d = {"access_token": self._token}
        if self._exp is not None:
            d["expires_in"] = self._exp
        return d


class FakeSleepAsyncio:
    """toss_feed.asyncio 대용 — sleep 호출만 기록하고 바로 복귀."""

    def __init__(self):
        self.sleeps = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, s):
        self.sleeps.append(s)
        await asyncio.sleep(0)


class FakePriceResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"result": []}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"http {self.status_code}")

    def json(self):
        return self._body


class FakeSession:
    script = []
    calls = []
    default = None

    def get(self, url, headers=None, timeout=None):
        FakeSession.calls.append((url, headers, timeout, time.monotonic()))
        item = FakeSession.script.pop(0) if FakeSession.script else FakeSession.default
        if isinstance(item, Exception):
            raise item
        return item


def _msg(code="005930", px="104500", ts="2026-12-24T11:42:51.916+09:00"):
    return json.dumps({"type": "message", "topic": f"trade:kr:{code}",
                       "data": {"price": px, "volume": "10", "timestamp": ts,
                                "currency": "KRW"}})


def _row(code="005930", px="104500", ts="2026-12-24T11:42:51.916+09:00"):
    return {"symbol": code, "timestamp": ts, "lastPrice": px, "currency": "KRW"}


def _clock():
    return FakeClock(datetime(2026, 12, 24, 11, 42, 52))


class TossFeedTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._tokfile = Path(self._tmp.name) / "toss_token.json"
        self._p = patch.object(toss_feed, "_token_path", return_value=self._tokfile)
        self._p.start()
        toss_feed._MEM[0] = None
        toss_feed._MEM[1] = None
        toss_feed._LAST[0] = 0.0
        FakeSession.script = []
        FakeSession.calls = []
        FakeSession.default = FakePriceResp()

    def tearDown(self):
        self._p.stop()
        self._tmp.cleanup()

    def _seed(self, token="T0", ttl=86400):
        self._tokfile.write_text(json.dumps({"token": token, "expires_at": time.time() + ttl}),
                                 encoding="utf-8")

    def _run(self, codes, ws_frames, clock=None):
        """동기 실행 — FakeWS 가 frames 다 먹으면 stop 건다."""
        stop = threading.Event()
        state = FakeState()
        clock = clock or _clock()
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
        self.assertEqual(headers, {"Authorization": "Bearer " + "T1"})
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
            toss_feed.run(state, stop, _clock(), codes=["005930"])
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
        self._seed("T0")
        stop = threading.Event()
        state = FakeState()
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
                patch("builtins.print") as mprint:
            th = threading.Thread(target=toss_feed.run, args=(state, stop, _clock()),
                                  kwargs={"codes": codes}, daemon=True)
            th.start()
            self._wait(lambda: sum("auth-revoked" in str(c.args[0])
                                   for c in mprint.call_args_list if c.args) >= 2)
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 1)  # 파일 T0 재사용 + 재발급 1번
        self.assertEqual(conns[0], conns[1])  # 같은 토큰으로 시작

    def test_401_reissues_token(self):
        self._seed("T0")
        stop = threading.Event()
        state = FakeState()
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
                patch("builtins.print"):
            th = threading.Thread(target=toss_feed.run, args=(state, stop, _clock()),
                                  kwargs={"codes": ["005930"]}, daemon=True)
            th.start()
            self._wait(lambda: len(state.calls) >= 1)
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 1)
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
            th = threading.Thread(target=toss_feed.run, args=(state, stop, _clock()),
                                  kwargs={"codes": ["005930"]}, daemon=True)
            th.start()
            self._wait(lambda: any(s == 2 for s in fake_aio.sleeps))
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertIn(2, fake_aio.sleeps)
        self.assertIn((0, False), state.alt_calls)

    def test_token_file_reused_no_issue(self):
        self._seed("TF")
        with patch.object(toss_feed.requests, "post") as mpost:
            self.assertEqual(toss_feed._token_get("id", "sec"), "TF")
        mpost.assert_not_called()

    def test_token_expiring_reissues_and_saves(self):
        self._seed("TO", ttl=100)
        with patch.object(toss_feed.requests, "post",
                           return_value=FakeResp("TN", 3600)) as mpost:
            self.assertEqual(toss_feed._token_get("id", "sec"), "TN")
        self.assertEqual(mpost.call_count, 1)
        d = json.loads(self._tokfile.read_text(encoding="utf-8"))
        self.assertEqual(d["token"], "TN")
        self.assertAlmostEqual(d["expires_at"], time.time() + 3600, delta=60)

    def test_token_refresh_reuses_newer_file(self):
        self._seed("TN")
        with patch.object(toss_feed.requests, "post") as mpost:
            self.assertEqual(toss_feed._token_refresh("id", "sec", "TO"), "TN")
        mpost.assert_not_called()
        self.assertEqual(toss_feed._MEM[0], "TN")

    def test_token_concurrent_get_issues_once(self):
        def fake_post(url, data=None, timeout=None):
            time.sleep(0.2)
            return FakeResp("T1")

        with patch.object(toss_feed.requests, "post", side_effect=fake_post) as mpost:
            ths = [threading.Thread(target=lambda: toss_feed._token_get("id", "sec"))
                   for _ in range(2)]
            for t in ths:
                t.start()
            for t in ths:
                t.join(timeout=5)
        self.assertEqual(mpost.call_count, 1)
        d = json.loads(self._tokfile.read_text(encoding="utf-8"))
        self.assertAlmostEqual(d["expires_at"], time.time() + 86400, delta=60)

    def test_lock_waits_while_held(self):
        lp = toss_feed._lock_for(self._tokfile)
        out = []
        def hold():
            with toss_feed._locked(lp):
                time.sleep(0.3)
        t1 = threading.Thread(target=hold, daemon=True)
        t1.start()
        time.sleep(0.1)
        with toss_feed._locked(lp):
            out.append(1)
        t1.join(timeout=5)
        self.assertEqual(out, [1])

    def test_lock_timeout(self):
        lp = toss_feed._lock_for(self._tokfile)
        with toss_feed._locked(lp):
            with self.assertRaises(TimeoutError):
                with toss_feed._locked(lp, timeout=0.2):
                    pass

    def test_refresh_broken_file_failed_mem_issues(self):
        self._tokfile.write_text("xxx", encoding="utf-8")
        toss_feed._MEM[0], toss_feed._MEM[1] = "OLD", time.time() + 86400
        toss_feed._LAST[0] = 0.0
        with patch.object(toss_feed.requests, "post", return_value=FakeResp("TN")) as m:
            self.assertEqual(toss_feed._token_refresh("id", "sec", "OLD"), "TN")
        self.assertEqual(m.call_count, 1)

    def test_write_retry_issues_once(self):
        real, n = os.replace, [0]
        def fake(a, b):
            n[0] += 1
            if n[0] < 2:
                raise OSError("x")
            return real(a, b)
        with patch.object(toss_feed.os, "replace", side_effect=fake), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")) as m:
            self.assertEqual(toss_feed._token_get("id", "sec"), "T1")
        self.assertEqual((m.call_count, n[0]), (1, 2))

    def test_refresh_fail_continues(self):
        self._seed("T0")
        stop = threading.Event()
        state = FakeState()
        err = json.dumps({"type": "error", "error": {"code": "auth-revoked"}})
        conns = []
        def fake_connect(url, additional_headers=None, open_timeout=None):
            conns.append(1)
            if len(conns) == 1:
                return FakeWS(threading.Event(), [err])
            return FakeWS(stop, [_msg()])
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")), \
                patch.object(toss_feed, "_token_refresh", side_effect=RuntimeError("x")), \
                patch.object(toss_feed, "websockets", SimpleNamespace(connect=fake_connect)), \
                patch.object(toss_feed, "asyncio", FakeSleepAsyncio()), \
                patch("builtins.print"):
            th = threading.Thread(target=toss_feed.run, args=(state, stop, _clock()),
                                  kwargs={"codes": ["005930"]}, daemon=True)
            th.start()
            self._wait(lambda: len(state.calls) >= 1)
            stop.set()
            th.join(timeout=10)
        self.assertFalse(th.is_alive())
        self.assertGreaterEqual(len(conns), 2)
        self.assertIn((0, False), state.alt_calls)

    def test_poll_empty_is_failure(self):
        FakeSession.default = FakePriceResp(200, {"result": []})
        stop = threading.Event()
        state = FakeState()
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print"):
            th = self._poll(state, stop, ["005930"])
            th.start()
            self._wait(lambda: len(FakeSession.calls) >= 2)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(state.calls, [])
        self.assertIn((("poll", 0), False), state.alt_calls)
        self.assertNotIn((("poll", 0), True), state.alt_calls)

    def _poll(self, state, stop, codes, interval=0.05):
        return threading.Thread(target=toss_feed.poll, args=(state, stop, _clock()),
                                kwargs={"codes": codes, "interval": interval}, daemon=True)

    def test_poll_ok_and_dedup(self):
        FakeSession.default = FakePriceResp(200, {"result": [_row()]})
        stop = threading.Event()
        state = FakeState()
        posts = []

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp("T1")

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print") as mprint:
            th = self._poll(state, stop, ["005930"])
            th.start()
            self._wait(lambda: len(FakeSession.calls) >= 2)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 1)
        self.assertEqual(state.calls,
                         [("005930", 104500, datetime(2026, 12, 24, 11, 42, 51, 916000))])
        self.assertIn((("poll", 0), False), state.alt_calls)
        self.assertIn((("poll", 0), True), state.alt_calls)
        prints = [str(c.args[0]) for c in mprint.call_args_list if c.args]
        self.assertTrue(any("조회" in p and "실패" in p and "최대간격" in p for p in prints))
        self.assertFalse(any("T1" in p for p in prints))

    def test_poll_401_reissues(self):
        self._seed("T0")
        FakeSession.script = [FakePriceResp(401),
                              FakePriceResp(200, {"result": [_row()]})]
        FakeSession.default = FakePriceResp()
        stop = threading.Event()
        state = FakeState()
        posts = []

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp("T1")

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print"):
            th = self._poll(state, stop, ["005930"])
            th.start()
            self._wait(lambda: len(state.calls) >= 1)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 1)
        self.assertEqual(FakeSession.calls[0][1], {"Authorization": "Bearer " + "T0"})
        self.assertEqual(FakeSession.calls[1][1], {"Authorization": "Bearer " + "T1"})
        self.assertEqual(state.calls[0][:2], ("005930", 104500))

    def test_poll_429_waits(self):
        FakeSession.script = [FakePriceResp(429)]
        FakeSession.default = FakePriceResp(200, {"result": [_row()]})
        stop = threading.Event()
        state = FakeState()
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print"):
            th = self._poll(state, stop, ["005930"])
            th.start()
            self._wait(lambda: len(state.calls) >= 1 and len(FakeSession.calls) >= 2)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        gap = FakeSession.calls[1][3] - FakeSession.calls[0][3]
        self.assertGreaterEqual(gap, 0.9)
        self.assertIn((("poll", 0), False), state.alt_calls)

    def test_poll_error_continues_and_throttles_print(self):
        FakeSession.script = [ConnectionError("x"), ConnectionError("y")]
        FakeSession.default = FakePriceResp(200, {"result": [_row()]})
        stop = threading.Event()
        state = FakeState()
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print") as mprint:
            th = self._poll(state, stop, ["005930"])
            th.start()
            self._wait(lambda: len(state.calls) >= 1)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(state.calls), 1)
        prints = [str(c.args[0]) for c in mprint.call_args_list if c.args]
        self.assertEqual(sum("ConnectionError" in p for p in prints), 1)

    def test_poll_stop_fast(self):
        stop = threading.Event()
        state = FakeState()
        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", return_value=FakeResp("T1")), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print"):
            th = self._poll(state, stop, ["005930"], interval=0.5)
            th.start()
            time.sleep(0.2)
            t0 = time.monotonic()
            stop.set()
            th.join(timeout=2)
        self.assertFalse(th.is_alive())
        self.assertLess(time.monotonic() - t0, 2)

    def test_poll_650_trims_to_600(self):
        codes = [f"{i:06d}" for i in range(650)]
        stop = threading.Event()
        state = FakeState()
        posts = []

        def fake_post(url, data=None, timeout=None):
            posts.append(url)
            return FakeResp("T1")

        with patch.dict(os.environ, KEYS), \
                patch.object(toss_feed.requests, "post", side_effect=fake_post), \
                patch.object(toss_feed.requests, "Session", FakeSession), \
                patch("builtins.print") as mprint:
            th = self._poll(state, stop, codes)
            th.start()
            self._wait(lambda: len({c[0] for c in FakeSession.calls}) >= 3)
            stop.set()
            th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(posts), 1)
        got = set()
        for url, *_ in FakeSession.calls:
            got.update(url.split("symbols=")[1].split(","))
        self.assertEqual(got, set(codes[:600]))
        for i in range(3):
            self.assertIn((("poll", i), False), state.alt_calls)
        prints = [str(c.args[0]) for c in mprint.call_args_list if c.args]
        self.assertTrue(any("600종목만" in p for p in prints))


if __name__ == "__main__":
    unittest.main()
