# 来源：application-tracker 的 tracker/llm_client.py（chat_completion），commit ecc67de。
# 改动：
# - 重试次数用 config.MAX_RETRIES（1 次），tracker 默认是 3 次；
# - key 在调用时才从环境变量读，不放进 config 模块。
# 记 llm_usage 和本机请求日志（§14）在 LLM 抽取那一步（第 1 周第 6 项）再加。

"""调用大模型（DashScope 兼容接口）。只发送 JD 和开放题需要的内容，不发送个人资料。

网络错误、限流和 5xx 退避后重试，限流时优先听服务端的 Retry-After；
其他 4xx 说明请求或 key 有问题，重试没用，直接失败。
"""

from __future__ import annotations

import os
import time

import requests

from workflow import config

_BACKOFF_SECONDS = (1, 4, 16)
_MAX_WAIT_SECONDS = 60  # 额度用完时服务端可能要求等几小时，不能真的等


class LLMCallError(Exception):
    """没有 key、重试后仍失败，或请求被拒绝。"""


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    try:
        wanted = float(response.headers["Retry-After"])
    except (AttributeError, KeyError, ValueError):
        wanted = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
    return min(max(wanted, 0), _MAX_WAIT_SECONDS)


def chat_completion(system_prompt: str, user_content: str) -> str:
    """单轮对话，返回回复文字。"""
    api_key = os.environ.get("DASHSCOPE_API_KEY")
    if not api_key:
        raise LLMCallError("没有设置环境变量 DASHSCOPE_API_KEY")
    problem = ""
    for attempt in range(config.MAX_RETRIES + 1):
        response = None
        try:
            response = requests.post(
                f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": config.LLM_MODEL,
                    "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}],
                    "temperature": 0,
                },
                timeout=config.LLM_TIMEOUT,
            )
        except requests.RequestException as exc:
            problem = f"网络错误（{type(exc).__name__}）"
        else:
            if response.status_code == 200:
                try:
                    return response.json()["choices"][0]["message"]["content"] or ""
                except (ValueError, LookupError, TypeError) as exc:
                    raise LLMCallError("返回的格式不对") from exc
            problem = f"HTTP {response.status_code}：{response.text[:200]}"
            if response.status_code != 429 and response.status_code < 500:
                raise LLMCallError(problem)
        if attempt < config.MAX_RETRIES:
            time.sleep(_retry_delay(response, attempt))
    raise LLMCallError(f"重试 {config.MAX_RETRIES} 次后仍失败：{problem}")
