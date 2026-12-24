"""사건 기록(EventLog)·조회 CLI 단위 테스트 (합성 데이터만, broker 접근 없음).

실행 (etl/ 에서):
    cd etl && PYTHONPATH=".." uv run python -m unittest tests.test_watch_events
"""
import contextlib
import io
import json
import re
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scripts import watch_events
from scripts.watch_events import EventLog

E = "20261207"


class FakeClock:
    def __init__(self, now=None):
        self._now = now or datetime(2026, 12, 7, 13, 5, 6, 123456)

    def now(self):
        return self._now


def _read_lines(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class WriteTest(unittest.TestCase):
    def test_ts_n_ev_and_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = EventLog(Path(tmp) / "ev.jsonl", FakeClock())
            log.log("touch", t="111111", px=5000)
            log.log("send", t="111111", ok=True)
            self.assertTrue(log.flush())
            recs = _read_lines(Path(tmp) / "ev.jsonl")
        self.assertEqual([r["ev"] for r in recs], ["touch", "send"])
        self.assertEqual([r["n"] for r in recs], [1, 2])
        for r in recs:
            self.assertRegex(r["ts"], r"^\d{2}:\d{2}:\d{2}\.\d{3}$")
        self.assertEqual(recs[0]["ts"], "13:05:06.123")
        self.assertEqual((recs[0]["t"], recs[0]["px"]), ("111111", 5000))
        self.assertIs(recs[1]["ok"], True)

    def test_korean_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            log.log("error", at="체결 조회", msg="매수 실패")
            self.assertTrue(log.flush())
            raw = p.read_text(encoding="utf-8")
        self.assertIn("체결 조회", raw)
        self.assertNotIn("\\u", raw)

    def test_weird_values_to_str(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            log.log("snap", live=[{"t": "1"}], odd=object(), bag={1, 2})
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        self.assertEqual(recs[0]["live"], [{"t": "1"}])
        self.assertIsInstance(recs[0]["odd"], str)
        self.assertIsInstance(recs[0]["bag"], str)

    def test_makes_parent_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "deep" / "ev.jsonl"
            log = EventLog(p, FakeClock())
            log.log("start", day=E)
            self.assertTrue(log.flush())
            self.assertTrue(p.exists())
            self.assertEqual(_read_lines(p)[0]["ev"], "start")

    def test_path_none_noop(self):
        log = EventLog(None, FakeClock())
        self.assertIsNone(log.log("start", day=E))


class AppendTest(unittest.TestCase):
    def test_reopen_continues_n(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            log.log("start", day=E)
            self.assertTrue(log.flush())
            log2 = EventLog(p, FakeClock())
            log2.log("touch", t="111111")
            self.assertTrue(log2.flush())
            recs = _read_lines(p)
        self.assertEqual([(r["n"], r["ev"]) for r in recs],
                         [(1, "start"), (2, "touch")])


class FailTest(unittest.TestCase):
    def test_write_failure_no_raise_warn_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            log.log("start", day=E)
            self.assertTrue(log.flush())
            p.unlink()
            p.mkdir()  # 같은 자리에 디렉토리 — 다시 열기 실패
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                log.log("touch", t="111111")  # 경고 1회
                log.log("touch", t="222222")  # 조용히 버림
                self.assertTrue(log.flush())
            out = buf.getvalue()
        self.assertEqual(out.count("기록 실패"), 1)

    def test_bad_clock_no_raise(self):
        class BoomClock:
            def now(self):
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, BoomClock())
            log.log("start", day=E)  # 예외 없이 (대체 시각으로 기록)
            self.assertTrue(log.flush())
            self.assertEqual(len(_read_lines(p)), 1)

    def test_mock_write_error_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = EventLog(Path(tmp) / "ev.jsonl", FakeClock())
            log.log("start", day=E)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with mock.patch("builtins.open", side_effect=OSError("disk full")):
                    log.log("touch", t="1")
                    log.log("touch", t="2")
                    self.assertTrue(log.flush())
            self.assertEqual(buf.getvalue().count("기록 실패"), 1)


class ThreadTest(unittest.TestCase):
    def test_many_threads_no_mixed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            ths = [threading.Thread(target=lambda i=i: [
                log.log("touch", t=str(i), k=k) for k in range(50)])
                for i in range(8)]
            for th in ths:
                th.start()
            for th in ths:
                th.join()
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        self.assertEqual(len(recs), 400)  # 한 줄도 안 섞여 전부 JSON 파싱됨
        self.assertEqual(sorted(r["n"] for r in recs), list(range(1, 401)))


def _fixture(path):
    rows = [
        {"ts": "13:00:00.000", "n": 1, "ev": "start", "day": E, "cands": 2},
        {"ts": "13:00:00.010", "n": 2, "ev": "cand", "t": "111111", "limit": 5000},
        {"ts": "13:00:00.020", "n": 3, "ev": "cand", "t": "222222", "limit": 7000},
        {"ts": "13:05:00.000", "n": 4, "ev": "touch", "t": "111111", "px": 5000},
        {"ts": "13:05:00.100", "n": 5, "ev": "judge", "t": "111111", "ok": False,
         "msg": "안 삼", "err": False},
        {"ts": "13:05:01.000", "n": 6, "ev": "send", "t": "222222", "ms": 12.5,
         "status": "submitted", "no": "B1"},
        {"ts": "13:05:02.000", "n": 7, "ev": "send", "t": "333333", "ms": 300.0,
         "status": "rejected", "no": None},
        {"ts": "13:05:03.000", "n": 8, "ev": "slow", "ms": 2500.0, "at": "매수"},
        {"ts": "13:05:04.000", "n": 9, "ev": "error", "at": "정리", "msg": "x"},
        {"ts": "13:05:05.000", "n": 10, "ev": "snap", "used": 1},
        {"ts": "13:50:00.000", "n": 11, "ev": "end", "done": "완료"},
    ]
    with open(path, "w", encoding="utf-8") as f:
        for r in rows[:5]:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        f.write("{깨진 줄\n")
        for r in rows[5:]:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _run_cli(*args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = watch_events.main(list(args))
    return rc, buf.getvalue()


class CliTest(unittest.TestCase):
    def test_all_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "ev.jsonl")
            _fixture(p)
            rc, out = _run_cli(p)
        self.assertEqual(rc, 0)
        self.assertIn("11줄 표시", out)
        self.assertIn("1줄 건너뜀(깨짐)", out)
        self.assertIn("send: 2", out)
        self.assertIn("touch: 1", out)
        lines = out.splitlines()
        top = lines[lines.index("느린 호출 상위 3:") + 1:lines.index("느린 호출 상위 3:") + 4]
        self.assertTrue(top[0].startswith("  2500.0ms"))
        self.assertIn("slow", top[0])
        self.assertIn("300.0ms", top[1])
        self.assertIn("12.5ms", top[2])

    def test_ticker_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "ev.jsonl")
            _fixture(p)
            _rc, out = _run_cli(p, "--ticker", "111111")
        shown = [ln for ln in out.splitlines() if re.match(r"^\d{2}:", ln)]
        evs = [ln.split()[2] for ln in shown]
        self.assertIn("touch", evs)  # 111111 것
        self.assertIn("judge", evs)
        self.assertIn("start", evs)  # 종목 없는 시작·끝·오류
        self.assertIn("end", evs)
        self.assertIn("slow", evs)
        self.assertIn("error", evs)
        self.assertNotIn("snap", evs)  # 종목 없는 일반 사건은 제외
        self.assertFalse(any("222222" in ln for ln in shown))

    def test_errors_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "ev.jsonl")
            _fixture(p)
            _rc, out = _run_cli(p, "--errors")
        shown = [ln for ln in out.splitlines() if re.match(r"^\d{2}:", ln)]
        self.assertTrue(shown)
        self.assertFalse(any("ev=" in ln for ln in shown))
        evs = [ln.split()[2] for ln in shown]
        self.assertNotIn("touch", evs)
        self.assertNotIn("cand", evs)
        self.assertIn("judge", evs)  # ok=False
        self.assertIn("slow", evs)
        self.assertIn("error", evs)
        self.assertTrue(any(re.match(r"^\d{2}:\d{2}:\d{2}\.\d{3} #\d+ judge t=\S+ ok=False", ln)
                            for ln in shown))
        self.assertTrue(any("333333" in ln for ln in shown))  # 거부 send
        self.assertFalse(any("222222" in ln for ln in shown))  # 성공 send 제외

    def test_missing_file(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = watch_events.main(["no-such-file.jsonl"])
        self.assertEqual(rc, 1)
        self.assertIn("파일 열기 실패", buf.getvalue())

    def test_broken_bytes_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = str(Path(tmp) / "ev.jsonl")
            with open(p, "wb") as f:
                f.write(b"\xff\xfe not json\n")
                f.write(json.dumps({"ts": "13:00:00.000", "n": 1, "ev": "start",
                                    "day": E}, ensure_ascii=False).encode("utf-8") + b"\n")
            rc, out = _run_cli(p)
        self.assertEqual(rc, 0)
        self.assertIn("1줄 표시", out)
        self.assertIn("1줄 건너뜀(깨짐)", out)


class StepTrackerTest(unittest.TestCase):
    def test_steps_carry_prev_ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            tr = watch_events.StepTracker(log)
            self.assertEqual(tr.name, "")
            tr.step("후보 만들기")
            tr.step("잔고 조회")
            tr.step("감시")
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        self.assertEqual(tr.name, "감시")
        steps = [r for r in recs if r["ev"] == "step"]
        self.assertEqual([s["name"] for s in steps],
                         ["후보 만들기", "잔고 조회", "감시"])
        self.assertIsNone(steps[0]["prev_ms"])  # 첫 단계는 앞 단계 없음
        for s in steps[1:]:
            self.assertIsInstance(s["prev_ms"], (int, float))
            self.assertGreaterEqual(s["prev_ms"], 0)

    def test_no_events_just_tracks_name(self):
        tr = watch_events.StepTracker()
        tr.step("감시 준비")  # 기록기 없어도 예외 없음
        self.assertEqual(tr.name, "감시 준비")
        tr.log("stop", why="x")
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            tr.error(exc)  # 기록기 없어도 예외 없음

    def test_error_logged_with_step_and_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            tr = watch_events.StepTracker(log)
            tr.step("감시")
            try:
                raise RuntimeError("boom")
            except RuntimeError as exc:
                tr.error(exc)
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        errs = [r for r in recs if r["ev"] == "error"]
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["at"], "감시")
        self.assertIn("boom", errs[0]["msg"])
        self.assertTrue(errs[0]["trace"])
        self.assertLessEqual(len(errs[0]["trace"]), 5)

    def test_throwing_logger_never_raises(self):
        class Boom:
            def log(self, *a, **k):
                raise RuntimeError("boom")

        tr = watch_events.StepTracker(Boom())
        tr.step("감시")  # 예외 없음 + 이름은 바뀜
        self.assertEqual(tr.name, "감시")
        tr.log("stop", why="x")
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            tr.error(exc)

    def test_reset_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = EventLog(Path(tmp) / "ev.jsonl", FakeClock())
            tr = watch_events.StepTracker(log)
            tr.step("감시")
            tr.reset(log)  # 기록기 유지
            self.assertEqual(tr.name, "")
            tr.step("후보 만들기")  # 리셋 뒤 첫 단계 — prev_ms 다시 None
            self.assertTrue(log.flush())
            recs = _read_lines(Path(tmp) / "ev.jsonl")
        steps = [r for r in recs if r["ev"] == "step"]
        self.assertEqual(steps[-1]["name"], "후보 만들기")
        self.assertIsNone(steps[-1]["prev_ms"])


