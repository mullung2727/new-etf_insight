"""호가·체결 리서치 녹화기 단위 테스트 (네트워크 없이).

Usage (from etl/):
    PYTHONPATH=. uv run python -m unittest tests.test_orderbook_research_recorder -v
"""
import asyncio
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, time as dt_time
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from scripts.run_orderbook_research_recorder import (
    BACKOFF,
    BrokerWatch,
    backoff,
    close_action,
    disk_ok,
    fresh_token,
    load_token,
    open_day_db,
    parse_real,
    pick_codes,
    read_cand_files,
    read_rebound_cand,
    rotate_if_short,
    run_recording,
    start_tags,
    watch_cand_path,
    with_etfs,
    _wait_backoff,
)

KST = ZoneInfo("Asia/Seoul")

FIXED_NOW = datetime(2026, 10, 13, 10, 0, tzinfo=KST)
_fixed_now = lambda: FIXED_NOW


def _ticking_now(after_calls):
    """호출 after_calls 번째까지는 FIXED_NOW, 그 뒤부터는 20:00(녹화 창 종료)."""
    calls = {"n": 0}

    def _now():
        calls["n"] += 1
        if calls["n"] > after_calls:
            return datetime(2026, 10, 13, 20, 0, tzinfo=KST)
        return FIXED_NOW

    return _now

LOGIN_OK = {"trnm": "LOGIN", "return_code": 0, "return_msg": "ok"}
REG_OK = {"trnm": "REG", "return_code": 0, "return_msg": "ok"}
REMOVE_OK = {"trnm": "REMOVE", "return_code": 0, "return_msg": "ok"}

TRADE_VALUES = {
    "20": "090001", "10": "-1722000", "15": "-3",
    "13": "+12345", "27": "+1723000", "28": "-1722000",
}


def _book_values(**over):
    vals = {"21": "090002"}
    for i in range(1, 11):
        vals[str(40 + i)] = str(1750000 + i * 100)
        vals[str(50 + i)] = str(1749000 - i * 100)
        vals[str(60 + i)] = str(100 + i)
        vals[str(70 + i)] = str(200 + i)
    vals["121"] = "1000"
    vals["125"] = "2000"
    vals.update(over)
    return vals


async def _no_sleep(sec):
    return None


