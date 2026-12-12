import pytest
import requests

from harness.config import Settings
from harness.llm import ContextOverflowError, LLMClient, LLMError, Usage

OK = {"choices": [{"message": {"content": "hi", "tool_calls": None}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 100, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 64}}}


class Resp:
    def __init__(self, status, body=None, text=None, headers=None):
        self.status_code, self._body = status, body
        self.text = text if text is not None else (str(body) if body else "")
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def post(self, *a, **k):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def client(*responses):
    sess = Session(*responses)
    return LLMClient(Settings(max_retries=3), session=sess, sleep=lambda s: None), sess


def test_retries_transient_errors():
    c, sess = client(requests.ConnectionError("boom"), Resp(503, text="busy"), Resp(200, text="garbage"), Resp(200, OK))
    r = c.chat([{"role": "user", "content": "x"}])
    assert r.content == "hi" and r.usage.cached_tokens == 64 and sess.calls == 4


def test_overflow_is_typed():
    c, _ = client(Resp(400, text='{"error": "This model\'s maximum context length is 8192 tokens"}'))
    with pytest.raises(ContextOverflowError):
        c.chat([])


def test_other_client_errors_fail_fast():
    c, sess = client(Resp(401, text="bad key"))
    with pytest.raises(LLMError, match="401"):
        c.chat([])
    assert sess.calls == 1


def test_gives_up_after_retries():
    c, _ = client(*[Resp(500, text="x")] * 4)
    with pytest.raises(LLMError, match="after 4 attempts"):
        c.chat([])


def test_extra_body_is_merged_but_cannot_touch_harness_fields():
    sent = {}

    class Capture(Session):
        def post(self, url, json=None, **k):
            sent.update(json)
            return super().post()

    c = LLMClient(Settings(extra_body='{"reasoning": {"effort": "low"}, "provider": {"order": ["x"]}}'),
                  session=Capture(Resp(200, OK)), sleep=lambda s: None)
    c.chat([{"role": "user", "content": "x"}], max_tokens=50)
    assert sent["reasoning"] == {"effort": "low"} and sent["provider"] == {"order": ["x"]} and sent["max_tokens"] == 50
    for bad in ('{"max_tokens": 9}', "[1]", "{oops"):
        with pytest.raises(ValueError, match="HARNESS_EXTRA_BODY"):
            Settings(extra_body=bad)


def test_usage_reads_provider_cost_and_reasoning():
    u = Usage.parse({"prompt_tokens": 32, "completion_tokens": 5, "cost": 2.79e-06,
                     "completion_tokens_details": {"reasoning_tokens": 4}})
    assert u.cost == 2.79e-06 and u.reasoning_tokens == 4
    assert Usage.parse({"prompt_tokens": 1}).cost is None
