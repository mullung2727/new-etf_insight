"""client.request — 429 재시도 백오프 + 전역 throttle 검증.

broker는 pytest 없음 → stdlib unittest.
    .venv/Scripts/python.exe -m unittest test_client

httpx.post / get_token / _config / time을 mock해 HTTP·실대기 없이 제어흐름만 본다.
"""
from __future__ import annotations

import copy
import ssl
import threading
import unittest
from unittest.mock import patch

import kiwoom.client as client
from kiwoom.client import KiwoomError


class _Cfg:
    rest_host = "https://api.test"


class FakeResp:
    def __init__(self, status: int, json_data=None, headers=None, text: str = ""):
        self.status_code = status
        self._json = json_data if json_data is not None else {"return_code": 0}
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        client._last_call = 0.0  # 전역 throttle 상태 격리
        client._WAITING.clear()
        self.sleeps: list[float] = []
        self._p = [
            patch.object(client, "_config", return_value=_Cfg()),
            patch.object(client, "get_token", return_value="tok"),
            patch.object(client.time, "sleep", side_effect=self.sleeps.append),
        ]
        for p in self._p:
            p.start()

    def tearDown(self) -> None:
        for p in self._p:
            p.stop()


class TestRetryOn429(_Base):
    def test_retries_then_succeeds(self):
        seq = [FakeResp(429), FakeResp(429), FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}

        def post(*a, **k):
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client.httpx, "post", side_effect=post):
            res = client.request("ka10001", "/ep", {})
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 3)                      # 2회 재시도 후 성공
        self.assertIn(0.2, self.sleeps)                      # 1차 백오프
        self.assertIn(0.4, self.sleeps)                      # 2차 백오프(지수)

    def test_honors_retry_after_header(self):
        seq = [FakeResp(429, headers={"retry-after": "1.5"}),
               FakeResp(200, {"return_code": 0})]
        calls = {"n": 0}

        def post(*a, **k):
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client.httpx, "post", side_effect=post):
            client.request("ka10001", "/ep", {})
        self.assertIn(1.5, self.sleeps)                      # 헤더값 우선

    def test_exhausts_retries_then_raises(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(429, text="rate limit")

        with patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError) as ctx:
                client.request("ka10001", "/ep", {})
        self.assertIn("HTTP 429", str(ctx.exception))
        self.assertEqual(calls["n"], client._MAX_RETRIES + 1)  # 최초1 + 재시도N


