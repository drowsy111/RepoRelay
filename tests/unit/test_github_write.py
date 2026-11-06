from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any

import pytest

from reporelay.github_write import (
    GitHubWriteClient,
    GitHubWriteError,
    GitHubWriteUnavailable,
    WriteResponse,
)


@dataclass
class FakeTransport:
    responses: list[WriteResponse | Exception]
    calls: list[tuple[str, str, str, dict[str, Any] | None]] = field(
        default_factory=list
    )

    def request(
        self,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None,
    ) -> WriteResponse:
        self.calls.append((method, path, token, body))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _client(
    responses: list[WriteResponse | Exception],
) -> tuple[GitHubWriteClient, FakeTransport]:
    transport = FakeTransport(responses)
    return (
        GitHubWriteClient(
            "drowsy111", "agent-demo", "dummy-token", transport=transport
        ),
        transport,
    )


def test_get_branch_uses_allowlisted_get() -> None:
    client, transport = _client([WriteResponse(200, {"object": {"sha": "a" * 40}})])
    assert client.get_branch("main") == "a" * 40
    method, path, token, body = transport.calls[0]
    assert method == "GET"
    assert path == "/repos/drowsy111/agent-demo/git/ref/heads/main"
    assert token == "dummy-token"
    assert body is None


def test_missing_branch_returns_none() -> None:
    client, _ = _client([WriteResponse(404, {"message": "Not Found"})])
    assert client.get_branch("missing") is None


def test_create_blob_encodes_base64() -> None:
    client, transport = _client([WriteResponse(201, {"sha": "b" * 40})])
    assert client.create_blob(b"hello") == "b" * 40
    method, path, _, body = transport.calls[0]
    assert method == "POST"
    assert path == "/repos/drowsy111/agent-demo/git/blobs"
    assert body == {
        "content": base64.b64encode(b"hello").decode("ascii"),
        "encoding": "base64",
    }


def test_create_tree_uses_base_tree_and_entries() -> None:
    entry = {
        "path": "calc.py",
        "mode": "100644",
        "type": "blob",
        "sha": "c" * 40,
    }
    client, transport = _client([WriteResponse(201, {"sha": "d" * 40})])
    assert client.create_tree("e" * 40, [entry]) == "d" * 40
    method, path, _, body = transport.calls[0]
    assert method == "POST"
    assert path == "/repos/drowsy111/agent-demo/git/trees"
    assert body == {"base_tree": "e" * 40, "tree": [entry]}


def test_create_commit_and_ref() -> None:
    client, transport = _client(
        [
            WriteResponse(201, {"sha": "1" * 40}),
            WriteResponse(201, {"ref": "refs/heads/reporelay/fix-issue-42-abcdef12"}),
        ]
    )
    assert client.create_commit("fix", "2" * 40, ["3" * 40]) == "1" * 40
    assert client.create_ref("reporelay/fix-issue-42-abcdef12", "1" * 40) == {
        "ref": "refs/heads/reporelay/fix-issue-42-abcdef12"
    }
    commit_body = transport.calls[0][3]
    assert commit_body == {
        "message": "fix",
        "tree": "2" * 40,
        "parents": ["3" * 40],
    }
    ref_body = transport.calls[1][3]
    assert ref_body == {
        "ref": "refs/heads/reporelay/fix-issue-42-abcdef12",
        "sha": "1" * 40,
    }


def test_find_pull_request_matches_head_and_base() -> None:
    response = [
        {
            "number": 7,
            "head": {"ref": "reporelay/fix-issue-42-abcdef12"},
            "base": {"ref": "main"},
        },
        {
            "number": 8,
            "head": {"ref": "other"},
            "base": {"ref": "main"},
        },
    ]
    client, transport = _client([WriteResponse(200, response)])
    pull = client.find_pull_request("reporelay/fix-issue-42-abcdef12", "main")
    assert pull is not None
    assert pull["number"] == 7
    method, path, _, _ = transport.calls[0]
    assert method == "GET"
    assert path.startswith("/repos/drowsy111/agent-demo/pulls?")
    assert "state=all" in path
    assert "base=main" in path


def test_create_pull_request_uses_allowlisted_endpoint() -> None:
    client, transport = _client(
        [WriteResponse(201, {"number": 9, "html_url": "https://example/9"})]
    )
    pull = client.create_pull_request(
        "fix", "reporelay/fix-issue-42-abcdef12", "main", "body"
    )
    assert pull["number"] == 9
    method, path, _, body = transport.calls[0]
    assert method == "POST"
    assert path == "/repos/drowsy111/agent-demo/pulls"
    assert body == {
        "title": "fix",
        "head": "reporelay/fix-issue-42-abcdef12",
        "base": "main",
        "body": "body",
    }


def test_write_error_is_raised_without_token() -> None:
    client, _ = _client([WriteResponse(403, {"message": "Forbidden"})])
    with pytest.raises(GitHubWriteError) as caught:
        client.create_blob(b"x")
    assert caught.value.status == 403
    assert "dummy-token" not in str(caught.value)


def test_transport_failure_is_unknown() -> None:
    client, _ = _client([OSError("network down")])
    with pytest.raises(GitHubWriteUnavailable) as caught:
        client.create_blob(b"x")
    assert caught.value.unknown is True


def test_only_get_and_post_are_allowed() -> None:
    client, _ = _client([])
    with pytest.raises(ValueError):
        client._request("PATCH", "/repos/x/y")


def test_branch_and_path_traversal_are_rejected() -> None:
    client, transport = _client([])
    with pytest.raises(ValueError):
        client.get_branch("../main")
    with pytest.raises(ValueError):
        client.create_tree(
            "a" * 40,
            [
                {
                    "path": "../escape",
                    "mode": "100644",
                    "type": "blob",
                    "sha": "b" * 40,
                }
            ],
        )
    assert transport.calls == []
