"""Thin httpx wrapper for Kiwoom REST TR calls.

Every TR is a ``POST {host}{endpoint}`` with the bearer token and the TR code
in the ``api-id`` header. Continuation paging uses the ``cont-yn``/``next-key``
header pair, echoed back in the response headers.
"""

from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .auth import get_token
from .config import Config, load_config

logger = logging.getLogger(__name__)

_cfg: Config | None = None

# ── Rate limit 방어 ────────────────────────────────────────────────────────────
# 모든 TR(quote/order/잔고/청산)이 request()를 통과 → 여기 limiter 하나로 전 소비자
# (배치·청산워커·broker-web)의 Kiwoom 콜을 합산 제어. broker 단일 프로세스라 모듈 전역.
_RATE_COND: threading.Condition = threading.Condition()
_WAITING: list[tuple[int, int]] = []
_SEQ = itertools.count()
# Kiwoom mock 한도(초당 요청수)가 빡빡 → 간격을 한도 아래로. KIWOOM_MIN_INTERVAL로 조정.
# 초당 3회 근처에서 429가 몰렸다.
_MIN_INTERVAL = float(os.getenv("KIWOOM_MIN_INTERVAL", "0.5"))  # 0.5s = 2/s
_last_call = 0.0        # 직전 호출 monotonic ts
_MAX_RETRIES = int(os.getenv("KIWOOM_MAX_RETRIES", "4"))  # 429 시 추가 재시도
_BACKOFF_BASE = 0.2     # 0.2 → 0.4 → 0.8 → 1.6 지수 백오프
_TRANSIENT_RETRIES = 2  # 조회 TR 일시 오류 재시도 횟수
_TRANSIENT_DELAY = 0.3  # 재시도 전 대기(초)
_AUTH_RETRIES = 3       # 인증 거부(8004/8005) 재시도 횟수
_AUTH_DELAY = 0.5       # 재시도 전 기본 대기(초) × 시도번호
_ORDER_TRS = ("kt1000", "ust2000")  # 주문·정정·취소 TR 접두사
# httpx.post가 호출마다 SSL 컨텍스트(인증서 목록)를 새로 만들면 호출당 약 0.36초 소모 → 한 번만 만들어 재사용. 연결은 매번 새로 맺는다.
_SSL_CONTEXT = httpx.create_ssl_context()


def _throttle(order: bool = False) -> None:
    """프로세스 전역 최소 호출간격 보장 — 429 사전 예방."""
    global _last_call
    with _RATE_COND:
        ticket = (0 if order else 1, next(_SEQ))
        _WAITING.append(ticket)
        try:
            while True:
                if ticket != min(_WAITING):
                    _RATE_COND.wait()
                    continue
                wait = _MIN_INTERVAL - (time.monotonic() - _last_call)
                if wait > 0:
                    _RATE_COND.wait(wait)
                    continue
                _last_call = time.monotonic()
                break
        finally:
            _WAITING.remove(ticket)
            _RATE_COND.notify_all()


def _retry_after(resp: httpx.Response) -> float | None:
    """Retry-After 헤더(초) → float. 없거나 파싱불가 시 None."""
    v = resp.headers.get("retry-after")
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def _config() -> Config:
    global _cfg
    if _cfg is None:
        _cfg = load_config()
    return _cfg


class KiwoomError(RuntimeError):
    """Raised when Kiwoom returns a non-zero return_code or an HTTP error."""


@dataclass
class TrResult:
    data: dict[str, Any]
    cont_yn: str  # "Y" if more pages remain
    next_key: str  # pass back as next_key to fetch the next page