class FakeWs:
    """send로 받은 LOGIN/REG/REMOVE 요청에 그때 응답을 큐에 넣고 async for로 내보낸다.

    실제 키움처럼 요청 뒤에 응답하므로, 녹화기 Session._request가 Future를
    등록하기 전에 응답이 먼저 도착해 버려지는 일이 없다.
    frames로 미리 넣어둔 REAL 등은 요청 응답과 섞여 순서대로 나간다.
    응답을 다 내보낸 뒤에는 hang=False면 async for가 끝나 close_code로
    닫힌 것으로, hang=True면 닫히지 않고 대기한다(REG 응답 후 동작 선택).
    """

    def __init__(self, frames=(), close_code=1006, close_reason="", hang=False):
        self._queue = asyncio.Queue()
        for f in frames:
            self._queue.put_nowait(f if isinstance(f, str) else json.dumps(f))
        self.sent: list = []
        self.close_code = close_code
        self.close_reason = close_reason
        self.close_called = False
        self.hang = hang
        self._release = asyncio.Event()
        self._reg_answered = False

    async def send(self, data):
        self.sent.append(data)
        try:
            m = json.loads(data) if isinstance(data, str) else {}
        except ValueError:
            m = {}
        if isinstance(m, dict) and m.get("trnm") in ("LOGIN", "REG", "REMOVE"):
            self._queue.put_nowait(json.dumps(
                {"trnm": m["trnm"], "return_code": 0, "return_msg": "ok"}))
            if m.get("trnm") == "REG":
                self._reg_answered = True

    async def close(self):
        self.close_called = True
        self._release.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._queue.empty():
            return self._queue.get_nowait()
        if not self._reg_answered:
            get_task = asyncio.ensure_future(self._queue.get())
            rel_task = asyncio.ensure_future(self._release.wait())
            done, pending = await asyncio.wait(
                [get_task, rel_task],
                return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if get_task in done and not get_task.cancelled():
                return get_task.result()
            raise StopAsyncIteration
        if self.hang:
            get_task = asyncio.ensure_future(self._queue.get())
            rel_task = asyncio.ensure_future(self._release.wait())
            done, pending = await asyncio.wait(
                [get_task, rel_task],
                return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if get_task in done and not get_task.cancelled():
                try:
                    return get_task.result()
                except asyncio.CancelledError:
                    pass
        raise StopAsyncIteration


class FakeWatch:
    def __init__(self, connected=True, lost_after=None, drops=0):
        self._connected = connected
        self.lost_after = lost_after
        self.drops = drops
        self.forced = False
        self._calls = 0
        self.stopped = False

    def is_connected(self):
        return self._connected

    def wait_connected(self, timeout):
        return self._connected

    def disconnect_count(self):
        return self.drops

    def sse_lost(self):
        self._calls += 1
        if self.forced:
            return True
        return self.lost_after is not None and self._calls > self.lost_after

    def stop(self):
        self.stopped = True


def _reg_frames(wss):
    out = []
    for ws in wss:
        for raw in ws.sent:
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if isinstance(m, dict) and m.get("trnm") == "REG":
                out.append(m)
    return out


def _remove_frames(wss):
    out = []
    for ws in wss:
        for raw in ws.sent:
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if isinstance(m, dict) and m.get("trnm") == "REMOVE":
                out.append(m)
    return out


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


class ParseRealCase(_TmpCase):
    def test_0b_example(self):
        msg = {"trnm": "REAL", "data": [{"type": "0B", "item": "005930", "values": dict(TRADE_VALUES)}]}
        tr, bk = parse_real(msg, 123)
        self.assertEqual(tr, [(123, "005930", 90001, 1722000, -3, 12345, 1723000, 1722000)])
        self.assertEqual(bk, [])

    def test_0d_values(self):
        msg = {"trnm": "REAL", "data": [{"type": "0D", "item": "005930",
                                         "values": _book_values(**{"41": "+1750000", "51": "-1749000",
                                                                     "61": "", "62": " 0"})}]}
        tr, bk = parse_real(msg, 7)
        self.assertEqual(tr, [])
        self.assertEqual(len(bk), 1)
        b = bk[0]
        self.assertEqual((b[0], b[1], b[2]), (7, "005930", 90002))
        self.assertEqual(b[3], 1750000)  # ap1
        self.assertEqual(b[13], 1749000)  # bp1
        self.assertIsNone(b[23])  # aq1 빈 값
        self.assertEqual(b[24], 0)  # aq2 " 0"
        self.assertEqual(len(b), 45)

    def test_unknown_type_skipped(self):
        msg = {"trnm": "REAL", "data": [
            {"type": "XX", "item": "005930", "values": {"20": "090001"}},
            {"type": "0B", "values": {"20": "090001"}},  # item 없음
            {"type": "0B", "item": "005930", "values": "nope"},  # values 비dict
        ]}
        tr, bk = parse_real(msg, 1)
        self.assertEqual((tr, bk), ([], []))


class PickCodesCase(_TmpCase):
    def _make(self, rows):
        p = self.tmp / "watchlist.sqlite3"
        con = sqlite3.connect(p)
        try:
            con.execute("CREATE TABLE intraday_ranking (date TEXT, rank INTEGER, ticker TEXT,"
                        " name TEXT, volume INTEGER, close INTEGER)")
            con.executemany("INSERT INTO intraday_ranking VALUES (?,?,?,?,?,?)", rows)
            con.commit()
        finally:
            con.close()
        return p

    def test_yesterday_top30_no_future(self):
        rows = [(f"20261012", r, f"{r:06d}", f"n{r}", 100, 1000) for r in range(1, 36)]
        rows += [(f"20261013", r, f"9{r:05d}"[:6], f"m{r}", 999, 9999) for r in range(1, 31)]
        p = self._make(rows)
        src, codes = pick_codes(p, "20261013")
        self.assertEqual(src, "20261012")
        self.assertEqual(codes, [f"{r:06d}" for r in range(1, 31)])
        self.assertNotIn("20261013", [src])

    def test_too_old(self):
        rows = [("20261007", r, f"{r:06d}", "n", 1, 1) for r in range(1, 6)]
        p = self._make(rows)
        self.assertEqual(pick_codes(p, "20261013"), (None, []))

    def test_missing_db_creates_nothing(self):
        p = self.tmp / "watchlist.sqlite3"
        self.assertEqual(pick_codes(p, "20261013"), (None, []))
        self.assertFalse(p.exists())

    def test_bad_codes_filtered(self):
        rows = [("20261012", 1, "ABC", "n", 1, 1), ("20261012", 2, "005930", "n", 1, 1),
                ("20261012", 3, "0010F0", "n", 1, 1), ("20261012", 4, "0220W0", "n", 1, 1),
                ("20261012", 5, "00593", "n", 1, 1), ("20261012", 6, "abc123", "n", 1, 1)]
        p = self._make(rows)
        src, codes = pick_codes(p, "20261012")
        # today=20261012 → date<today 최신은 없음
        self.assertEqual((src, codes), (None, []))
        src, codes = pick_codes(p, "20261013")
        self.assertEqual((src, codes), ("20261012", ["005930", "0010F0", "0220W0"]))
        self.assertIn("0010F0", codes)
        self.assertNotIn("00593", codes)
        self.assertNotIn("abc123", codes)

    def test_with_etfs_appends_six(self):
        self.assertEqual(
            with_etfs(["005930"]),
            ["005930", "069500", "122630", "114800", "229200", "233740", "251340"],
        )
        self.assertEqual(len(with_etfs(["005930"])), 7)

    def test_with_etfs_no_duplicate(self):
        res = with_etfs(["122630", "005930"])
        self.assertEqual(res.count("122630"), 1)
        self.assertEqual(len(res), 7)
        self.assertEqual(res[:2], ["122630", "005930"])

    def test_run_no_ranking_still_records_etfs(self):
        import scripts.run_orderbook_research_recorder as rec

        class _FixedDT(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 11, 9, 8, 0, tzinfo=ZoneInfo("Asia/Seoul"))

        with tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(rec, "datetime", _FixedDT),
                mock.patch.object(rec, "trading_day_status", return_value=(True, "")),
                mock.patch.object(rec, "pick_codes", return_value=(None, [])),
                mock.patch.object(rec, "notify") as notify_m,
                mock.patch.object(rec, "disk_ok", return_value=False),
                mock.patch.object(rec, "OUT_DIR", Path(td)),
                mock.patch.object(rec, "with_etfs", wraps=rec.with_etfs) as with_etfs_m,
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    res = rec._run("20261109", "20261109")
        self.assertEqual(res, 3)
        with_etfs_m.assert_called_once_with([])
        first_msg = notify_m.call_args_list[0][0][0]
        last_msg = notify_m.call_args_list[-1][0][0]
        self.assertIn("종목 없음", first_msg)
        self.assertIn("ETF만 녹화", first_msg)
        self.assertIn("disk_low", last_msg)


class LoadTokenCase(_TmpCase):
    def _root(self, cache):
        root = self.tmp / "root"
        (root / "broker").mkdir(parents=True)
        if cache is not None:
            (root / "broker" / ".token_cache.us.json").write_text(json.dumps(cache), encoding="utf-8")
        return root

    def test_expired(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 1000})
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            self.assertEqual(load_token(root, 2000), (None, None, "expired"))

    def test_env_mismatch(self):
        root = self._root({"env": "real", "token": "t", "expires_at": 10**12})
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            self.assertEqual(load_token(root, 0), (None, None, "env_mismatch"))

    def test_unreadable(self):
        root = self._root(None)
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            self.assertEqual(load_token(root, 0), (None, None, "cache_unreadable"))

    def test_ok_no_token_on_stdout(self):
        root = self._root({"env": "paper", "token": "SECRET-TOKEN-XYZ", "expires_at": 10**12})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            with contextlib.redirect_stdout(buf):
                url, token, why = load_token(root, 0)
        self.assertEqual(why, "ok")
        self.assertEqual(token, "SECRET-TOKEN-XYZ")
        self.assertTrue(url.startswith("wss://"))
        self.assertNotIn("SECRET-TOKEN-XYZ", buf.getvalue())


    def test_legacy_cache_ignored(self):
        root = self.tmp / "root"
        (root / "broker").mkdir(parents=True)
        (root / "broker" / ".token_cache.json").write_text(
            json.dumps({"env": "paper", "token": "t", "expires_at": 10**12}),
            encoding="utf-8")
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            self.assertEqual(load_token(root, 0), (None, None, "cache_unreadable"))


class FreshTokenCase(_TmpCase):
    def _root(self, cache):
        root = self.tmp / "root"
        (root / "broker").mkdir(parents=True)
        if cache is not None:
            (root / "broker" / ".token_cache.us.json").write_text(json.dumps(cache), encoding="utf-8")
        return root

    def test_expired_refresh_then_ok(self):
        root = self._root({"env": "paper", "token": "old", "expires_at": 1000})
        calls = []

        def _refresh():
            calls.append(1)
            (root / "broker" / ".token_cache.us.json").write_text(
                json.dumps({"env": "paper", "token": "new", "expires_at": 10**12}),
                encoding="utf-8")

        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ws_url, token, why = fresh_token(root, now_fn=lambda: 2000, refresh_fn=_refresh)
        self.assertEqual((token, why), ("new", "ok"))
        self.assertTrue(ws_url.startswith("wss://"))
        self.assertEqual(len(calls), 1)

    def test_still_expired_after_refresh(self):
        root = self._root({"env": "paper", "token": "old", "expires_at": 1000})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            r = fresh_token(root, now_fn=lambda: 2000, refresh_fn=lambda: calls.append(1))
        self.assertEqual(r, (None, None, "expired"))
        self.assertEqual(len(calls), 1)

    def test_ok_no_refresh(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 10**12})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ws_url, token, why = fresh_token(root, now_fn=lambda: 0, refresh_fn=lambda: calls.append(1))
        self.assertEqual((token, why), ("t", "ok"))
        self.assertEqual(calls, [])

    def test_refresh_error_swallowed(self):
        root = self._root({"env": "paper", "token": "old", "expires_at": 1000})

        def _boom():
            raise RuntimeError("broker down")

        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            r = fresh_token(root, now_fn=lambda: 2000, refresh_fn=_boom)
        self.assertEqual(r, (None, None, "expired"))

    def test_cache_unreadable_refresh_then_ok(self):
        root = self._root(None)
        calls = []

        def _refresh():
            calls.append(1)
            (root / "broker" / ".token_cache.us.json").write_text(
                json.dumps({"env": "paper", "token": "new", "expires_at": 10**12}),
                encoding="utf-8")

        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ws_url, token, why = fresh_token(root, now_fn=lambda: 0, refresh_fn=_refresh)
        self.assertEqual((token, why), ("new", "ok"))
        self.assertTrue(ws_url.startswith("wss://"))
        self.assertEqual(len(calls), 1)

    def test_env_mismatch_no_refresh(self):
        root = self._root({"env": "real", "token": "t", "expires_at": 10**12})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            r = fresh_token(root, now_fn=lambda: 0, refresh_fn=lambda: calls.append(1))
        self.assertEqual(r, (None, None, "env_mismatch"))
        self.assertEqual(calls, [])


