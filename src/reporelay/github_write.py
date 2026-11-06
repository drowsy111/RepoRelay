"""Allowlisted GitHub write client used only by the controlled publisher."""

from __future__ import annotations

import base64
import http.client
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.parse import quote, urlencode

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_PATH = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}")


class GitHubWriteError(RuntimeError):
    """A GitHub write request was rejected or returned an unexpected status."""

    def __init__(
        self, status: int | None, message: str, *, unknown: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.unknown = unknown


class GitHubWriteUnavailable(GitHubWriteError):
    """The write request may have reached GitHub but no usable response arrived."""

    def __init__(self, message: str) -> None:
        super().__init__(None, message, unknown=True)


@dataclass(frozen=True)
class WriteResponse:
    status: int
    body: Any
    location: str | None = None


class WriteTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None,
    ) -> WriteResponse: ...


class HTTPWriteTransport:
    def __init__(self, *, timeout: float = 20.0) -> None:
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        token: str,
        body: dict[str, Any] | None,
    ) -> WriteResponse:
        if method not in {"GET", "POST"}:
            raise ValueError("write transport only allows GET and POST")
        if not path.startswith("/") or "\r" in path or "\n" in path:
            raise ValueError("write path is invalid")
        data = None
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "RepoRelay-Publisher",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPSConnection("api.github.com", timeout=self.timeout)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            payload = response.read(_MAX_RESPONSE_BYTES + 1)
            status = response.status
            location = response.getheader("Location")
        except (OSError, http.client.HTTPException) as exc:
            raise GitHubWriteUnavailable("GitHub write transport failed") from exc
        finally:
            connection.close()
        if len(payload) > _MAX_RESPONSE_BYTES:
            raise GitHubWriteError(status, "GitHub write response exceeds the limit")
        parsed: Any = None
        if payload:
            try:
                parsed = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise GitHubWriteError(
                    status, "GitHub write response is not valid JSON"
                ) from exc
        return WriteResponse(status=status, body=parsed, location=location)