class StepTrackerFlushTest(unittest.TestCase):
    def test_flush_writes_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            tr = watch_events.StepTracker(log)
            tr.step("감시")
            tr.log("stop", why="감시 종목 0")
            tr.flush()
            recs = _read_lines(p)
        self.assertEqual([r["ev"] for r in recs], ["step", "stop"])

    def test_flush_tolerates_missing_or_broken(self):
        watch_events.StepTracker().flush()  # 기록기 없음

        class NoFlush:
            def log(self, *a, **k):
                pass

        watch_events.StepTracker(NoFlush()).flush()  # flush 없음

        class BoomFlush:
            def flush(self, *a, **k):
                raise RuntimeError("boom")

        watch_events.StepTracker(BoomFlush()).flush()  # 예외


class StepTickerTest(unittest.TestCase):
    def test_digit_and_mixed(self):
        st = watch_events._step_ticker
        self.assertEqual(st("매수 판정 111111"), "111111")
        self.assertEqual(st("매수 주문 0039P0"), "0039P0")
        self.assertEqual(st("0039P0"), "0039P0")

    def test_not_ticker(self):
        st = watch_events._step_ticker
        for bad in ["감시", "매수 주문", "ABCDEF", "0039p0", "AB12",
                    "1234567", "ABC12!", "", None, 123]:
            with self.subTest(bad=bad):
                self.assertIsNone(st(bad))

    def test_error_takes_mixed_ticker(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            tr = watch_events.StepTracker(log)
            tr.step("매수 주문 0039P0")
            try:
                raise RuntimeError("boom")
            except RuntimeError as exc:
                tr.error(exc)
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        errs = [r for r in recs if r["ev"] == "error"]
        self.assertEqual(errs[0]["t"], "0039P0")


class _BlockingOpen:
    """지정한 경로의 open 을 gate 가 열릴 때까지 막는다(호출은 원본으로)."""

    def __init__(self, path, deadline_s=10.0):
        self._path = str(path)
        self.gate = threading.Event()
        self._real = open
        self._deadline = time.monotonic() + deadline_s

    def __call__(self, file, *args, **kwargs):
        if str(file) == self._path:
            while not self.gate.is_set() and time.monotonic() < self._deadline:
                self.gate.wait(timeout=0.05)
        return self._real(file, *args, **kwargs)


class NonBlockingTest(unittest.TestCase):
    def test_log_returns_while_file_writes_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            gate = _BlockingOpen(p)
            with mock.patch("builtins.open", gate):
                th = threading.Thread(
                    target=lambda: [log.log("touch", t=str(k)) for k in range(10)],
                    daemon=True)
                th.start()
                th.join(timeout=5)
                self.assertFalse(th.is_alive())  # 쓰기가 막혀도 log() 는 바로 돌아옴
                gate.gate.set()
                self.assertTrue(log.flush(timeout=10))
            recs = _read_lines(p)
        self.assertEqual(len(recs), 10)


class DroppedTest(unittest.TestCase):
    def test_full_queue_drops_and_reports_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            gate = _BlockingOpen(p)
            total = 12_000
            with mock.patch("builtins.open", gate):
                for k in range(total):
                    log.log("touch", t=str(k))
                gate.gate.set()
                self.assertTrue(log.flush(timeout=30))
            recs = _read_lines(p)
        drops = [r for r in recs if r["ev"] == "dropped"]
        kept = [r for r in recs if r["ev"] != "dropped"]
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0]["count"] + len(kept), total)
        self.assertEqual(sorted(r["n"] for r in recs), list(range(1, len(recs) + 1)))