class RotateIfShortCase(_TmpCase):
    def _root(self, cache):
        root = self.tmp / "root"
        (root / "broker").mkdir(parents=True)
        if cache is not None:
            (root / "broker" / ".token_cache.us.json").write_text(json.dumps(cache), encoding="utf-8")
        return root

    def test_short_expiry_rotates(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 5000})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ok = rotate_if_short(root, 1000, 10000, rotate_fn=lambda: calls.append(1))
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)

    def test_long_expiry_skips(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 10000 + 86400})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ok = rotate_if_short(root, 1000, 10000, rotate_fn=lambda: calls.append(1))
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_expired_cache_skips(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 1000})
        calls = []
        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            ok = rotate_if_short(root, 2000, 10000, rotate_fn=lambda: calls.append(1))
        self.assertFalse(ok)
        self.assertEqual(calls, [])

    def test_rotate_error_swallowed(self):
        root = self._root({"env": "paper", "token": "t", "expires_at": 5000})

        def _boom():
            raise RuntimeError("broker down")

        with mock.patch.dict(os.environ, {"KIWOOM_ENV": "paper"}):
            self.assertFalse(rotate_if_short(root, 1000, 10000, rotate_fn=_boom))


class CloseBackoffCase(unittest.TestCase):
    def test_close_action(self):
        self.assertEqual(close_action(1000, 0), "stop_kicked")
        self.assertEqual(close_action(1006, 0), "reconnect")
        self.assertEqual(close_action(1006, 20), "stop_limit")
        self.assertEqual(close_action(1000, 0, token_expired=True), "reconnect")
        self.assertEqual(close_action(1000, 20, token_expired=True), "stop_limit")

    def test_backoff(self):
        self.assertEqual([backoff(i) for i in range(6)], [5, 10, 20, 60, 60, 60])
        self.assertEqual(len(BACKOFF), 4)