class GitHubWriteClient:
    def __init__(
        self,
        owner: str,
        repository: str,
        token: str,
        *,
        transport: WriteTransport | None = None,
    ) -> None:
        if not _OWNER.fullmatch(owner) or not _REPOSITORY.fullmatch(repository):
            raise ValueError("repository identity is invalid")
        if not token or not token.isprintable():
            raise ValueError("GitHub write token is invalid")
        self.owner = owner
        self.repository = repository
        self.token = token
        self.transport = transport if transport is not None else HTTPWriteTransport()

    @property
    def _repo(self) -> str:
        return f"/repos/{quote(self.owner, safe='')}/{quote(self.repository, safe='')}"

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        allow_404: bool = False,
        allow_list: bool = False,
    ) -> Any:
        if method not in {"GET", "POST"}:
            raise ValueError("publisher only allows GET and POST")
        try:
            response = self.transport.request(method, path, self.token, body)
        except (OSError, http.client.HTTPException) as exc:
            raise GitHubWriteUnavailable("GitHub write transport failed") from exc
        if response.status == 404 and allow_404:
            return None
        if response.status not in {200, 201, 204}:
            message = "GitHub write request failed"
            if isinstance(response.body, dict) and isinstance(
                response.body.get("message"), str
            ):
                message = response.body["message"][:300]
            raise GitHubWriteError(response.status, message)
        if response.status == 204:
            return {}
        if allow_list and isinstance(response.body, list):
            return response.body
        if not isinstance(response.body, dict):
            raise GitHubWriteError(
                response.status, "GitHub write response is not an object"
            )
        return response.body

    @staticmethod
    def _branch(branch: str) -> str:
        if (
            not _BRANCH.fullmatch(branch)
            or branch.startswith("/")
            or branch.endswith("/")
            or "//" in branch
            or ".." in branch.split("/")
        ):
            raise ValueError("branch name is invalid")
        return quote(branch, safe="/")

    @staticmethod
    def _path(path: str) -> str:
        if (
            not _PATH.fullmatch(path)
            or path.startswith("/")
            or "\\" in path
            or "//" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise ValueError("write path is invalid")
        return quote(path, safe="/")

    def get_branch(self, branch: str) -> str | None:
        path = f"{self._repo}/git/ref/heads/{self._branch(branch)}"
        value = self._request("GET", path, allow_404=True)
        if value is None:
            return None
        if not isinstance(value, dict):
            raise GitHubWriteError(200, "branch response is invalid")
        obj = value.get("object")
        if not isinstance(obj, dict):
            raise GitHubWriteError(200, "branch response is invalid")
        sha = obj.get("sha")
        if not isinstance(sha, str):
            raise GitHubWriteError(200, "branch response SHA is invalid")
        if not _SHA.fullmatch(sha):
            raise GitHubWriteError(200, "branch response SHA is invalid")
        return sha

    def get_commit(self, sha: str) -> dict[str, Any]:
        if not _SHA.fullmatch(sha):
            raise ValueError("commit SHA is invalid")
        value = self._request("GET", f"{self._repo}/git/commits/{sha}")
        if not isinstance(value, dict):
            raise GitHubWriteError(200, "commit response is invalid")
        tree = value.get("tree")
        if not isinstance(tree, dict) or not isinstance(tree.get("sha"), str):
            raise GitHubWriteError(200, "commit tree is invalid")
        return cast(dict[str, Any], value)

    def create_blob(self, content: bytes) -> str:
        value = self._request(
            "POST",
            f"{self._repo}/git/blobs",
            {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            },
        )
        if not isinstance(value, dict):
            raise GitHubWriteError(201, "blob response is invalid")
        sha = value.get("sha")
        if not isinstance(sha, str):
            raise GitHubWriteError(201, "blob response is invalid")
        if not _SHA.fullmatch(sha):
            raise GitHubWriteError(201, "blob SHA is invalid")
        return sha

    def create_tree(self, base_tree: str, entries: list[dict[str, str]]) -> str:
        if not _SHA.fullmatch(base_tree):
            raise ValueError("base tree SHA is invalid")
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError("tree entry is invalid")
            self._path(entry.get("path", ""))
            if entry.get("mode") != "100644" or entry.get("type") != "blob":
                raise ValueError("tree entry mode is invalid")
            if not isinstance(entry.get("sha"), str) or not _SHA.fullmatch(
                entry["sha"]
            ):
                raise ValueError("tree entry SHA is invalid")
        value = self._request(
            "POST",
            f"{self._repo}/git/trees",
            {"base_tree": base_tree, "tree": entries},
        )
        if not isinstance(value, dict):
            raise GitHubWriteError(201, "tree response is invalid")
        sha = value.get("sha")
        if not isinstance(sha, str):
            raise GitHubWriteError(201, "tree response is invalid")
        if not _SHA.fullmatch(sha):
            raise GitHubWriteError(201, "tree SHA is invalid")
        return sha

    def create_commit(self, message: str, tree: str, parents: list[str]) -> str:
        if not message or len(message) > 500:
            raise ValueError("commit message is invalid")
        if not _SHA.fullmatch(tree) or not parents:
            raise ValueError("commit input is invalid")
        if any(not _SHA.fullmatch(parent) for parent in parents):
            raise ValueError("commit parent is invalid")
        value = self._request(
            "POST",
            f"{self._repo}/git/commits",
            {"message": message, "tree": tree, "parents": parents},
        )
        if not isinstance(value, dict):
            raise GitHubWriteError(201, "commit response is invalid")
        sha = value.get("sha")
        if not isinstance(sha, str):
            raise GitHubWriteError(201, "commit response is invalid")
        if not _SHA.fullmatch(sha):
            raise GitHubWriteError(201, "commit SHA is invalid")
        return sha

    def create_ref(self, branch: str, sha: str) -> dict[str, Any]:
        if not _SHA.fullmatch(sha):
            raise ValueError("ref SHA is invalid")
        value = self._request(
            "POST",
            f"{self._repo}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": sha},
        )
        if not isinstance(value, dict):
            raise GitHubWriteError(201, "ref response is invalid")
        return cast(dict[str, Any], value)

    def find_pull_request(self, head: str, base: str) -> dict[str, Any] | None:
        query = urlencode(
            {
                "state": "all",
                "head": f"{self.owner}:{head}",
                "base": base,
            }
        )
        value = self._request("GET", f"{self._repo}/pulls?{query}", allow_list=True)
        if value is None:
            return None
        pulls = value.get("_list") if isinstance(value, dict) else value
        if not isinstance(pulls, list):
            return None
        for item in pulls:
            if not isinstance(item, dict):
                continue
            head_value = item.get("head")
            base_value = item.get("base")
            if (
                isinstance(head_value, dict)
                and head_value.get("ref") == head
                and isinstance(base_value, dict)
                and base_value.get("ref") == base
            ):
                return cast(dict[str, Any], item)
        return None

    def create_pull_request(
        self, title: str, head: str, base: str, body: str
    ) -> dict[str, Any]:
        if not title or len(title) > 256:
            raise ValueError("PR title is invalid")
        if len(body.encode("utf-8")) > 64 * 1024:
            raise ValueError("PR body is too large")
        value = self._request(
            "POST",
            f"{self._repo}/pulls",
            {"title": title, "head": head, "base": base, "body": body},
        )
        if not isinstance(value, dict) or not isinstance(value.get("number"), int):
            raise GitHubWriteError(201, "PR response is invalid")
        return cast(dict[str, Any], value)

    def get_pull_request(self, number: int) -> dict[str, Any]:
        if type(number) is not int or number <= 0:
            raise ValueError("PR number is invalid")
        value = self._request("GET", f"{self._repo}/pulls/{number}")
        if not isinstance(value, dict):
            raise GitHubWriteError(200, "PR response is invalid")
        return cast(dict[str, Any], value)
