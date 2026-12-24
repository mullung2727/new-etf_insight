"""사건 기록(EventLog)과 조회 CLI — 문제가 났을 때 파일 하나만 보고
"몇 시 몇 분 몇 초에, 어떤 종목의, 어떤 단계에서, broker 가 뭐라고 답했고,
그때 돈·자리·걸린 주문이 어땠는지"를 알 수 있게 한다.

한 줄 = JSON 한 개(UTF-8, 한글 그대로). 항상 들어가는 키: ts(시:분:초.밀리초),
n(1부터 순번), ev(이름은 영어, 뜻은 부르는 쪽 주석).

CLI:
    python -m scripts.watch_events <파일> [--ticker 111111] [--errors]
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

__all__ = ["EventLog", "StepTracker", "main"]

# --ticker 와 같이 쓸 때 종목(t) 없어도 보여주는 사건: 시작·끝·오류 계열
_TICKERLESS_KEPT = {"start", "end", "stop", "error", "query_fail", "query_ok",
                    "slow", "gap"}
# --errors 가 보여주는 사건 (여기에 ok=False·거부 status 도 더함)
_ERROR_EVS = {"error", "query_fail", "slow"}


class EventLog:
    """쓰기 전용 사건 기록기. 절대 예외를 밖으로 내지 않고 매매를 막지 않는다.

    path=None 이면 아무것도 안 하는 기록기(스레드도 안 만든다).
    log() 은 시각을 찍고 값만 골라 크기 제한 큐(1만 줄)에 put_nowait 만 한다.
    실제 파일 쓰기는 첫 log 때 시작하는 daemon 스레드 하나가 맡는다.
    폴더 만들기·순번 이어받기·파일 열기도 전부 쓰기 스레드에서 하므로
    생성자는 무슨 경로를 줘도 예외를 내지 않고 log() 는 바로 돌아온다.
    큐가 차서 못 넣은 줄은 버리고 개수만 세었다가, 다음에 쓸 수 있을 때
    dropped 사건 한 줄(count=버린 줄 수)로 남긴다.
    순번 n 은 화면·파일에서 순서를 보는 용도로 쓰기 스레드가 쓸 때 매긴다
    (이어 쓸 때는 기존 줄 중 읽을 수 있는 가장 큰 n 다음부터, 시각 ts 는
    log() 를 부른 때). 이어 쓰기 전에 파일 끝이 줄바꿈이 아니면 줄바꿈부터
    쓴다. 읽을 때는 errors="replace" 로 깨진 글자가 있어도 계속 읽는다.
    토큰·키·계좌번호는 필드로 받지 않는다(부르는 쪽이 넣지 않는다).
    """

    _QUEUE_MAX = 10_000

    def __init__(self, path, clock) -> None:
        self._clock = clock
        self._path = None
        self._queue: queue.Queue | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._drop_lock = threading.Lock()
        self._dropped = 0
        self._warned = False
        try:
            if path is not None:
                self._path = Path(path)
                self._queue = queue.Queue(maxsize=self._QUEUE_MAX)
        except Exception as exc:
            self._path = None
            self._queue = None
            try:
                print(f"[events] 기록기 준비 실패(기록 안 함): {exc!r}", flush=True)
            except Exception:
                pass

    def _warn(self, exc: Exception) -> None:
        """쓰기 실패 알림 — 첫 1회만 화면에."""
        if not self._warned:
            self._warned = True
            try:
                print(f"[events] 기록 실패(앞으로 조용히 버림): {exc!r}", flush=True)
            except Exception:
                pass

    def _ts(self) -> str | None:
        """지금 시각 문자열. 시계·대체 시계 둘 다 고장 나면 None."""
        try:
            now = self._clock.now()
            return f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}"
        except Exception:
            pass
        try:
            now = datetime.now()
            return f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}"
        except Exception:
            return None

    @staticmethod
    def _safe_fields(fields: dict) -> dict:
        """JSON 으로 못 만드는 값은 문자열로. 이상한 값이면 예외."""
        safe = {}
        for k, v in fields.items():
            try:
                json.dumps(v, ensure_ascii=False)
                safe[k] = v
            except (TypeError, ValueError):
                try:
                    safe[k] = str(v)
                except Exception:
                    safe[k] = "?"
        return safe

    def log(self, ev: str, **fields) -> None:
        """사건 한 줄 기록 — 큐에 넣기만 하고 바로 돌아간다. 무슨 일이 있어도 예외를 내지 않는다."""
        q = self._queue
        if self._path is None or q is None:
            return
        ts = self._ts()
        if ts is None:
            return
        try:
            safe = self._safe_fields(fields)
        except Exception as exc:
            self._warn(exc)
            return
        self._ensure_thread()
        try:
            q.put_nowait((ts, ev, safe))
        except queue.Full:
            try:
                with self._drop_lock:
                    self._dropped += 1
            except Exception:
                pass
        except Exception:
            pass

    def flush(self, timeout: float = 2.0) -> bool:
        """쌓인 것이 다 써질 때까지 최대 timeout 초만 기다린다. 예외 없음."""
        try:
            q = self._queue
            if self._path is None or q is None:
                return True
            try:
                limit = float(timeout)
            except Exception:
                limit = 2.0
            deadline = time.monotonic() + max(0.0, limit)
            while q.unfinished_tasks > 0:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
            return True
        except Exception:
            return False

    def _ensure_thread(self) -> None:
        """쓰기 스레드가 없으면(또는 죽었으면) 시작. 실패해도 예외 없음."""
        try:
            th = self._thread
            if th is not None and th.is_alive():
                return
            with self._start_lock:
                th = self._thread
                if th is not None and th.is_alive():
                    return
                nth = threading.Thread(target=self._writer, daemon=True,
                                       name="events-writer")
                nth.start()
                self._thread = nth
        except Exception:
            pass

    def _take_dropped(self) -> int:
        """버린 수 가져오기(0으로 비움)."""
        try:
            with self._drop_lock:
                d, self._dropped = self._dropped, 0
                return d
        except Exception:
            return 0

    def _give_back(self, d: int) -> None:
        """dropped 줄 쓰기 실패 — 다음 기회에 다시 쓰게 되돌림."""
        try:
            with self._drop_lock:
                self._dropped += d
        except Exception:
            pass

    def _resume_n(self) -> int:
        """이어받기 — 폴더 만들기 + 끊긴 끝 줄바꿈 + 읽을 수 있는 가장 큰 n 다음. 실패하면 예외."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        path = self._path
        if path.exists():
            try:
                with open(path, "rb") as f:
                    f.seek(0, 2)
                    if f.tell():
                        f.seek(-1, 2)
                        last = f.read(1)
                    else:
                        last = b"\n"
            except Exception:
                last = b"\n"
            if last != b"\n":
                with open(path, "ab") as f:
                    f.write(b"\n")
        best = 0
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict):
                        v = rec.get("n")
                        if isinstance(v, int) and not isinstance(v, bool) and v > best:
                            best = v
        except FileNotFoundError:
            pass
        return best + 1

    def _write_line(self, n: int, rec: dict, ts: str | None = None) -> bool:
        """한 줄 쓰기 — 성공 True, 실패 False(첫 1회만 경고)."""
        try:
            if ts is None:
                ts = self._ts()
                if ts is None:
                    return False
            line = json.dumps({"ts": ts, "n": n, **rec},
                              ensure_ascii=False, default=str)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            return True
        except Exception as exc:
            self._warn(exc)
            return False

    def _writer(self) -> None:
        """쓰기 스레드 본체 — 끝나지 않는다. 무슨 일이 있어도 예외를 밖으로 내지 않는다."""
        q = self._queue
        n = None  # 다음 순번. None 이면 아직 이어받기 전
        while True:
            try:
                item = q.get()
            except Exception:
                return
            try:
                if n is None:
                    n = self._resume_n()
                d = self._take_dropped()
                if d:
                    if self._write_line(n, {"ev": "dropped", "count": d}):
                        n += 1
                    else:
                        self._give_back(d)
                        n = None
                        continue
                ts, ev, safe = item
                if self._write_line(n, {"ev": ev, **safe}, ts=ts):
                    n += 1
                else:
                    n = None
            except Exception as exc:
                self._warn(exc)
                n = None
            finally:
                try:
                    q.task_done()
                except Exception:
                    pass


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