class LoopCase(_TmpCase):
    def _run(self, **kw):
        kw.setdefault("sleep_fn", _no_sleep)
        kw.setdefault("now_fn", _fixed_now)
        kw.setdefault("token_expired_fn", lambda: False)  # 기본 False — 실제 캐시를 읽지 않게
        with mock.patch("asyncio.sleep", _no_sleep):
            return asyncio.run(run_recording(**kw))

    def _db_counts(self, db):
        con = sqlite3.connect(db)
        try:
            t = con.execute("SELECT COUNT(*) FROM trade").fetchone()[0]
            b = con.execute("SELECT COUNT(*) FROM book").fetchone()[0]
            g = con.execute("SELECT conn, start_rt, end_rt, reason FROM gaps").fetchall()
        finally:
            con.close()
        return t, b, g

    def test_a_broker_disconnected_keeps_recording(self):
        ws = FakeWs(frames=[LOGIN_OK, REG_OK], hang=True)
        connects = []
        async def _connect(url):
            connects.append(url)
            return ws
        watch = FakeWatch(connected=True, drops=2)
        notify_m = mock.Mock()
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        notify_fn=notify_m, out_dir=self.tmp,
                        now_fn=_ticking_now(5))
        self.assertEqual(len(connects), 1)  # 키움 재접속 0
        self.assertEqual(res["reason"], "window_end")  # broker 끊김은 종료 사유가 아님
        self.assertEqual(res["broker_drops"], 2)
        notify_m.assert_not_called()

    def test_b_kicked_1000(self):
        ws = FakeWs(frames=[LOGIN_OK, REG_OK], close_code=1000, close_reason="Bye")
        connects = []
        async def _connect(url):
            connects.append(url)
            return ws
        watch = FakeWatch(connected=True)
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        notify_fn=mock.Mock(), out_dir=self.tmp)
        self.assertEqual(len(connects), 1)
        self.assertEqual(res["reason"], "stop_kicked")

    def test_b2_expired_1000_reconnects(self):
        wss = []
        async def _connect(url):
            # 첫 연결: LOGIN·REG 응답 후 1000으로 닫힘, 두 번째: 응답 후 hang
            ws = FakeWs(close_code=1000, hang=(len(wss) == 1))
            wss.append(ws)
            return ws
        watch = FakeWatch(connected=True)
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        token_expired_fn=lambda: True,
                        notify_fn=mock.Mock(), out_dir=self.tmp,
                        now_fn=_ticking_now(8))
        self.assertGreaterEqual(len(wss), 2)  # 만료 1000은 밀려남이 아니라 재접속
        self.assertNotEqual(res["reason"], "stop_kicked")

    def test_c_limit_1006(self):
        connects = []
        async def _connect(url):
            connects.append(url)
            return FakeWs(frames=[], close_code=1006)
        watch = FakeWatch(connected=True)
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        notify_fn=mock.Mock(), out_dir=self.tmp)
        self.assertEqual(len(connects), 21)  # 최초 1 + 재접속 20
        self.assertEqual(res["reason"], "stop_limit")
        self.assertEqual(res["reconnects"], 20)
        _, _, gaps = self._db_counts(db)
        self.assertTrue(gaps)  # gaps 행 기록됨

    def test_d_reconnect_reregisters(self):
        wss = []
        async def _connect(url):
            # 첫 연결: LOGIN·REG 응답 후 1006으로 닫힘, 두 번째: 응답 후 hang
            ws = FakeWs(close_code=1006, hang=(len(wss) == 1))
            orig_send = ws.send
            async def _send(data):
                await orig_send(data)
                try:
                    m = json.loads(data) if isinstance(data, str) else {}
                except ValueError:
                    m = {}
                if isinstance(m, dict) and m.get("trnm") == "REG" and len(_reg_frames(wss)) >= 2:
                    watch.forced = True
            ws.send = _send
            wss.append(ws)
            return ws
        watch = FakeWatch(connected=True)
        token_calls = []
        def _token():
            token_calls.append(1)
            return ("ws://fake", "tok", "ok")
        notify_m = mock.Mock()
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect, load_token_fn=_token,
                        notify_fn=notify_m, out_dir=self.tmp)
        self.assertEqual(len(_reg_frames(wss)), 2)  # REG 2번 전송
        self.assertEqual(len(token_calls), 2)  # 재접속 시 토큰 다시 읽음
        _, _, gaps = self._db_counts(db)
        rows = [g for g in gaps if g[3] == "close_1006"]
        self.assertEqual(len(rows), 1)
        self.assertLess(rows[0][1], rows[0][2])  # start_rt < end_rt
        self.assertEqual(res["reason"], "broker_sse_lost")
        notify_m.assert_called_once()

    def test_e_no_broker_no_connect(self):
        connects = []
        async def _connect(url):
            connects.append(url)
            return FakeWs(frames=[LOGIN_OK, REG_OK], hang=True)
        watch = FakeWatch(connected=False)
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        notify_fn=mock.Mock(), out_dir=self.tmp)
        self.assertEqual(connects, [])
        self.assertFalse(db.exists())

    def test_f_disk_low_no_start(self):
        connects = []
        async def _connect(url):
            connects.append(url)
            return FakeWs(frames=[LOGIN_OK, REG_OK], hang=True)
        watch = FakeWatch(connected=True)
        db = self.tmp / "day.sqlite3"
        res = self._run(date="20261013", codes=["005930"], db_path=db, watch=watch,
                        connect_fn=_connect,
                        load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                        notify_fn=mock.Mock(), out_dir=self.tmp,
                        disk_ok_fn=lambda p: False)
        self.assertEqual(connects, [])
        self.assertEqual(res["reason"], "disk_low")


