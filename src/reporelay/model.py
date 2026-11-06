"""OpenAI-compatible model client that produces bounded, structured shadow patches."""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_ISSUE_BYTES = 16 * 1024
_MAX_INPUT_BYTES = 64 * 1024
_MAX_PATCH_BYTES = 128 * 1024
_MODEL_PATH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_API_KEY = re.compile(r"[\x21-\x7e]{8,512}")


class ModelError(RuntimeError):
    """The model could not provide a usable patch."""


class ModelUnavailable(ModelError):
    """The model endpoint is unreachable or returned an invalid response."""


class ModelOutputInvalid(ModelError):
    """The model output is not a valid bounded patch."""


@dataclass(frozen=True)
class ModelUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class ModelPatch:
    path: str
    content: str
    usage: ModelUsage
    raw_output: str


class ModelTransport(Protocol):
    def post(self, body: bytes) -> tuple[int, bytes]: ...


class HTTPModelTransport:
    def __init__(
        self,
        base_url: str,
        timeout: float,
        *,
        api_key: str | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("model base URL must be HTTP(S)")
        if parts.username is not None or parts.password is not None:
            raise ValueError("model base URL must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("model base URL must not contain query or fragment")
        if api_key is not None and not _API_KEY.fullmatch(api_key):
            raise ValueError("model API key is invalid")
        self._scheme = parts.scheme
        self._host = parts.hostname
        self._port = parts.port
        self._path = parts.path.rstrip("/") + "/chat/completions"
        self._timeout = timeout
        self._api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def post(self, body: bytes) -> tuple[int, bytes]:
        connection_class = (
            http.client.HTTPSConnection
            if self._scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_class(self._host, self._port, timeout=self._timeout)
        try:
            connection.request(
                "POST",
                self._path,
                body=body,
                headers=self._headers(),
            )
            response = connection.getresponse()
            data = response.read(_MAX_RESPONSE_BYTES + 1)
            return response.status, data
        finally:
            connection.close()


class ChatCompletionsModel:
    """Client for OpenAI-compatible chat completion endpoints.

    ``api_key`` is optional so the same client can call an unauthenticated
    local LM Studio endpoint. ``thinking`` is a DeepSeek extension; leave it
    as ``None`` for endpoints that do not support the field.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        timeout: float = 60.0,
        max_tokens: int = 800,
        api_key: str | None = None,
        thinking: bool | None = None,
        transport: ModelTransport | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", model):
            raise ValueError("model name is invalid")
        if not 0 < max_tokens <= 8192:
            raise ValueError("model max tokens is invalid")
        if thinking is not None and type(thinking) is not bool:
            raise ValueError("model thinking flag is invalid")
        self.model = model
        self.max_tokens = max_tokens
        self._thinking = thinking
        self.transport = (
            transport
            if transport is not None
            else HTTPModelTransport(base_url, timeout, api_key=api_key)
        )

    def propose_patch(self, issue_text: str, files: dict[str, str]) -> ModelPatch:
        if len(issue_text.encode("utf-8")) > _MAX_ISSUE_BYTES:
            raise ModelOutputInvalid("issue text exceeds the input limit")
        if not files:
            raise ModelOutputInvalid("no repository files were provided")
        body = self._request_body(issue_text, files)
        try:
            status, response_body = self.transport.post(body)
        except (OSError, http.client.HTTPException) as exc:
            raise ModelUnavailable("model endpoint is unavailable") from exc
        if status != 200:
            raise ModelUnavailable(f"model endpoint returned {status}")
        if len(response_body) > _MAX_RESPONSE_BYTES:
            raise ModelUnavailable("model response exceeds the limit")
        return self._parse_response(response_body)

    def _request_body(self, issue_text: str, files: dict[str, str]) -> bytes:
        sections: list[str] = []
        total = 0
        for path in sorted(files):
            if not _MODEL_PATH.fullmatch(path) or ".." in path.split("/"):
                raise ModelOutputInvalid("repository file path is invalid")
            content = files[path]
            encoded = content.encode("utf-8")
            total += len(encoded)
            if total > _MAX_INPUT_BYTES:
                raise ModelOutputInvalid("repository input exceeds the limit")
            sections.append(f"--- {path} ---\n{content}")
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a careful Python code fixer. Return ONLY a JSON "
                    'object with keys "path" and "content". "content" must be '
                    "the full corrected file. Do not modify tests. Do not "
                    "include markdown fences or explanations."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Issue:\n{issue_text}\n\nRepository files:\n\n"
                    + "\n\n".join(sections)
                    + "\n\nReturn the corrected file as JSON."
                ),
            },
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": self.max_tokens,
        }
        if self._thinking is not None:
            payload["thinking"] = {"type": "enabled" if self._thinking else "disabled"}
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _parse_response(self, data: bytes) -> ModelPatch:
        try:
            response = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ModelUnavailable("model response is not valid JSON") from exc
        if not isinstance(response, dict):
            raise ModelUnavailable("model response is not an object")
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelUnavailable("model response has no choices")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ModelUnavailable("model choice is invalid")
        message = choice.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ModelUnavailable("model message is invalid")
        raw_output = message["content"]
        usage = self._usage(response.get("usage"))
        patch = self._parse_patch(raw_output, usage)
        return ModelPatch(
            path=patch.path,
            content=patch.content,
            usage=usage,
            raw_output=raw_output,
        )

    @staticmethod
    def _usage(value: object) -> ModelUsage:
        if not isinstance(value, dict):
            return ModelUsage(0, 0, 0)
        fields = []
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            item = value.get(key, 0)
            if type(item) is not int or item < 0:
                return ModelUsage(0, 0, 0)
            fields.append(item)
        return ModelUsage(*fields)

    @staticmethod
    def _parse_patch(raw_output: str, usage: ModelUsage) -> ModelPatch:
        text = raw_output.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            value: Any = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ModelOutputInvalid("model output is not JSON") from exc
        if not isinstance(value, dict):
            raise ModelOutputInvalid("model output is not an object")
        path = value.get("path")
        content = value.get("content")
        if not isinstance(path, str) or not _MODEL_PATH.fullmatch(path):
            raise ModelOutputInvalid("model patch path is invalid")
        parts = path.split("/")
        if (
            path.startswith("/")
            or "\\" in path
            or "//" in path
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ModelOutputInvalid("model patch path is invalid")
        if not isinstance(content, str):
            raise ModelOutputInvalid("model patch content is invalid")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_PATCH_BYTES:
            raise ModelOutputInvalid("model patch exceeds the size limit")
        if "\x00" in content:
            raise ModelOutputInvalid("model patch contains a NUL byte")
        return ModelPatch(
            path=path, content=content, usage=usage, raw_output=raw_output
        )