class FlushTimeoutTest(unittest.TestCase):
    def test_flush_timeout_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            gate = _BlockingOpen(p)
            with mock.patch("builtins.open", gate):
                log.log("touch", t="111111")
                t0 = time.monotonic()
                self.assertFalse(log.flush(timeout=0.2))
                self.assertLess(time.monotonic() - t0, 5.0)
                gate.gate.set()
                self.assertTrue(log.flush(timeout=10))
            recs = _read_lines(p)
        self.assertEqual(len(recs), 1)


class BadParentTest(unittest.TestCase):
    def test_file_instead_of_dir_no_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "block"
            blocker.write_text("x", encoding="utf-8")
            log = EventLog(blocker / "ev.jsonl", FakeClock())  # 생성자 예외 없음
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                log.log("start", day=E)  # 기록 예외 없음
                self.assertTrue(log.flush())
            self.assertIn("기록 실패", buf.getvalue())


class TruncatedTailTest(unittest.TestCase):
    def test_no_trailing_newline_appends_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            p.write_text('{"ts": "13:00:00.000", "n": 1, "ev": "start"}\n'
                         '{"ts": "13:00:01.000", "n": 2, "ev": "touch", "t": "111111"}',
                         encoding="utf-8")  # 끝 줄바꿈 없음
            log = EventLog(p, FakeClock())
            log.log("send", t="111111", ok=True)
            self.assertTrue(log.flush())
            recs = _read_lines(p)
        self.assertEqual([(r["n"], r["ev"]) for r in recs],
                         [(1, "start"), (2, "touch"), (3, "send")])

    def test_cut_korean_tail_appends_readably(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            head = '{"ts": "13:00:00.000", "n": 1, "ev": "start"}\n'.encode("utf-8")
            cut = '{"ts": "13:00:01.000", "n": 2, "ev": "touch", "msg": "가나'.encode("utf-8")[:-1]
            p.write_bytes(head + cut)  # 마지막 바이트 잘림 + 줄바꿈 없음
            log = EventLog(p, FakeClock())
            log.log("send", t="111111", ok=True)
            self.assertTrue(log.flush())
            recs = []
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except ValueError:
                        continue
        self.assertEqual([(r["n"], r["ev"]) for r in recs],
                         [(1, "start"), (2, "send")])


class WriteFailResumeTest(unittest.TestCase):
    def test_partial_write_then_fail_next_event_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ev.jsonl"
            log = EventLog(p, FakeClock())
            orig_write = log._write_line
            calls = []

            def flaky(n, rec, ts=None):
                calls.append(1)
                if len(calls) == 1:
                    with open(p, "a", encoding="utf-8") as f:
                        f.write('{"ts": "13:00:00.000", "n": 999')
                    return False
                return orig_write(n, rec, ts=ts)

            log._write_line = flaky
            log.log("first", t="111111")
            log.log("second", t="222222")
            self.assertTrue(log.flush(timeout=10))
            recs = []
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except ValueError:
                        continue
        self.assertEqual([r["ev"] for r in recs], ["second"])
        self.assertEqual(recs[0]["t"], "222222")


if __name__ == "__main__":
    unittest.main()
