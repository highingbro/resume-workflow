# 来源：application-tracker 的 tracker/llm_client.py（chat_completion），commit ecc67de。
# 改动：
# - 重试次数用 config.MAX_RETRIES（1 次），tracker 默认是 3 次；
# - key 在调用时才从环境变量读，不放进 config 模块；
# - 新增 chat()：返回回复和 token 用量，可选 max_tokens 和 JSON 输出模式；
#   LOG_LLM_REQUESTS=true 时把请求体存到 local/llm_requests/，供隐私检查（§14）。chat_completion 保留原接口。

"""调用大模型（DashScope 兼容接口）。只发送 JD 和开放题需要的内容，不发送个人资料。

网络错误、限流和 5xx 退避后重试，限流时优先听服务端的 Retry-After；
其他 4xx 说明请求或 key 有问题（包括免费额度用完），重试没用，直接失败。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

import requests

from workflow import config

_BACKOFF_SECONDS = (1, 4, 16)
_MAX_WAIT_SECONDS = 60  # 额度用完时服务端可能要求等几小时，不能真的等


class LLMCallError(Exception):
    """没有 key、重试后仍失败，或请求被拒绝。status 是最后一次的 HTTP 状态码（网络错误时为 None）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class LLMReply:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int


def _retry_delay(response: requests.Response | None, attempt: int) -> float:
    try:
        wanted = float(response.headers["Retry-After"])
    except (AttributeError, KeyError, ValueError):
        wanted = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
    return min(max(wanted, 0), _MAX_WAIT_SECONDS)


def _log_request(body: dict) -> None:
    if os.environ.get("LOG_LLM_REQUESTS", "").lower() != "true":
        return
    folder = config.LOCAL_DIR / "llm_requests"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.json"
    (folder / name).write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")


def chat(system_prompt: str, user_content: str, *, max_tokens: int | None = None,
         json_mode: bool = False, model: str | None = None) -> LLMReply:
    """单轮对话，返回回复文字和用量。"""
    api_key = os.environ.get("DASHSCOPE_API_KEY")
    if not api_key:
        raise LLMCallError("没有设置环境变量 DASHSCOPE_API_KEY")
    model = model or config.LLM_MODEL
    body: dict = {
        "model": model,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}],
        "temperature": 0,
    }
    if max_tokens:
        body["max_tokens"] = max_tokens
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    _log_request(body)
    problem, status = "", None
    for attempt in range(config.MAX_RETRIES + 1):
        response = None
        started = time.monotonic()
        try:
            response = requests.post(
                f"{config.LLM_BASE_URL.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
                timeout=config.LLM_TIMEOUT,
            )
        except requests.RequestException as exc:
            problem, status = f"网络错误（{type(exc).__name__}）", None
        else:
            if response.status_code == 200:
                try:
                    data = response.json()
                    usage = data.get("usage") or {}
                    return LLMReply(data["choices"][0]["message"]["content"] or "", data.get("model") or model,
                                    int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0),
                                    int((time.monotonic() - started) * 1000))
                except (ValueError, LookupError, TypeError) as exc:
                    raise LLMCallError("返回的格式不对", 200) from exc
            problem, status = f"HTTP {response.status_code}：{response.text[:200]}", response.status_code
            if response.status_code != 429 and response.status_code < 500:
                raise LLMCallError(problem, status)
        if attempt < config.MAX_RETRIES:
            time.sleep(_retry_delay(response, attempt))
    raise LLMCallError(f"重试 {config.MAX_RETRIES} 次后仍失败：{problem}", status)


def chat_completion(system_prompt: str, user_content: str) -> str:
    """单轮对话，返回回复文字（tracker 原来的接口）。"""
    return chat(system_prompt, user_content).text
