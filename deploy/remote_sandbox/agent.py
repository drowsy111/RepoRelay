#!/usr/bin/env python3
"""Stateless mutual-TLS sandbox executor for RepoRelay phase two.

This process runs outside the sandbox, on a dedicated host. It never holds a
GitHub or model credential. Each request receives a bounded snapshot and an
operator-approved test command; the container runs with no network, a read-only
root filesystem, an unprivileged user, and finite CPU, memory, PID, time and
output limits.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_MAX_TASK_BYTES = 20 * 1024 * 1024
_MAX_PATCH_BYTES = 1024 * 1024
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_SAFE_PATH = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}")


class TaskError(RuntimeError):
    pass


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TaskError(f"{name} must be an object")
    return value


def _integer(value: object, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise TaskError(f"{name} is out of range")
    return value


def _safe_path(value: object) -> str:
    if not isinstance(value, str) or not _SAFE_PATH.fullmatch(value):
        raise TaskError("path is invalid")
    parts = value.split("/")
    if (
        value.startswith("/")
        or "\\" in value
        or "//" in value
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise TaskError("path is invalid")
    return value


def _config(path: str) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    config = _object(value, "config")
    required = (
        "listen_host",
        "listen_port",
        "ca_file",
        "cert_file",
        "key_file",
        "worker_token_file",
        "client_cert_sha256",
        "docker",
        "image",
        "work_root",
    )
    for key in required:
        if key not in config:
            raise SystemExit(f"missing config key: {key}")
    if not isinstance(config["listen_host"], str):
        raise SystemExit("listen_host is invalid")
    if not 1 <= int(config["listen_port"]) <= 65535:
        raise SystemExit("listen_port is invalid")
    if not _SHA256.fullmatch(str(config["image"])):
        raise SystemExit("image must be a sha256 digest")
    if not re.fullmatch(r"[0-9a-f]{64}", str(config["client_cert_sha256"])):
        raise SystemExit("client_cert_sha256 is invalid")
    return config


class Sandbox:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.docker = str(config["docker"])
        self.image = str(config["image"])
        self.work_root = Path(str(config["work_root"]))
        self.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.work_root.is_absolute() or self.work_root.stat().st_mode & 0o077:
            raise SystemExit("work_root must be an absolute private directory")
        self.max_timeout = int(config.get("max_timeout_seconds", 300))
        self.max_memory = int(config.get("max_memory_mb", 1024))
        self.max_disk = int(config.get("max_disk_mb", 2048))
        self.max_pids = int(config.get("max_pids", 128))
        self.max_output = int(config.get("max_output_bytes", _MAX_OUTPUT_BYTES))
        self._active: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def execute(self, task: dict[str, Any]) -> dict[str, Any]:
        task_id = self._task_id(task)
        snapshot = self._snapshot(task)
        patch = self._patch(task)
        command = self._command(task)
        limits = self._limits(task)
        allowed = self._patterns(task.get("allowed_write_paths"), "allowed_write_paths")
        forbidden = self._patterns(
            task.get("forbidden_write_paths", []), "forbidden_write_paths"
        )
        path = patch["path"]
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in allowed):
            raise TaskError("patch path is not allowed")
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in forbidden):
            raise TaskError("patch path is forbidden")

        cancel = threading.Event()
        with self._lock:
            self._active[task_id] = cancel
        workdir = Path(tempfile.mkdtemp(prefix=f"task-{task_id}-", dir=self.work_root))
        mounted = False
        try:
            self._mount_workspace(workdir, limits["disk_mb"])
            mounted = True
            self._extract(snapshot, workdir)
            for root, directories, files in os.walk(workdir):
                for name in directories:
                    os.chown(os.path.join(root, name), 65534, 65534)
                for name in files:
                    os.lchown(os.path.join(root, name), 65534, 65534)
            os.chown(workdir, 65534, 65534)
            baseline_digest, baseline_files = tree_digest(workdir)
            baseline = self._run(task_id, "baseline", workdir, command, limits, cancel)
            candidate_digest = None
            candidate_files: list[dict[str, Any]] = []
            candidate: dict[str, Any] | None = None
            if not cancel.is_set():
                self._apply_patch(workdir, path, patch["content"])
                candidate_digest, candidate_files = tree_digest(workdir)
                candidate = self._run(
                    task_id, "candidate", workdir, command, limits, cancel
                )
            return {
                "task_id": task_id,
                "cancelled": cancel.is_set(),
                "baseline": baseline,
                "candidate": candidate,
                "baseline_tree_digest": baseline_digest,
                "candidate_tree_digest": candidate_digest,
                "baseline_files": baseline_files,
                "candidate_files": candidate_files,
            }
        finally:
            with self._lock:
                self._active.pop(task_id, None)
            self.cancel(task_id)
            if mounted:
                self._unmount_workspace(workdir)
            shutil.rmtree(workdir, ignore_errors=True)

    def cancel(self, task_id: str) -> None:
        with self._lock:
            event = self._active.get(task_id)
            if event is not None:
                event.set()
        self._kill_label(task_id)

    def cleanup(self, task_id: str) -> None:
        self.cancel(task_id)
        self._kill_label(task_id)

    def _kill_label(self, task_id: str) -> None:
        try:
            result = subprocess.run(
                [
                    self.docker,
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=io.reporelay.task={task_id}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return
        for container in result.stdout.split():
            if not re.fullmatch(r"[0-9a-f]{12,64}", container):
                continue
            for action in (("kill", container), ("rm", "-f", container)):
                subprocess.run(
                    [self.docker, *action],
                    capture_output=True,
                    timeout=10,
                    env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                    check=False,
                )

    @staticmethod
    def _task_id(task: dict[str, Any]) -> str:
        value = task.get("task_id")
        if not isinstance(value, str):
            raise TaskError("task_id is invalid")
        try:
            return str(uuid.UUID(value))
        except ValueError as exc:
            raise TaskError("task_id is invalid") from exc

    @staticmethod
    def _snapshot(task: dict[str, Any]) -> bytes:
        value = task.get("snapshot_b64")
        if not isinstance(value, str):
            raise TaskError("snapshot is required")
        try:
            data = base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise TaskError("snapshot is invalid") from exc
        if not data or len(data) > _MAX_TASK_BYTES:
            raise TaskError("snapshot exceeds the limit")
        return data

    @staticmethod
    def _patch(task: dict[str, Any]) -> dict[str, str]:
        patch = _object(task.get("patch"), "patch")
        path = _safe_path(patch.get("path"))
        content = patch.get("content")
        if not isinstance(content, str):
            raise TaskError("patch content is invalid")
        encoded = content.encode("utf-8")
        if len(encoded) > _MAX_PATCH_BYTES or "\x00" in content:
            raise TaskError("patch content exceeds the limit")
        return {"path": path, "content": content}

    @staticmethod
    def _command(task: dict[str, Any]) -> list[str]:
        value = task.get("test_command")
        if not isinstance(value, list) or not 1 <= len(value) <= 64:
            raise TaskError("test_command is invalid")
        command: list[str] = []
        for item in value:
            if (
                not isinstance(item, str)
                or not 1 <= len(item) <= 4096
                or "\x00" in item
            ):
                raise TaskError("test_command is invalid")
            command.append(item)
        return command

    def _limits(self, task: dict[str, Any]) -> dict[str, Any]:
        value = _object(task.get("limits"), "limits")
        return {
            "timeout_seconds": _integer(
                value.get("timeout_seconds"),
                "timeout_seconds",
                1,
                self.max_timeout,
            ),
            "memory_mb": _integer(
                value.get("memory_mb"), "memory_mb", 64, self.max_memory
            ),
            "disk_mb": _integer(value.get("disk_mb"), "disk_mb", 64, self.max_disk),
            "pids": _integer(value.get("pids"), "pids", 8, self.max_pids),
            "cpus": min(max(float(value.get("cpus", 1.0)), 0.1), 8.0),
            "output_bytes": _integer(
                value.get("output_bytes"),
                "output_bytes",
                1024,
                self.max_output,
            ),
        }

    def _mount_workspace(self, workdir: Path, disk_mb: int) -> None:
        try:
            result = subprocess.run(
                [
                    "/usr/bin/mount",
                    "-t",
                    "tmpfs",
                    "-o",
                    f"size={disk_mb}m,mode=0700",
                    "tmpfs",
                    str(workdir),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise TaskError("workspace quota could not be enforced") from exc
        if result.returncode != 0:
            raise TaskError("workspace quota could not be enforced")

    @staticmethod
    def _unmount_workspace(workdir: Path) -> None:
        for flags in ((), ("-l",)):
            try:
                result = subprocess.run(
                    ["/usr/bin/umount", *flags, str(workdir)],
                    capture_output=True,
                    timeout=10,
                    env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return
            if result.returncode == 0:
                return
        sys.stderr.write(f"could not unmount workspace {workdir}\n")

    @staticmethod
    def _patterns(value: object, name: str) -> list[str]:
        if not isinstance(value, list) or len(value) > 64:
            raise TaskError(f"{name} is invalid")
        patterns: list[str] = []
        for item in value:
            if (
                not isinstance(item, str)
                or not 1 <= len(item) <= 200
                or item.startswith("/")
                or ".." in item.split("/")
            ):
                raise TaskError(f"{name} is invalid")
            patterns.append(item)
        return patterns

    def _extract(self, data: bytes, destination: Path) -> None:
        try:
            archive = tarfile.open(  # noqa: SIM115 - closed by the with block below
                fileobj=io.BytesIO(data), mode="r:gz"
            )
        except (tarfile.TarError, OSError) as exc:
            raise TaskError("snapshot archive is invalid") from exc
        with archive:
            members = archive.getmembers()
            if not 1 <= len(members) <= 20000:
                raise TaskError("snapshot entry count is invalid")
            names = [member.name for member in members if member.isreg()]
            prefix = _common_prefix(names)
            total = 0
            for member in members:
                if member.isdir():
                    continue
                if not member.isreg():
                    raise TaskError("snapshot contains a non-regular entry")
                parts = member.name.split("/")
                if prefix is not None and parts and parts[0] == prefix:
                    parts = parts[1:]
                if not parts or any(
                    part in {"", ".", ".."}
                    or any(ord(char) < 32 or ord(char) == 127 for char in part)
                    for part in parts
                ):
                    raise TaskError("snapshot path is invalid")
                relative = "/".join(parts)
                if not _SAFE_PATH.fullmatch(relative):
                    raise TaskError("snapshot path is invalid")
                target = destination.joinpath(*parts)
                resolved_parent = target.parent.resolve()
                if not resolved_parent.is_relative_to(destination):
                    raise TaskError("snapshot path escapes the workspace")
                resolved_parent.mkdir(parents=True, exist_ok=True)
                if member.size < 0 or member.size > 32 * 1024 * 1024:
                    raise TaskError("snapshot file is too large")
                total += member.size
                if total > 128 * 1024 * 1024:
                    raise TaskError("snapshot total size is too large")
                source = archive.extractfile(member)
                if source is None:
                    raise TaskError("snapshot file cannot be read")
                try:
                    descriptor = os.open(
                        target,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        member.mode & 0o111 and 0o700 or 0o600,
                    )
                except OSError as exc:
                    raise TaskError("snapshot contains conflicting paths") from exc
                with os.fdopen(descriptor, "wb") as output:
                    remaining = member.size
                    while remaining:
                        chunk = source.read(min(65536, remaining))
                        if not chunk:
                            raise TaskError("snapshot file is truncated")
                        output.write(chunk)
                        remaining -= len(chunk)

    def _apply_patch(self, workdir: Path, path: str, content: str) -> None:
        target = workdir.joinpath(*path.split("/"))
        parent = target.parent.resolve()
        if not parent.is_relative_to(workdir) or not parent.is_dir():
            raise TaskError("patch parent is invalid")
        if target.exists() and target.is_symlink():
            raise TaskError("patch target is a symlink")
        descriptor = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(content)

    def _run(
        self,
        task_id: str,
        phase: str,
        workdir: Path,
        command: list[str],
        limits: dict[str, Any],
        cancel: threading.Event,
    ) -> dict[str, Any]:
        name = f"reporelay-{task_id}-{phase}-{uuid.uuid4().hex[:8]}"
        args = [
            self.docker,
            "run",
            "--name",
            name,
            "--label",
            f"io.reporelay.task={task_id}",
            "--label",
            f"io.reporelay.phase={phase}",
            "--network",
            "none",
            "--read-only",
            "--user",
            "65534:65534",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(limits["pids"]),
            "--memory",
            f"{limits['memory_mb']}m",
            "--memory-swap",
            f"{limits['memory_mb']}m",
            "--cpus",
            str(limits["cpus"]),
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "HOME=/tmp",
            "-v",
            f"{workdir}:/workspace:rw",
            "-w",
            "/workspace",
            self.image,
            *command,
        ]
        start = time.monotonic()
        try:
            process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
            )
        except OSError as exc:
            raise TaskError("sandbox could not start") from exc
        output = bytearray()
        over_limit = threading.Event()
        reader = threading.Thread(
            target=_read_output,
            args=(process, output, limits["output_bytes"], over_limit),
            daemon=True,
        )
        reader.start()
        deadline = start + limits["timeout_seconds"]
        timed_out = False
        while process.poll() is None:
            if cancel.is_set() or over_limit.is_set():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.1)
        if process.poll() is None:
            subprocess.run(
                [self.docker, "kill", name],
                capture_output=True,
                timeout=10,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                check=False,
            )
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        reader.join(timeout=5)
        inspect = self._inspect(name)
        subprocess.run(
            [self.docker, "rm", "-f", name],
            capture_output=True,
            timeout=10,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
            check=False,
        )
        output_bytes = bytes(output)
        return {
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "cancelled": cancel.is_set(),
            "output_limited": over_limit.is_set(),
            "output": output_bytes.decode("utf-8", "replace"),
            "output_sha256": hashlib.sha256(output_bytes).hexdigest(),
            "output_size": len(output_bytes),
            "duration_ms": int((time.monotonic() - start) * 1000),
            "inspect": inspect,
        }

    def _inspect(self, name: str) -> dict[str, Any]:
        try:
            result = subprocess.run(
                [self.docker, "inspect", name, "--format", "{{json .State}}"],
                capture_output=True,
                text=True,
                timeout=10,
                env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if result.returncode != 0:
            return {}
        try:
            value = json.loads(result.stdout)
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {
            key: value.get(key)
            for key in ("ExitCode", "OOMKilled", "Error", "StartedAt", "FinishedAt")
        }


def _common_prefix(names: list[str]) -> str | None:
    if not names:
        return None
    first = names[0].split("/")
    if len(first) < 2:
        return None
    prefix = first[0]
    for name in names:
        parts = name.split("/")
        if len(parts) < 2 or parts[0] != prefix:
            return None
    return prefix


def _read_output(
    process: subprocess.Popen[bytes],
    output: bytearray,
    limit: int,
    over_limit: threading.Event,
) -> None:
    if process.stdout is None:
        return
    while True:
        chunk = process.stdout.read(65536)
        if not chunk:
            return
        remaining = limit - len(output)
        if remaining > 0:
            output.extend(chunk[:remaining])
        if len(chunk) > remaining:
            over_limit.set()


def tree_digest(root: Path) -> tuple[str, list[dict[str, Any]]]:
    items: list[tuple[str, int, str]] = []
    for current, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(
            name
            for name in directories
            if name
            not in {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
            and not os.path.islink(os.path.join(current, name))
        )
        for name in sorted(names):
            path = Path(current) / name
            if path.is_symlink() or name.endswith(".pyc"):
                continue
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            file_hash = hashlib.sha256()
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as file:
                while True:
                    chunk = file.read(65536)
                    if not chunk:
                        break
                    file_hash.update(chunk)
            items.append((relative, path.stat().st_size, file_hash.hexdigest()))
    items.sort()
    digest = hashlib.sha256()
    for relative, size, item_hash in items:
        digest.update(f"{relative}\0{size}\0{item_hash}\n".encode())
    files = [
        {"path": relative, "sha256": item_hash, "size": size}
        for relative, size, item_hash in items
    ]
    return digest.hexdigest(), files


class Handler(BaseHTTPRequestHandler):
    server_version = "RepoRelaySandbox/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def sandbox(self) -> Sandbox:
        return self.server.sandbox  # type: ignore[attr-defined]

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format: str, *args: object) -> None:
        status = args[0] if args else ""
        sys.stderr.write(f"{self.command} {self.path} {status}\n")

    def _authorized(self) -> bool:
        token = self.headers.get("Authorization", "")
        expected = f"Bearer {self.server.token}"  # type: ignore[attr-defined]
        if not hmac.compare_digest(token, expected):
            return False
        certificate = self.connection.getpeercert(binary_form=True)
        if certificate is None:
            return False
        digest = hashlib.sha256(certificate).hexdigest()
        return hmac.compare_digest(
            digest,
            self.server.client_cert_sha256,  # type: ignore[attr-defined]
        )

    def _body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length")
        if length is None or not length.isdecimal():
            raise TaskError("Content-Length is required")
        size = int(length)
        if not 0 < size <= self.server.max_task_bytes:  # type: ignore[attr-defined]
            raise TaskError("request body is too large")
        data = self.rfile.read(size)
        if len(data) != size:
            raise TaskError("request body is truncated")
        try:
            value = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise TaskError("request body is not valid JSON") from exc
        return _object(value, "request")

    def _send(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path != "/healthz":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        self._send(200, {"status": "ok"})

    def do_POST(self) -> None:
        if self.path not in {"/execute", "/cancel", "/cleanup"}:
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            body = self._body()
            if self.path == "/execute":
                result = self.sandbox.execute(body)
                self._send(200, result)
            elif self.path == "/cancel":
                task_id = Sandbox._task_id(body)
                self.sandbox.cancel(task_id)
                self._send(200, {"status": "cancelled"})
            else:
                task_id = Sandbox._task_id(body)
                self.sandbox.cleanup(task_id)
                self._send(200, {"status": "cleaned"})
        except TaskError as exc:
            sys.stderr.write(f"task error: {exc}\n")
            self._send(400, {"error": str(exc)})
        except Exception:  # noqa: BLE001 - never leak an exception to the client
            self._send(500, {"error": "internal sandbox error"})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    config_path = (
        sys.argv[1] if len(sys.argv) == 2 else "/etc/reporelay/worker/config.json"
    )
    config = _config(config_path)
    token_path = Path(str(config["worker_token_file"]))
    metadata = token_path.stat()
    if metadata.st_mode & 0o077 or not token_path.is_file():
        raise SystemExit("worker token must be a restricted regular file")
    token = token_path.read_text(encoding="ascii").rstrip("\r\n")
    if not token:
        raise SystemExit("worker token is empty")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain(
        certfile=str(config["cert_file"]), keyfile=str(config["key_file"])
    )
    context.load_verify_locations(cafile=str(config["ca_file"]))

    sandbox = Sandbox(config)
    server = Server((str(config["listen_host"]), int(config["listen_port"])), Handler)
    server.sandbox = sandbox  # type: ignore[attr-defined]
    server.token = token  # type: ignore[attr-defined]
    server.client_cert_sha256 = str(config["client_cert_sha256"])  # type: ignore[attr-defined]
    server.max_task_bytes = int(config.get("max_task_bytes", _MAX_TASK_BYTES))  # type: ignore[attr-defined]
    server.socket = context.wrap_socket(server.socket, server_side=True)
    sys.stderr.write(
        f"sandbox listening on {config['listen_host']}:{config['listen_port']}\n"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