class StepTracker:
    """감시 시작 전 단계 추적 — 지금 단계 이름 + 기록기 보관. 절대 예외를 밖으로 내지 않는다.

    두 감시 프로그램이 같이 쓴다. run_watch 가 맨 앞에서 reset() 으로 비우고
    단계마다 step() 으로 이름을 바꾸고, main 의 except 가 error() 로 예외를 남기고
    name 으로 알림 위치를 적는다.
    """

    def __init__(self, events=None) -> None:
        self._events = events
        self.name = ""  # 지금 단계. 기록 전이면 빈 값
        self._t0 = None  # 지금 단계 시작 시각 (monotonic)

    def reset(self, events=None) -> None:
        """새 실행 시작 — 단계·시각 초기화 + 기록기 교체."""
        self._events = events
        self.name = ""
        self._t0 = None

    def step(self, name: str) -> None:
        """단계 진입 — step 사건(name, prev_ms). prev_ms 는 앞 단계에 걸린 시간 (첫 단계는 None)."""
        now = time.monotonic()
        prev = None if self._t0 is None else round((now - self._t0) * 1000.0, 1)
        self.name = name
        self._t0 = now
        self.log("step", name=name, prev_ms=prev)

    def log(self, ev: str, **fields) -> None:
        """그냥 기록 — 기록기 없으면 무시."""
        if self._events is None:
            return
        try:
            self._events.log(ev, **fields)
        except Exception:
            pass

    def flush(self, timeout: float = 2.0) -> None:
        """붙은 기록기 비우기 — 기록기 없거나 flush 없거나 실패해도 그냥 지나감."""
        try:
            flush = getattr(self._events, "flush", None)
        except Exception:
            return
        if not callable(flush):
            return
        try:
            flush(timeout)
        except Exception:
            pass

    def error(self, exc: Exception) -> None:
        """예외 기록 — error 사건(at=지금 단계, msg, trace 마지막 5줄) + flush.
        단계 이름 끝에 종목이 있으면 t 로."""
        try:
            trace = traceback.format_exc().strip().splitlines()[-5:]
        except Exception:
            trace = []
        try:
            msg = f"예외로 중단: {exc!r}"
        except Exception:
            msg = "예외로 중단"
        self.log("error", at=self.name, msg=msg, t=_step_ticker(self.name), trace=trace)
        try:
            flush = getattr(self._events, "flush", None)
        except Exception:
            return
        if callable(flush):
            try:
                flush()
            except Exception:
                pass


