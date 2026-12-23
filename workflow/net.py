"""所有公开接口共用的 GET 请求（§6「失败处理」）。

- 同一个 host 两次请求的间隔不小于 MIN_INTERVAL；Workday 每家公司一个子域名，但几百家共用一组服务器（wd1、wd5…），
  按服务器组算：2026-12-22 从 Actions 读，大的服务器组只成功 0–25%，小的几乎全部成功；
- 429 按 Retry-After 等待（最多 60 秒），超时、连接错误和 5xx 退避后重试；都只重试 MAX_RETRIES 次；
- 重试后仍是 429 或 5xx 时把响应原样返回，由调用方决定怎么记；连接问题则抛出原来的异常。
"""

from __future__ import annotations

import threading
import time
from urllib.parse import urlsplit

import requests

from workflow import config

TIMEOUT_SECONDS = 30
_BACKOFF_SECONDS = (1, 4, 16)
_MAX_WAIT_SECONDS = 60

_last_request: dict[str, float] = {}
_lock = threading.Lock()


def _limit_key(host: str) -> str:
    return host.split(".", 1)[1] if host.endswith(".myworkdayjobs.com") and host.count(".") == 3 else host


def _wait_for_host(host: str) -> None:
    host = _limit_key(host)
    with _lock:
        last = _last_request.get(host)
        if last is not None:
            gap = config.MIN_INTERVAL - (time.monotonic() - last)
            if gap > 0:
                time.sleep(gap)
        _last_request[host] = time.monotonic()


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    try:
        wanted = float(response.headers["Retry-After"])
    except (AttributeError, KeyError, TypeError, ValueError):
        wanted = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
    return min(max(wanted, 0), _MAX_WAIT_SECONDS)


def get(url: str, **kwargs) -> requests.Response:
    """和 requests.get 用法相同，多了限速和重试。"""
    kwargs.setdefault("timeout", TIMEOUT_SECONDS)
    host = (urlsplit(url).hostname or "").lower()
    for attempt in range(config.MAX_RETRIES + 1):
        _wait_for_host(host)
        response = None
        try:
            response = requests.get(url, **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            if attempt == config.MAX_RETRIES:
                raise
        else:
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt == config.MAX_RETRIES:
                return response
        time.sleep(_retry_delay(response, attempt))
    raise AssertionError("unreachable")