class WaitBackoffCase(unittest.TestCase):
    def test_broker_disconnect_does_not_stop_backoff(self):
        watch = FakeWatch(connected=True, drops=3)
        stop = asyncio.run(_wait_backoff(3, watch, _no_sleep, _fixed_now, dt_time(20, 0)))
        self.assertIsNone(stop)


class StoreCase(_TmpCase):
    def test_append_same_day(self):
        real_t = {"trnm": "REAL", "data": [{"type": "0B", "item": "005930", "values": dict(TRADE_VALUES)}]}
        real_b = {"trnm": "REAL", "data": [{"type": "0D", "item": "005930", "values": _book_values()}]}
        made = []
        def _factory():
            ws = FakeWs(frames=[LOGIN_OK, REG_OK, real_t, real_b], hang=True)
            made.append(ws)
            return ws
        async def _connect(url):
            return _factory()
        for _ in range(2):  # 같은 날 재실행
            watch = FakeWatch(connected=True, lost_after=3)
            db = self.tmp / "orderbook_raw_20261013.sqlite3"
            with mock.patch("asyncio.sleep", _no_sleep):
                res = asyncio.run(run_recording(
                    date="20261013", codes=["005930"], db_path=db, watch=watch,
                    connect_fn=_connect,
                    load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                    notify_fn=mock.Mock(), out_dir=self.tmp, sleep_fn=_no_sleep, now_fn=_fixed_now))
            self.assertEqual(res["reason"], "broker_sse_lost")
        con = sqlite3.connect(db)
        try:
            t = con.execute("SELECT COUNT(*) FROM trade").fetchone()[0]
            b = con.execute("SELECT COUNT(*) FROM book").fetchone()[0]
            row = con.execute("SELECT rt, code, t, price, qty, cum_vol, ask1, bid1 FROM trade"
                              " ORDER BY rowid LIMIT 1").fetchone()
        finally:
            con.close()
        self.assertEqual((t, b), (2, 2))  # 기존 행 유지 + 이어쓰기
        self.assertEqual(row[1:], ("005930", 90001, 1722000, -3, 12345, 1723000, 1722000))


class _FakeSSE:
    """BrokerWatch SSE 가짜 응답 (네트워크 없이 context manager 흉내)."""

    def __init__(self, lines=()):
        self._lines = list(lines)

    def raise_for_status(self):
        pass

    def iter_lines(self, decode_unicode=True):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, resp):
        self._resp = resp

    def get(self, *args, **kwargs):
        return self._resp