def request(
    api_id: str,
    endpoint: str,
    body: dict[str, Any] | None = None,
    *,
    cont_yn: str = "N",
    next_key: str = "",
) -> TrResult:
    """Call a Kiwoom TR and return its JSON body plus continuation keys.

    Raises ``KiwoomError`` on HTTP failure or a non-zero ``return_code``.
    """
    cfg = _config()
    headers = {
        "content-type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {get_token()}",
        "api-id": api_id,
        "cont-yn": cont_yn,
        "next-key": next_key,
    }
    url = f"{cfg.rest_host}{endpoint}"
    attempt = 0
    transient_attempt = 0
    auth_attempt = 0
    cached: dict[str, Any] | None = None
    while True:
        _t0 = time.monotonic()
        _throttle(api_id.startswith(_ORDER_TRS))
        _t1 = time.monotonic()
        try:
            resp = httpx.post(url, json=body or {}, headers=headers, timeout=15.0, verify=_SSL_CONTEXT)
        except httpx.HTTPError as exc:
            logger.info("%s transport error wait=%.2fs resp=%.2fs", api_id, _t1 - _t0, time.monotonic() - _t1)
            raise KiwoomError(f"{api_id} request failed: {exc}") from exc
        logger.info("%s HTTP %s wait=%.2fs resp=%.2fs", api_id, resp.status_code, _t1 - _t0, time.monotonic() - _t1)

        if resp.status_code == 429 and attempt < _MAX_RETRIES:
            delay = _retry_after(resp) or _BACKOFF_BASE * (2 ** attempt)
            logger.warning(
                "%s HTTP 429 rate-limited — retry %d/%d in %.2fs",
                api_id, attempt + 1, _MAX_RETRIES, delay,
            )
            time.sleep(delay)
            attempt += 1
            continue

        # 인증 거부는 주문 접수 전 단계의 거부 → ka·kt 모든 TR에서 재시도.
        max_auth = 1 if api_id.startswith(("kt1", "ust2")) else _AUTH_RETRIES  # 주문 TR은 1회로 제한 — 호출자가 15초 뒤 포기한 다음 늦게 주문되는 일을 줄이려고
        if resp.status_code == 200 and auth_attempt < max_auth:
            auth_body = resp.json()
            auth_code = auth_body.get("return_code")
            auth_msg = auth_body.get("return_msg", "")
            if (auth_code == 3 or auth_code == "3") and isinstance(auth_msg, str) \
                    and ("[8004" in auth_msg or "[8005" in auth_msg):
                auth_delay = _AUTH_DELAY * (auth_attempt + 1)
                logger.warning(
                    "%s auth rejected (return_code=3) — retry %d/%d in %.2fs",
                    api_id, auth_attempt + 1, max_auth, auth_delay,
                )
                time.sleep(auth_delay)
                headers["authorization"] = f"Bearer {get_token()}"
                auth_attempt += 1
                continue

        if api_id.startswith("ka") and transient_attempt < _TRANSIENT_RETRIES:
            reason: str | None = None
            parsed: dict[str, Any] | None = None
            if resp.status_code in (502, 503, 504):
                reason = f"HTTP {resp.status_code}"
            elif resp.status_code == 200:
                parsed = resp.json()
                code = parsed.get("return_code")
                if code == 6 or code == "6":
                    reason = "return_code=6"
            if reason is not None:
                logger.warning(
                    "%s transient error (%s) — retry %d/%d in %.2fs",
                    api_id, reason, transient_attempt + 1,
                    _TRANSIENT_RETRIES, _TRANSIENT_DELAY,
                )
                time.sleep(_TRANSIENT_DELAY)
                transient_attempt += 1
                continue
            if parsed is not None:
                cached = parsed
        break

    if resp.status_code != 200:
        raise KiwoomError(f"{api_id} HTTP {resp.status_code}: {resp.text[:300]}")

    data = cached if cached is not None else resp.json()
    # Kiwoom signals logical errors in-body via return_code (0 == success).
    code = data.get("return_code")
    if code not in (None, 0, "0"):
        msg = data.get("return_msg", "")
        raise KiwoomError(f"{api_id} return_code={code}: {msg}")

    return TrResult(
        data=data,
        cont_yn=resp.headers.get("cont-yn", "N"),
        next_key=resp.headers.get("next-key", ""),
    )