def _is_error(rec: dict) -> bool:
    """실패·오류·느림인지: 오류 계열 사건이거나, ok=False·거부 status."""
    if rec.get("ev") in _ERROR_EVS:
        return True
    if rec.get("ok") is False:  # judge·cancel·sell 실패
        return True
    if rec.get("ev") == "send" and rec.get("status") not in ("submitted", "dry_run"):
        return True
    return False


def _fmt_line(rec: dict) -> str:
    """사람이 읽는 시간순 한 줄."""
    parts = [f"{rec.get('ts', '?')} #{rec.get('n', '?')} {rec.get('ev', '?')}"]
    for k, v in rec.items():
        if k in ("ts", "n", "ev"):
            continue
        if isinstance(v, float):
            v = f"{v:.4g}"
        elif isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        parts.append(f"{k}={v}")
    return " ".join(parts)


def main(argv=None) -> int:
    """CLI: 시간순 출력 + 깨진 줄 수 + 요약(사건별 개수·느린 호출 상위 3개)."""
    ap = argparse.ArgumentParser(description="사건 기록 파일 읽기")
    ap.add_argument("file")
    ap.add_argument("--ticker", default=None, help="이 종목 것 + 종목 없는 시작·끝·오류만")
    ap.add_argument("--errors", action="store_true", help="실패·오류·느림만")
    args = ap.parse_args(argv)
    try:
        fh = open(args.file, encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"파일 열기 실패: {exc}", file=sys.stderr)
        return 1
    counts: dict = {}
    skipped = 0
    shown = 0
    slow_top = []  # (ms, ts, ev, t) — 전체에서 상위 3개
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if not isinstance(rec, dict):
                skipped += 1
                continue
            ev = rec.get("ev")
            counts[ev] = counts.get(ev, 0) + 1
            ms = rec.get("ms")
            if isinstance(ms, (int, float)) and not isinstance(ms, bool):
                slow_top.append((ms, rec.get("ts"), ev, rec.get("t")))
            if args.ticker is not None:
                t = rec.get("t")
                if t is not None and str(t) != args.ticker:
                    continue
                if t is None and ev not in _TICKERLESS_KEPT:
                    continue
            if args.errors and not _is_error(rec):
                continue
            print(_fmt_line(rec))
            shown += 1
    print(f"--- 요약: {shown}줄 표시, {skipped}줄 건너뜀(깨짐) ---")
    for ev in sorted(counts, key=lambda e: (-counts[e], str(e))):
        print(f"{ev}: {counts[ev]}")
    slow_top.sort(key=lambda r: -r[0])
    print("느린 호출 상위 3:")
    for ms, ts, ev, t in slow_top[:3]:
        print(f"  {ms:.1f}ms {ts} {ev} {t or '-'}")
    if not slow_top:
        print("  (ms 기록 없음)")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