class BrokerWatchCase(unittest.TestCase):
    def _start(self, lines, state_fn):
        resp = _FakeSSE(lines)
        patcher = mock.patch(
            "scripts.run_orderbook_research_recorder.requests.Session",
            return_value=_FakeSession(resp),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        w = BrokerWatch(state_fn=state_fn)
        w.start()
        w.join(timeout=5)
        self.addCleanup(lambda: (w.stop(), w.join(timeout=5)))
        return w

    def test_open_connected_true(self):
        w = self._start([], lambda: {"connected": True})
        self.assertTrue(w.wait_connected(1))

    def test_open_connected_false(self):
        w = self._start([], lambda: {"connected": False})
        self.assertFalse(w.wait_connected(1))
        self.assertTrue(w.sse_lost())

    def test_state_error_marks_lost(self):
        def _boom():
            raise RuntimeError("no broker")

        w = self._start([], _boom)
        self.assertTrue(w.sse_lost())

    def test_disconnected_event(self):
        w = self._start(['data: {"channel": "system", "payload": {"type": "disconnected"}}'], lambda: {"connected": True})
        self.assertEqual(w.disconnect_count(), 1)

    def test_disconnected_events_counted(self):
        w = self._start([
            'data: {"channel": "system", "payload": {"type": "disconnected"}}',
            'data: {"channel": "system", "payload": {"type": "disconnected"}}',
        ], lambda: {"connected": True})
        self.assertEqual(w.disconnect_count(), 2)

    def test_connected_event_ignored(self):
        w = self._start(['data: {"channel": "system", "payload": {"type": "connected"}}'], lambda: {"connected": True})
        self.assertEqual(w.disconnect_count(), 0)

    def test_bare_type_ignored(self):
        w = self._start(['data: {"type":"disconnected"}'], lambda: {"connected": True})
        self.assertEqual(w.disconnect_count(), 0)

    def test_stream_end_marks_lost(self):
        w = self._start([], lambda: {"connected": True})
        self.assertTrue(w.sse_lost())


class CodesTableCase(_TmpCase):
    def test_codes_table_created(self):
        db = self.tmp / "day.sqlite3"
        con = open_day_db(db)
        try:
            cols = [r[1] for r in con.execute('PRAGMA table_info("codes")')]
        finally:
            con.close()
        self.assertEqual(cols, ["code", "tag", "added_rt"])


class StartTagsCase(unittest.TestCase):
    def test_start_tags_vol30_etf_overlap(self):
        self.assertEqual(
            start_tags(["069500", "005930"]),
            [("069500", "vol30"), ("005930", "vol30"), ("069500", "etf"),
             ("122630", "etf"), ("114800", "etf"), ("229200", "etf"),
             ("233740", "etf"), ("251340", "etf")],
        )


class ReadReboundCandCase(_TmpCase):
    def test_read_rebound_cand(self):
        p = self.tmp / "c.csv"
        p.write_text("code,src\n005930,H\n000660,F\n035720,V3\n", encoding="utf-8")
        self.assertEqual(
            read_rebound_cand(p),
            [("005930", "rebound_H"), ("000660", "rebound_F"), ("035720", "rebound_V3")],
        )
        self.assertEqual(read_rebound_cand(self.tmp / "nope.csv"), [])
        bad_h = self.tmp / "bad_h.csv"
        bad_h.write_text("ticker,src\n005930,H\n", encoding="utf-8")
        self.assertEqual(read_rebound_cand(bad_h), [])
        bad_r = self.tmp / "bad_r.csv"
        bad_r.write_text(
            "code,src\nABC,H\n00593,H\nabc123,H\n005930,X\n005930,Z\n005930,H\n",
            encoding="utf-8",
        )
        self.assertEqual(read_rebound_cand(bad_r), [("005930", "rebound_H")])
        bom = self.tmp / "bom.csv"
        bom.write_bytes(b"\xef\xbb\xbfcode,src\n005930,H\n")
        self.assertEqual(read_rebound_cand(bom), [("005930", "rebound_H")])
        dup = self.tmp / "dup.csv"
        dup.write_text(
            "code,src\n005930,H\n005930,H\n000660,F\n005930,H\n",
            encoding="utf-8",
        )
        self.assertEqual(
            read_rebound_cand(dup),
            [("005930", "rebound_H"), ("000660", "rebound_F")],
        )

    def test_read_rebound_cand_early_rev(self):
        p = self.tmp / "w.csv"
        p.write_text("code,src\n005930,EARLY\n000660,REV\n035720,X\n", encoding="utf-8")
        self.assertEqual(
            read_rebound_cand(p),
            [("005930", "rebound_EARLY"), ("000660", "rebound_REV")],
        )

    def test_read_cand_files(self):
        a = self.tmp / "a.csv"
        b = self.tmp / "b.csv"
        a.write_text("code,src\n005930,H\n000660,REV\n", encoding="utf-8")
        b.write_text("code,src\n000660,REV\n035720,EARLY\n", encoding="utf-8")
        self.assertEqual(
            read_cand_files([a, self.tmp / "nope.csv"]),
            [("005930", "rebound_H"), ("000660", "rebound_REV")],
        )
        self.assertEqual(
            read_cand_files([a, b]),
            [("005930", "rebound_H"), ("000660", "rebound_REV"),
             ("035720", "rebound_EARLY")],
        )

    def test_watch_cand_path(self):
        self.assertEqual(
            watch_cand_path(self.tmp, "20261013"),
            self.tmp / "rebound_watch_20261013.csv",
        )


class CandLoopCase(_TmpCase):
    def _run(self, **kw):
        kw.setdefault("sleep_fn", _no_sleep)
        kw.setdefault("now_fn", _fixed_now)
        kw.setdefault("token_expired_fn", lambda: False)
        with mock.patch("asyncio.sleep", _no_sleep):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                return asyncio.run(run_recording(**kw))

    def _codes_rows(self, db):
        con = sqlite3.connect(db)
        try:
            return sorted(con.execute("SELECT code, tag FROM codes").fetchall())
        finally:
            con.close()

    def test_cand_added_without_duplicate_reg(self):
        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{a},V3\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(5),
            tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
        )
        self.assertEqual(res["reason"], "window_end")
        regs = _reg_frames(wss)
        self.assertGreaterEqual(len(regs), 2)
        self.assertEqual(regs[0]["data"][0]["item"], [a])
        self.assertEqual(regs[1]["data"][0]["item"], [b])
        self.assertEqual(
            self._codes_rows(db),
            sorted([(a, "vol30"), (a, "rebound_V3"), (b, "rebound_F")]),
        )
        self.assertEqual(res["added"], 1)

    def test_cand_reread_idempotent(self):
        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{a},V3\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(10),
            tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
        )
        self.assertEqual(res["reason"], "window_end")
        self.assertEqual(len(_reg_frames(wss)), 2)
        self.assertEqual(
            self._codes_rows(db),
            sorted([(a, "vol30"), (a, "rebound_V3"), (b, "rebound_F")]),
        )
        self.assertEqual(res["added"], 1)

    def test_reconnect_reregisters_added(self):
        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        real_sleep = asyncio.sleep  # _run 이 asyncio.sleep 을 _no_sleep 으로 가리므로 미리 보관

        async def _sleep(sec):
            await real_sleep(0)  # recv task 가 닫힘을 처리할 차례를 준다
            if len(wss) == 1 and not wss[0].close_called and len(_reg_frames(wss)) >= 2:
                # 추가 REG([b])가 첫 ws 에 나간 뒤 서버 종료 흉내 → recv 끝·close_code 1006
                await wss[0].close()
                await real_sleep(0)
            return None

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(30), sleep_fn=_sleep,
            tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
        )
        self.assertGreaterEqual(len(wss), 2)
        regs = _reg_frames(wss)
        self.assertGreaterEqual(len(regs), 3)
        last_items = regs[-1]["data"][0]["item"]
        self.assertIn(a, last_items)
        self.assertIn(b, last_items)
        self.assertIn((b, "rebound_F"), self._codes_rows(db))

    def test_cap_max_codes(self):
        import scripts.run_orderbook_research_recorder as rec

        base = [f"{i:06d}" for i in range(1, rec.MAX_CODES)]
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(
            "code,src\n900001,F\n900002,F\n900003,F\n", encoding="utf-8"
        )
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=list(base), db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(5),
            tags=[(c, "vol30") for c in base],
            cand_file=cand, cand_check_sec=0,
        )
        regs = _reg_frames(wss)
        self.assertEqual(len(regs), 2)
        self.assertEqual(len(regs[0]["data"][0]["item"]), rec.MAX_CODES - 1)
        self.assertEqual(regs[1]["data"][0]["item"], ["900001"])
        rows = self._codes_rows(db)
        self.assertEqual(len(rows), rec.MAX_CODES)
        self.assertIn(("900001", "rebound_F"), rows)
        self.assertNotIn(("900002", "rebound_F"), rows)
        self.assertNotIn(("900003", "rebound_F"), rows)
        self.assertEqual(res["added"], 1)

    def test_bad_cand_file_ignored(self):
        a = "005930"
        db = self.tmp / "day.sqlite3"

        def _boom(p):
            raise RuntimeError("bad file")

        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(5),
            tags=[(a, "vol30")], cand_file=self.tmp / "bad.csv",
            cand_check_sec=0, read_cand_fn=_boom,
        )
        self.assertEqual(res["reason"], "window_end")
        self.assertEqual(res["added"], 0)
        self.assertEqual(self._codes_rows(db), [(a, "vol30")])

    def test_add_reg_failure_continues(self):
        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            orig_send = ws.send
            cnt = {"n": 0}

            async def _send(data):
                try:
                    m = json.loads(data) if isinstance(data, str) else {}
                except ValueError:
                    m = {}
                if isinstance(m, dict) and m.get("trnm") == "REG":
                    cnt["n"] += 1
                    if cnt["n"] >= 2:
                        ws.sent.append(data)
                        ws._queue.put_nowait(json.dumps(
                            {"trnm": "REG", "return_code": 1, "return_msg": "fail"}))
                        ws._reg_answered = True
                        return
                await orig_send(data)

            ws.send = _send
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(5),
            tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
        )
        self.assertEqual(res["reason"], "window_end")
        self.assertEqual(res["added"], 0)
        self.assertEqual(self._codes_rows(db), [(a, "vol30")])
        self.assertGreaterEqual(len(_reg_frames(wss)), 2)
        rems = _remove_frames(wss)
        self.assertTrue(rems)
        self.assertEqual(rems[-1]["data"][0]["item"], [a])

    def test_restart_reregisters_candidates(self):
        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        con = open_day_db(db)
        try:
            con.execute("INSERT INTO codes VALUES (?,?,?)", (b, "rebound_F", 111))
            con.commit()
        finally:
            con.close()
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        watch = FakeWatch(connected=True)
        res = self._run(
            date="20261013", codes=[a], db_path=db, watch=watch,
            connect_fn=_connect,
            load_token_fn=lambda: ("ws://fake", "tok", "ok"),
            notify_fn=mock.Mock(), out_dir=self.tmp,
            now_fn=_ticking_now(5),
            tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
        )
        self.assertEqual(res["reason"], "window_end")
        regs = _reg_frames(wss)
        self.assertGreaterEqual(len(regs), 2)
        self.assertEqual(regs[0]["data"][0]["item"], [a])
        self.assertEqual(regs[1]["data"][0]["item"], [b])
        self.assertEqual(res["added"], 1)
        con = sqlite3.connect(db)
        try:
            brows = con.execute(
                "SELECT added_rt FROM codes WHERE code = ? AND tag = ?",
                (b, "rebound_F"),
            ).fetchall()
        finally:
            con.close()
        self.assertEqual(len(brows), 1)
        self.assertEqual(brows[0][0], 111)

    def test_codes_write_failure_retries(self):
        import scripts.run_orderbook_research_recorder as rec

        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        cand = self.tmp / "rebound_cand_20261013.csv"
        cand.write_text(f"code,src\n{b},F\n", encoding="utf-8")
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        class _FailFirstCandWrite:
            """첫 후보 codes 쓰기만 OperationalError, 이후는 그대로 위임."""

            def __init__(self, real):
                self._real = real
                self._failed_once = False

            def executemany(self, sql, seq=()):
                rows = list(seq)
                if (
                    not self._failed_once
                    and isinstance(sql, str)
                    and "INTO codes" in sql
                    and any(len(r) > 1 and str(r[1]).startswith("rebound_") for r in rows)
                ):
                    self._failed_once = True
                    raise sqlite3.OperationalError("injected codes write failure")
                return self._real.executemany(sql, rows)

            def __getattr__(self, name):
                return getattr(self._real, name)

        real_open = rec.open_day_db

        def _open_once(path):
            return _FailFirstCandWrite(real_open(path))

        watch = FakeWatch(connected=True)
        with mock.patch.object(rec, "open_day_db", side_effect=_open_once):
            res = self._run(
                date="20261013", codes=[a], db_path=db, watch=watch,
                connect_fn=_connect,
                load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                notify_fn=mock.Mock(), out_dir=self.tmp,
                now_fn=_ticking_now(5),
                tags=[(a, "vol30")], cand_file=cand, cand_check_sec=0,
            )
        self.assertEqual(res["reason"], "window_end")
        regs = _reg_frames(wss)
        self.assertEqual(len(regs), 2)  # 초기 [a] + 추가 [b] 1번만
        self.assertEqual(regs[1]["data"][0]["item"], [b])
        con = sqlite3.connect(db)
        try:
            n = con.execute(
                "SELECT COUNT(*) FROM codes WHERE code = ? AND tag = ?",
                (b, "rebound_F"),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(n, 1)

    def test_start_tags_write_failure_retried(self):
        import scripts.run_orderbook_research_recorder as rec

        a, b = "005930", "000660"
        db = self.tmp / "day.sqlite3"
        wss = []

        async def _connect(url):
            ws = FakeWs(hang=True)
            wss.append(ws)
            return ws

        class _FailFirstStartWrite:
            """첫 codes 쓰기(시작 tags)만 OperationalError, 이후는 그대로 위임."""

            def __init__(self, real):
                self._real = real
                self._failed_once = False

            def executemany(self, sql, seq=()):
                rows = list(seq)
                if (
                    not self._failed_once
                    and isinstance(sql, str)
                    and "INTO codes" in sql
                ):
                    self._failed_once = True
                    raise sqlite3.OperationalError("injected start tags write failure")
                return self._real.executemany(sql, rows)

            def __getattr__(self, name):
                return getattr(self._real, name)

        real_open = rec.open_day_db

        def _open_once(path):
            return _FailFirstStartWrite(real_open(path))

        tags = [(a, "vol30"), (b, "etf")]
        watch = FakeWatch(connected=True)
        with mock.patch.object(rec, "open_day_db", side_effect=_open_once):
            res = self._run(
                date="20261013", codes=[a, b], db_path=db, watch=watch,
                connect_fn=_connect,
                load_token_fn=lambda: ("ws://fake", "tok", "ok"),
                notify_fn=mock.Mock(), out_dir=self.tmp,
                now_fn=_ticking_now(5),
                tags=tags, cand_file=None, cand_check_sec=0,
            )
        self.assertEqual(res["reason"], "window_end")
        self.assertEqual(self._codes_rows(db), sorted(tags))
        regs = _reg_frames(wss)
        self.assertEqual(len(regs), 1)  # 시작 REG만, 재시도는 REG 없음
        self.assertEqual(regs[0]["data"][0]["item"], [a, b])


class NoTokenEndpointCase(unittest.TestCase):
    def test_no_token_issuance_string(self):
        from scripts import run_orderbook_research_recorder as rec

        text = Path(rec.__file__).read_text(encoding="utf-8")
        self.assertNotIn("oauth2", text.lower())


if __name__ == "__main__":
    unittest.main()
