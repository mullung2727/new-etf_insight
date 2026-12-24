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

    path=None 이면 아무것도 안 하는 기록기. 폴더가 없으면 만들고,
    쓸 때마다 append 로 열고 쓰고 닫는다(핸들을 계속 들고 있지 않는다).
    순번 n 은 첫 쓰기 때 기존 줄 수를 세어 이어간다. lock 으로 줄 섞임 방지.
    토큰·키·계좌번호는 필드로 받지 않는다(부르는 쪽이 넣지 않는다).
    """

    def __init__(self, path, clock) -> None:
        self._path = Path(path) if path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        self._n = None  # 첫 쓰기 때 기존 줄 수로 정해짐
        self._warned = False
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def _count(self) -> int:
        """기존 줄 수 세기. 없으면 0. 실패하면 예외."""
        try:
            with open(self._path, encoding="utf-8") as f:
                return sum(1 for _ in f)
        except FileNotFoundError:
            return 0

    def _warn(self, exc: Exception) -> None:
        """쓰기 실패 알림 — 첫 1회만 화면에."""
        if not self._warned:
            self._warned = True
            try:
                print(f"[events] 기록 실패(앞으로 조용히 버림): {exc!r}", flush=True)
            except Exception:
                pass

    def log(self, ev: str, **fields) -> None:
        """사건 한 줄 기록. 무슨 일이 있어도 예외를 내지 않는다."""
        if self._path is None:
            return
        try:
            now = self._clock.now()
            ts = f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}"
        except Exception:
            try:
                now = datetime.now()
                ts = f"{now:%H:%M:%S}.{now.microsecond // 1000:03d}"
            except Exception:
                return
        with self._lock:
            try:
                if self._n is None:
                    self._n = self._count()
                self._n += 1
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
                line = json.dumps({"ts": ts, "n": self._n, "ev": ev, **safe},
                                  ensure_ascii=False, default=str)
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception as exc:
                self._warn(exc)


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

    def error(self, exc: Exception) -> None:
        """예외 기록 — error 사건(at=지금 단계, msg, trace 마지막 5줄)."""
        try:
            trace = traceback.format_exc().strip().splitlines()[-5:]
        except Exception:
            trace = []
        try:
            msg = f"예외로 중단: {exc!r}"
        except Exception:
            msg = "예외로 중단"
        self.log("error", at=self.name, msg=msg, t=None, trace=trace)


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
        fh = open(args.file, encoding="utf-8")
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
    raise SystemExit(main())
