"""所有公开接口共用的 GET 请求（§6「失败处理」）。

- 同一个 host 两次请求的间隔不小于 MIN_INTERVAL；Workday 每家公司一个子域名，但几百家共用一组服务器（wd1、wd5…），
  按服务器组算；
- Cloudflare 要求人机验证时（状态码也是 429）不重试：这是网站在挡自动程序，不是请求太快。同一组服务器连续
  CHALLENGE_LIMIT 次都要验证，REST_SECONDS 内不再请求它（resting）；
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
_BACKOFF_SECONDS = 1             # 只重试一次（config.MAX_RETRIES），等 1 秒
_MAX_WAIT_SECONDS = 60           # 服务端可能要求等几小时，不能真的等
CHALLENGE_LIMIT = 5
REST_SECONDS = 1800

_last_request: dict[str, float] = {}
_challenges: dict[str, tuple[int, float]] = {}      # 服务器组 → (连续几次要求验证, 最近一次的时间)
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


def retry_delay(response: requests.Response | None) -> float:
    """重试前等几秒：优先听服务端的 Retry-After。LLM 调用也用它。"""
    try:
        wanted = float(response.headers["Retry-After"])
    except (AttributeError, KeyError, TypeError, ValueError):
        wanted = _BACKOFF_SECONDS
    return min(max(wanted, 0), _MAX_WAIT_SECONDS)


def is_challenge(response: requests.Response) -> bool:
    return response.headers.get("Cf-Mitigated") == "challenge"


def resting(url: str) -> bool:
    count, last = _challenges.get(_limit_key((urlsplit(url).hostname or "").lower()), (0, 0.0))
    return count >= CHALLENGE_LIMIT and time.monotonic() - last < REST_SECONDS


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
            key = _limit_key(host)
            if is_challenge(response):
                _challenges[key] = (_challenges.get(key, (0, 0.0))[0] + 1, time.monotonic())
                return response
            _challenges.pop(key, None)
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt == config.MAX_RETRIES:
                return response
        time.sleep(retry_delay(response))
    raise AssertionError("unreachable")
