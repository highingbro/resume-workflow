# 来源：application-tracker 的 tests/test_extract.py（调用部分），commit ecc67de。
# 改动：重试从 3 次改为 1 次，测试相应改写；key 从环境变量读。

import pytest
import requests

from workflow.llm import client


class Response:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self.body, self.headers, self.text = status, body, headers or {}, "problem"

    def json(self):
        return self.body


OK = Response(200, {"choices": [{"message": {"content": "hi"}}]})


def call(monkeypatch, *answers):
    queue, waits = list(answers), []

    def post(*args, **kwargs):
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(client.time, "sleep", waits.append)
    try:
        return client.chat_completion("s", "u"), waits
    except client.LLMCallError as exc:
        return exc, waits


def test_temporary_problem_is_retried_once(monkeypatch):
    assert call(monkeypatch, requests.ConnectionError(), OK) == ("hi", [1])
    limited = Response(429, headers={"Retry-After": "7"})
    assert call(monkeypatch, limited, OK) == ("hi", [7])


def test_gives_up_after_one_retry(monkeypatch):
    error, waits = call(monkeypatch, Response(500), Response(503), OK)
    assert isinstance(error, client.LLMCallError) and "503" in str(error) and waits == [1]


def test_waiting_is_capped(monkeypatch):
    assert call(monkeypatch, Response(429, headers={"Retry-After": "86400"}), OK) == ("hi", [60])


def test_bad_key_fails_at_once(monkeypatch):
    error, waits = call(monkeypatch, Response(401))
    assert "401" in str(error) and waits == []


def test_odd_response_is_reported(monkeypatch):
    error, _ = call(monkeypatch, Response(200, {"error": "x"}))
    assert isinstance(error, client.LLMCallError)


def test_missing_key_fails_before_any_request(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("没有 key 不该发请求"))
    with pytest.raises(client.LLMCallError):
        client.chat_completion("s", "u")


def test_thinking_is_off_and_replies_are_not_capped(monkeypatch):
    bodies = []
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(requests, "post", lambda *a, **k: bodies.append(k["json"]) or OK)
    client.chat("s", "u")
    assert bodies[0]["enable_thinking"] is False and "max_tokens" not in bodies[0]
