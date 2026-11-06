from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from reporelay.model import (
    ChatCompletionsModel,
    HTTPModelTransport,
    ModelOutputInvalid,
    ModelUnavailable,
)


@dataclass(frozen=True)
class FakeTransport:
    status: int
    body: bytes
    error: OSError | None = None

    def post(self, body: bytes) -> tuple[int, bytes]:
        if self.error is not None:
            raise self.error
        return self.status, self.body


@dataclass
class CapturingTransport:
    status: int
    body: bytes
    sent: list[bytes] = field(default_factory=list)

    def post(self, body: bytes) -> tuple[int, bytes]:
        self.sent.append(body)
        return self.status, self.body


def _response(content: str, *, usage: dict[str, int] | None = None) -> bytes:
    data: dict[str, object] = {
        "choices": [{"message": {"content": content}}],
    }
    if usage is not None:
        data["usage"] = usage
    return json.dumps(data).encode()


def _model(transport: FakeTransport) -> ChatCompletionsModel:
    return ChatCompletionsModel(
        "http://127.0.0.1:1234/v1",
        "qwen2.5-coder-3b-instruct",
        timeout=2,
        max_tokens=64,
        transport=transport,
    )


def test_parses_fenced_json_and_usage() -> None:
    content = '```json\n{"path": "calc.py", "content": "def add(a, b):\\n    return a + b"}\n```'
    model = _model(
        FakeTransport(
            200,
            _response(
                content,
                usage={
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                },
            ),
        )
    )
    patch = model.propose_patch(
        "fix add", {"calc.py": "def add(a, b):\n    return a - b\n"}
    )
    assert patch.path == "calc.py"
    assert "a + b" in patch.content
    assert patch.usage.prompt_tokens == 11
    assert patch.usage.completion_tokens == 7
    assert patch.usage.total_tokens == 18


def test_missing_usage_is_recorded_as_zero() -> None:
    model = _model(FakeTransport(200, _response('{"path": "calc.py", "content": "x"}')))
    patch = model.propose_patch("fix", {"calc.py": "x"})
    assert patch.usage.total_tokens == 0


def test_invalid_json_output_is_rejected() -> None:
    model = _model(FakeTransport(200, _response("not json")))
    with pytest.raises(ModelOutputInvalid):
        model.propose_patch("fix", {"calc.py": "x"})


def test_traversal_path_is_rejected() -> None:
    content = '{"path": "../etc/passwd", "content": "x"}'
    model = _model(FakeTransport(200, _response(content)))
    with pytest.raises(ModelOutputInvalid):
        model.propose_patch("fix", {"calc.py": "x"})


def test_absolute_path_is_rejected() -> None:
    content = '{"path": "/etc/passwd", "content": "x"}'
    model = _model(FakeTransport(200, _response(content)))
    with pytest.raises(ModelOutputInvalid):
        model.propose_patch("fix", {"calc.py": "x"})


def test_transport_error_is_unavailable() -> None:
    model = _model(FakeTransport(200, b"", error=OSError("down")))
    with pytest.raises(ModelUnavailable):
        model.propose_patch("fix", {"calc.py": "x"})


def test_non_200_is_unavailable() -> None:
    model = _model(FakeTransport(503, b"{}"))
    with pytest.raises(ModelUnavailable):
        model.propose_patch("fix", {"calc.py": "x"})


def test_unsafe_input_path_is_rejected() -> None:
    model = _model(FakeTransport(200, _response('{"path": "calc.py", "content": "x"}')))
    with pytest.raises(ModelOutputInvalid):
        model.propose_patch("fix", {"../outside.py": "x"})


def test_transport_adds_bearer_header_only_with_api_key() -> None:
    authenticated = HTTPModelTransport(
        "https://api.deepseek.com/v1",
        2,
        api_key="sk-test-12345678",
    )
    assert authenticated._headers()["Authorization"] == "Bearer sk-test-12345678"
    anonymous = HTTPModelTransport("http://127.0.0.1:1234/v1", 2)
    assert "Authorization" not in anonymous._headers()


def test_invalid_api_key_is_rejected() -> None:
    with pytest.raises(ValueError):
        HTTPModelTransport(
            "https://api.deepseek.com/v1",
            2,
            api_key="bad\nkey",
        )


def test_deepseek_thinking_can_be_disabled() -> None:
    transport = CapturingTransport(
        200, _response('{"path": "calc.py", "content": "x"}')
    )
    model = ChatCompletionsModel(
        "https://api.deepseek.com/v1",
        "deepseek-flash",
        timeout=2,
        max_tokens=64,
        api_key="sk-test-12345678",
        thinking=False,
        transport=transport,
    )
    model.propose_patch("fix", {"calc.py": "x"})
    payload = json.loads(transport.sent[0])
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["model"] == "deepseek-flash"
    assert "api_key" not in payload
    assert "sk-test-12345678" not in transport.sent[0].decode("utf-8")


def test_thinking_field_is_omitted_for_local_model() -> None:
    transport = CapturingTransport(
        200, _response('{"path": "calc.py", "content": "x"}')
    )
    model = ChatCompletionsModel(
        "http://127.0.0.1:1234/v1",
        "qwen2.5-coder-3b-instruct",
        timeout=2,
        max_tokens=64,
        transport=transport,
    )
    model.propose_patch("fix", {"calc.py": "x"})
    assert "thinking" not in json.loads(transport.sent[0])