class TestThrottle(_Base):
    def test_enforces_min_interval(self):
        # 가짜 시계 + Condition.wait 모방 → 2번째 호출은 MIN_INTERVAL 만큼 대기
        now = [1000.0]
        waits: list = []

        def fake_wait(timeout=None):
            waits.append(timeout)
            if timeout:
                now[0] += timeout

        with patch.object(client, "_MIN_INTERVAL", 0.5), \
             patch.object(client.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(client._RATE_COND, "wait", side_effect=fake_wait), \
             patch.object(client.httpx, "post", return_value=FakeResp(200)):
            client.request("ka10001", "/ep", {})   # 1st: 간격 무한대 → 대기 없음
            client.request("ka10001", "/ep", {})   # 2nd: 간격 0 → throttle
        self.assertIn(0.5, waits)

    def test_first_call_no_throttle(self):
        with patch.object(client.time, "monotonic", return_value=5000.0), \
             patch.object(client._RATE_COND, "wait") as mock_wait, \
             patch.object(client.httpx, "post", return_value=FakeResp(200)):
            client.request("ka10001", "/ep", {})
        self.assertEqual(self.sleeps, [])          # 첫 콜은 대기 없음
        mock_wait.assert_not_called()

    def test_order_jumps_queue(self):
        with patch.object(client, "_MIN_INTERVAL", 0.1):
            client._last_call = client.time.monotonic() + 60
            passed: list[str] = []
            stamps: dict[str, float] = {}

            def run(name: str, is_order: bool) -> None:
                client._throttle(is_order)
                passed.append(name)
                stamps[name] = client.time.monotonic()

            def wait_for_queued(n: int) -> None:
                for _ in range(400):  # 최대 2초
                    if len(client._WAITING) >= n:
                        return
                    threading.Event().wait(0.005)

            queries = []
            for i in range(3):
                t = threading.Thread(target=run, args=(f"q{i}", False), daemon=True)
                queries.append(t)
                t.start()
                wait_for_queued(i + 1)
            order = threading.Thread(target=run, args=("order", True), daemon=True)
            order.start()
            wait_for_queued(4)
            self.assertEqual(len(client._WAITING), 4)
            with client._RATE_COND:
                client._last_call = client.time.monotonic()
                client._RATE_COND.notify_all()
            for t in queries + [order]:
                t.join(5)
            self.assertEqual(len(passed), 4)
            self.assertEqual(passed[0], "order")
            self.assertEqual(passed[1:], ["q0", "q1", "q2"])
            for a, b in zip(passed, passed[1:]):
                self.assertGreaterEqual(stamps[b] - stamps[a], 0.08)
            self.assertEqual(client._WAITING, [])

    def test_wait_error_cleans_up(self):
        client._last_call = client.time.monotonic()
        with patch.object(client._RATE_COND, "wait", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                client._throttle()
        self.assertEqual(client._WAITING, [])
        client._last_call = 0.0
        client._throttle()
        self.assertEqual(client._WAITING, [])

    def test_order_flag_by_api_id(self):
        cases = [("kt10000", True), ("ust20000", True),
                 ("kt00007", False), ("ust21070", False)]
        for api_id, expected in cases:
            with patch.object(client, "_throttle") as mock_throttle, \
                 patch.object(client.httpx, "post", return_value=FakeResp(200)):
                client.request(api_id, "/ep", {})
            mock_throttle.assert_called_once_with(expected)


class TestTransientRetry(_Base):
    def test_ka_502_retries_then_succeeds(self):
        seq = [FakeResp(502, text="bad gateway"),
               FakeResp(502, text="bad gateway"),
               FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}

        def post(*a, **k):
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            res = client.request("ka10004", "/ep", {})
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self.sleeps.count(0.3), 2)

    def test_ka_return_code_6_retries_then_succeeds(self):
        seq = [FakeResp(200, {"return_code": 6, "return_msg": "transient"}),
               FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}

        def post(*a, **k):
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            res = client.request("ka10075", "/ep", {})
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 2)

    def test_ka_502_exhausts_then_raises(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(502, text="bad gateway")

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError) as ctx:
                client.request("ka10004", "/ep", {})
        self.assertIn("HTTP 502", str(ctx.exception))
        self.assertEqual(calls["n"], 3)

    def test_kt_502_no_retry(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(502, text="bad gateway")

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("kt10000", "/ep", {})
        self.assertEqual(calls["n"], 1)

    def test_kt_return_code_6_no_retry(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(200, {"return_code": 6, "return_msg": "transient"})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("kt00007", "/ep", {})
        self.assertEqual(calls["n"], 1)


class TestAuthRetry(_Base):
    def test_ka10095_retries_then_succeeds(self):
        seq = [FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"}),
               FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}
        sent: list = []
        body = {"stk_cd": "005930"}
        want = [copy.deepcopy(body), copy.deepcopy(body)]

        def post(*a, **k):
            sent.append(copy.deepcopy(k.get("json")))
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            res = client.request("ka10095", "/ep", body)
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sent, want)

    def test_kt10000_retries_then_succeeds(self):
        seq = [FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"}),
               FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}
        sent: list = []
        body = {"stk_cd": "005930"}
        want = [copy.deepcopy(body), copy.deepcopy(body)]

        def post(*a, **k):
            sent.append(copy.deepcopy(k.get("json")))
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            res = client.request("kt10000", "/ep", body)
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sent, want)

    def test_ka10095_auth_then_transient_keeps_body(self):
        seq = [FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"}),
               FakeResp(200, {"return_code": 6, "return_msg": "transient"}),
               FakeResp(200, {"return_code": 0, "ok": 1})]
        calls = {"n": 0}
        sent: list = []
        body = {"stk_cd": "005930"}
        want = [copy.deepcopy(body), copy.deepcopy(body), copy.deepcopy(body)]

        def post(*a, **k):
            sent.append(copy.deepcopy(k.get("json")))
            r = seq[calls["n"]]
            calls["n"] += 1
            return r

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            res = client.request("ka10095", "/ep", body)
        self.assertEqual(res.data["ok"], 1)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sent, want)

    def test_persistent_8004_raises(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("ka10095", "/ep", {})
        self.assertEqual(calls["n"], 4)  # 최초1 + 재시도3

    def test_rc3_without_8004_no_retry(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(200, {"return_code": 3, "return_msg": "some other error"})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("ka10095", "/ep", {})
        self.assertEqual(calls["n"], 1)

    def test_kt10000_persistent_8004_raises_after_one_retry(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("kt10000", "/ep", {})
        self.assertEqual(calls["n"], 2)  # 최초1 + 재시도1

    def test_ust20000_persistent_8004_raises_after_one_retry(self):
        calls = {"n": 0}

        def post(*a, **k):
            calls["n"] += 1
            return FakeResp(200, {"return_code": 3, "return_msg": "인증에 실패했습니다[8004]"})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            with self.assertRaises(KiwoomError):
                client.request("ust20000", "/ep", {})
        self.assertEqual(calls["n"], 2)  # 최초1 + 재시도1


class TestSSLContextReuse(_Base):
    def test_reuses_module_ssl_context(self):
        seen: list = []

        def post(*a, **k):
            seen.append(k.get("verify"))
            return FakeResp(200, {"return_code": 0})

        with patch.object(client, "_MIN_INTERVAL", 0), \
             patch.object(client.httpx, "post", side_effect=post):
            client.request("ka10001", "/ep", {})
            client.request("ka10001", "/ep", {})
        self.assertEqual(len(seen), 2)
        for v in seen:
            self.assertIs(v, client._SSL_CONTEXT)
        self.assertIsInstance(client._SSL_CONTEXT, ssl.SSLContext)
        self.assertEqual(client._SSL_CONTEXT.verify_mode, ssl.CERT_REQUIRED)
        self.assertIs(client._SSL_CONTEXT.check_hostname, True)


if __name__ == "__main__":
    unittest.main()
