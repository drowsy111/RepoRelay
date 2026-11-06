from __future__ import annotations

import argparse
import errno
import json
import os
import re
import selectors
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Final
from uuid import uuid4

_DOCKER: Final = "/usr/bin/docker"
_DOCKER_ENV: Final = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "DOCKER_HOST": "unix:///var/run/docker.sock",
}
_LABEL: Final = "io.reporelay.sandbox-probe"
_MEMORY: Final = 128 * 1024 * 1024
_PIDS: Final = 32
_NANO_CPUS: Final = 500_000_000
_WORK_TMPFS: Final = "rw,noexec,nosuid,nodev,size=8m,uid=65534,gid=65534,mode=0700"
_TEMP_TMPFS: Final = "rw,noexec,nosuid,nodev,size=4m,uid=65534,gid=65534,mode=0700"
_MAX_OUTPUT: Final = 32 * 1024
_PROBE_SCRIPT: Final = r"""
import errno
import json
import os
import socket
import sys
from pathlib import Path

status = {}
for line in Path("/proc/self/status").read_text().splitlines():
    if ":" in line:
        key, value = line.split(":", 1)
        if key in {"CapEff", "NoNewPrivs", "Seccomp"}:
            status[key] = value.strip()

root_errno = 0
try:
    fd = os.open("/reporelay-probe-write", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
except OSError as exc:
    root_errno = exc.errno or 0
else:
    os.close(fd)
    os.unlink("/reporelay-probe-write")

network_errno = 0
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
    connection.settimeout(2)
    try:
        connection.connect(("198.51.100.1", 9))
    except OSError as exc:
        network_errno = exc.errno or 0

quota_errno = 0
probe_file = "/work/reporelay-quota-probe"
fd = os.open(probe_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
try:
    block = bytes(1024 * 1024)
    for _ in range(16):
        os.write(fd, block)
except OSError as exc:
    quota_errno = exc.errno or 0
finally:
    os.close(fd)
    os.unlink(probe_file)

print(json.dumps({
    "uid": os.geteuid(),
    "gid": os.getegid(),
    "status": status,
    "interfaces": sorted(os.listdir("/sys/class/net")),
    "network_errno": network_errno,
    "root_errno": root_errno,
    "quota_errno": quota_errno,
    "host_sentinel_visible": os.path.exists(sys.argv[1]),
    "docker_socket_visible": os.path.exists("/var/run/docker.sock"),
    "shared_memory_visible": os.path.exists("/dev/shm"),
    "memory_max": Path("/sys/fs/cgroup/memory.max").read_text().strip(),
    "swap_max": Path("/sys/fs/cgroup/memory.swap.max").read_text().strip(),
    "pids_max": Path("/sys/fs/cgroup/pids.max").read_text().strip(),
    "cpu_max": Path("/sys/fs/cgroup/cpu.max").read_text().strip(),
}))
"""
_MEMORY_PROBE_SCRIPT: Final = r"""
import json
import subprocess
import sys
from pathlib import Path

root = Path("/sys/fs/cgroup")
if (root / "memory.max").read_text().strip() != "134217728":
    raise SystemExit("memory limit not applied")
if (root / "memory.swap.max").read_text().strip() != "0":
    raise SystemExit("swap limit not applied")

def oom_kills():
    return int(dict(line.split() for line in (root / "memory.events").read_text().splitlines())["oom_kill"])

before = oom_kills()
child = subprocess.run(
    [sys.executable, "-I", "-c",
     "blocks = []\nwhile True:\n blocks.append(bytearray(1024 * 1024))"],
    timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
after = oom_kills()
print(json.dumps({"child_returncode": child.returncode, "oom_kills_increased": after > before}))
"""
_PIDS_PROBE_SCRIPT: Final = r"""
import errno
import json
import os
import signal
from pathlib import Path

root = Path("/sys/fs/cgroup")
if (root / "pids.max").read_text().strip() != "32":
    raise SystemExit("pids limit not applied")
if (root / "memory.max").read_text().strip() != "134217728":
    raise SystemExit("memory limit not applied")
if (root / "memory.swap.max").read_text().strip() != "0":
    raise SystemExit("swap limit not applied")

def limit_events():
    return int(dict(line.split() for line in (root / "pids.events").read_text().splitlines())["max"])

before = limit_events()
children = []
fork_errno = 0
try:
    for _ in range(64):
        try:
            pid = os.fork()
        except OSError as exc:
            fork_errno = exc.errno or 0
            break
        if pid == 0:
            signal.pause()
            os._exit(0)
        children.append(pid)
    after = limit_events()
finally:
    for pid in children:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for pid in children:
        os.waitpid(pid, 0)
print(json.dumps({"fork_errno": fork_errno, "limit_events_increased": after > before}))
"""
_TIMEOUT_PROBE_SCRIPT: Final = "import time; time.sleep(30)"
_PROBE_SCRIPTS: Final = frozenset(
    {_PROBE_SCRIPT, _MEMORY_PROBE_SCRIPT, _PIDS_PROBE_SCRIPT, _TIMEOUT_PROBE_SCRIPT}
)


class SandboxProbeError(RuntimeError):
    pass


def _object(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise SandboxProbeError(f"invalid {name} response")
    return {str(key): item for key, item in value.items()}


def _json_object(data: bytes, name: str) -> dict[str, object]:
    try:
        return _object(json.loads(data), name)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SandboxProbeError(f"invalid {name} JSON") from exc


def _image_id(value: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise SandboxProbeError("image must be an immutable local sha256 image ID")
    return value


def _docker(arguments: list[str], *, timeout: int = 15) -> bytes:
    try:
        result = subprocess.run(
            [_DOCKER, *arguments],
            env=_DOCKER_ENV,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxProbeError(
            f"Docker {arguments[0]} unavailable or timed out"
        ) from exc
    if len(result.stdout) > _MAX_OUTPUT or len(result.stderr) > _MAX_OUTPUT:
        raise SandboxProbeError(f"Docker {arguments[0]} exceeded the output limit")
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()[:1000]
        raise SandboxProbeError(f"Docker {arguments[0]} failed: {detail}")
    return result.stdout


def _attached(container_id: str, *, timeout: float = 20) -> bytes:
    try:
        process = subprocess.Popen(
            [_DOCKER, "start", "--attach", container_id],
            env=_DOCKER_ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise SandboxProbeError("cannot start the sandbox probe") from exc
    if process.stdout is None or process.stderr is None:
        raise SandboxProbeError("sandbox probe output pipes are unavailable")
    output = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SandboxProbeError("sandbox probe timed out")
                for key, _ in selector.select(min(remaining, 0.25)):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output[key.data].extend(chunk)
                    if sum(len(value) for value in output.values()) > _MAX_OUTPUT:
                        raise SandboxProbeError(
                            "sandbox probe exceeded the output limit"
                        )
        try:
            return_code = process.wait(timeout=max(deadline - time.monotonic(), 0.01))
        except subprocess.TimeoutExpired as exc:
            raise SandboxProbeError("sandbox probe timed out") from exc
        if return_code:
            detail = output["stderr"].decode("utf-8", errors="replace").strip()[:1000]
            raise SandboxProbeError(f"sandbox probe process failed: {detail}")
        return bytes(output["stdout"])
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        process.stdout.close()
        process.stderr.close()


def _daemon_checks(info: dict[str, object]) -> dict[str, bool]:
    security = info.get("SecurityOptions")
    return {
        "linux": info.get("OSType") == "linux",
        "cgroup_v2": info.get("CgroupVersion") == "2",
        "memory_limit_supported": info.get("MemoryLimit") is True,
        "swap_limit_supported": info.get("SwapLimit") is True,
        "pids_limit_supported": info.get("PidsLimit") is True,
        "cpu_quota_supported": (
            info.get("CpuCfsPeriod") is True and info.get("CpuCfsQuota") is True
        ),
        "default_seccomp_supported": (
            isinstance(security, list)
            and any(
                isinstance(item, str) and item.startswith("name=seccomp,")
                for item in security
            )
        ),
        "default_runtime_runc": info.get("DefaultRuntime") == "runc",
    }


def _create_arguments(
    image: str,
    name: str,
    token: str,
    sentinel: str,
    *,
    script: str = _PROBE_SCRIPT,
) -> list[str]:
    _image_id(image)
    if not re.fullmatch(r"reporelay-sandbox-probe-[0-9a-f]{32}", name):
        raise SandboxProbeError("invalid probe container name")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise SandboxProbeError("invalid probe token")
    if not sentinel.startswith("/tmp/reporelay-sandbox-probe-"):
        raise SandboxProbeError("invalid synthetic sentinel path")
    if script not in _PROBE_SCRIPTS:
        raise SandboxProbeError("unknown synthetic probe")
    return [
        "create",
        "--pull=never",
        "--name",
        name,
        "--label",
        f"{_LABEL}={token}",
        "--network=none",
        "--ipc=none",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory=128m",
        "--memory-swap=128m",
        "--pids-limit=32",
        "--cpus=0.5",
        "--tmpfs",
        f"/work:{_WORK_TMPFS}",
        "--tmpfs",
        f"/tmp:{_TEMP_TMPFS}",
        "--workdir=/work",
        "--log-driver=none",
        "--entrypoint=/usr/local/bin/python",
        image,
        "-I",
        "-c",
        script,
        sentinel,
    ]


def _inspect(name: str) -> dict[str, object] | None:
    try:
        result = subprocess.run(
            [_DOCKER, "inspect", "--format", "{{json .}}", name],
            env=_DOCKER_ENV,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxProbeError("cannot inspect the probe container") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        if "no such object:" in detail.lower():
            return None
        raise SandboxProbeError(f"cannot inspect the probe container: {detail[:1000]}")
    if len(result.stdout) > _MAX_OUTPUT:
        raise SandboxProbeError("probe container inspection exceeded the output limit")
    return _json_object(result.stdout, "container inspection")


def _verify_container(
    container: dict[str, object],
    image: str,
    token: str,
    sentinel: str,
    *,
    script: str = _PROBE_SCRIPT,
) -> dict[str, object]:
    if script not in _PROBE_SCRIPTS:
        raise SandboxProbeError("unknown synthetic probe")
    host = _object(container.get("HostConfig"), "container host configuration")
    config = _object(container.get("Config"), "container configuration")
    labels = _object(config.get("Labels"), "container labels")
    logs = _object(host.get("LogConfig"), "container log configuration")
    expected: dict[str, object] = {
        "NetworkMode": "none",
        "IpcMode": "none",
        "PidMode": "",
        "ReadonlyRootfs": True,
        "Privileged": False,
        "CapDrop": ["ALL"],
        "CapAdd": None,
        "SecurityOpt": ["no-new-privileges"],
        "Memory": _MEMORY,
        "PidsLimit": _PIDS,
        "NanoCpus": _NANO_CPUS,
        "Tmpfs": {"/work": _WORK_TMPFS, "/tmp": _TEMP_TMPFS},
        "Binds": None,
        "Devices": [],
        "DeviceRequests": None,
        "VolumesFrom": None,
        "CgroupnsMode": "private",
    }
    if any(host.get(key) != value for key, value in expected.items()):
        raise SandboxProbeError("Docker did not apply the required probe restrictions")
    if (
        container.get("Mounts") != []
        or labels.get(_LABEL) != token
        or logs.get("Type") != "none"
        or config.get("User") != "65534:65534"
        or config.get("Image") != image
        or config.get("Entrypoint") != ["/usr/local/bin/python"]
        or config.get("Cmd") != ["-I", "-c", script, sentinel]
    ):
        raise SandboxProbeError("probe container identity or isolation is invalid")
    return host


def _cleanup(name: str, token: str) -> None:
    container = _inspect(name)
    if container is None:
        return
    config = _object(container.get("Config"), "container configuration")
    labels = _object(config.get("Labels"), "container labels")
    container_id = container.get("Id")
    if (
        labels.get(_LABEL) != token
        or not isinstance(container_id, str)
        or not re.fullmatch(r"[0-9a-f]{64}", container_id)
    ):
        raise SandboxProbeError("refusing to clean up an unfamiliar container")
    state = _object(container.get("State"), "container state")
    if state.get("Running") is True:
        _docker(["stop", "--timeout", "1", container_id])
        container = _inspect(container_id)
        if container is None:
            return
        config = _object(container.get("Config"), "container configuration")
        labels = _object(config.get("Labels"), "container labels")
        state = _object(container.get("State"), "container state")
        if (
            container.get("Id") != container_id
            or labels.get(_LABEL) != token
            or state.get("Running") is not False
        ):
            raise SandboxProbeError("probe container could not be safely stopped")
    elif state.get("Running") is not False:
        raise SandboxProbeError("probe container state is invalid")
    _docker(["rm", container_id])
    if _inspect(container_id) is not None:
        raise SandboxProbeError("probe container was not removed")


def _checks(
    info: dict[str, object],
    host: dict[str, object],
    observed: dict[str, object],
) -> dict[str, bool]:
    checks = _daemon_checks(info)
    status = _object(observed.get("status"), "probe status")
    cpu = observed.get("cpu_max")
    cpu_parts = cpu.split() if isinstance(cpu, str) else []
    checks.update(
        configured_swap_limit=host.get("MemorySwap") == _MEMORY,
        runtime_swap_limit=observed.get("swap_max") == "0",
        runtime_memory_limit=observed.get("memory_max") == str(_MEMORY),
        runtime_pids_limit=observed.get("pids_max") == str(_PIDS),
        runtime_cpu_quota=(
            len(cpu_parts) == 2
            and all(part.isdecimal() for part in cpu_parts)
            and int(cpu_parts[0]) * 2 == int(cpu_parts[1])
        ),
        unprivileged_user=observed.get("uid") == 65534 and observed.get("gid") == 65534,
        dropped_capabilities=status.get("CapEff") == "0000000000000000",
        no_new_privileges=status.get("NoNewPrivs") == "1",
        seccomp_enabled=status.get("Seccomp") == "2",
        network_disabled=observed.get("interfaces") == ["lo"]
        and observed.get("network_errno") == errno.ENETUNREACH,
        root_write_denied=observed.get("root_errno") in (errno.EROFS, errno.EACCES),
        workspace_quota_enforced=observed.get("quota_errno") == errno.ENOSPC,
        host_sentinel_hidden=observed.get("host_sentinel_visible") is False,
        docker_socket_hidden=observed.get("docker_socket_visible") is False,
        shared_memory_disabled=observed.get("shared_memory_visible") is False,
    )
    return checks


def diagnose(image: str) -> dict[str, object]:
    image = _image_id(image)
    info = _json_object(_docker(["info", "--format", "{{json .}}"]), "Docker info")
    checks = _daemon_checks(info)
    if not all(
        value for name, value in checks.items() if name != "swap_limit_supported"
    ):
        raise SandboxProbeError(
            "Docker lacks prerequisites required even for the fixed synthetic probe"
        )
    image_data = _json_object(
        _docker(["image", "inspect", "--format", "{{json .}}", image]),
        "image inspection",
    )
    image_config = _object(image_data.get("Config"), "image configuration")
    if image_data.get("Id") != image or image_config.get("Volumes") not in (None, {}):
        raise SandboxProbeError("probe image identity or implicit volumes are unsafe")

    token = uuid4().hex
    name = f"reporelay-sandbox-probe-{token}"
    with tempfile.TemporaryDirectory(
        prefix="reporelay-sandbox-probe-", dir="/tmp"
    ) as tmp:
        sentinel = Path(tmp) / "synthetic-sentinel"
        sentinel.write_bytes(b"synthetic probe; no credentials")
        sentinel.chmod(0o600)
        try:
            created = _docker(_create_arguments(image, name, token, str(sentinel)))
            try:
                container_id = created.decode("ascii").strip()
            except UnicodeDecodeError as exc:
                raise SandboxProbeError(
                    "Docker returned an invalid container ID"
                ) from exc
            if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise SandboxProbeError("Docker returned an invalid container ID")
            container = _inspect(name)
            if container is None or container.get("Id") != container_id:
                raise SandboxProbeError("created probe container cannot be verified")
            host = _verify_container(container, image, token, str(sentinel))
            observed = _json_object(_attached(container_id), "sandbox probe")
            container = _inspect(name)
            if container is None:
                raise SandboxProbeError("probe container disappeared before inspection")
            state = _object(container.get("State"), "container state")
            if state.get("Running") is not False or state.get("ExitCode") != 0:
                raise SandboxProbeError("probe did not exit successfully")
            checks = _checks(info, host, observed)
        finally:
            _cleanup(name, token)
    return {
        "probe": "synthetic_docker_isolation",
        "image": image,
        "checks": checks,
        "blockers": [name for name, passed in checks.items() if not passed],
        "strict_prerequisites_passed": all(checks.values()),
        "real_execution_enabled": False,
        "limitations": [
            "Only fixed synthetic code was run; no repository or model was accessed.",
            "Docker shares the host kernel; this probe does not establish a VM boundary.",
            (
                "Worker integration, path escape, OOM, PID exhaustion, cancellation, "
                "and untrusted-output handling remain unverified."
            ),
        ],
    }


def _diagnose_exhaustion(image: str, script: str) -> dict[str, object]:
    if script not in {_MEMORY_PROBE_SCRIPT, _PIDS_PROBE_SCRIPT}:
        raise SandboxProbeError("unknown resource exhaustion probe")
    baseline = diagnose(image)
    if baseline["strict_prerequisites_passed"] is not True:
        raise SandboxProbeError("baseline isolation probe did not pass")
    token = uuid4().hex
    name = f"reporelay-sandbox-probe-{token}"
    with tempfile.TemporaryDirectory(
        prefix="reporelay-sandbox-probe-", dir="/tmp"
    ) as tmp:
        sentinel = Path(tmp) / "synthetic-sentinel"
        sentinel.write_bytes(b"synthetic probe; no credentials")
        sentinel.chmod(0o600)
        try:
            created = _docker(
                _create_arguments(image, name, token, str(sentinel), script=script)
            )
            try:
                container_id = created.decode("ascii").strip()
            except UnicodeDecodeError as exc:
                raise SandboxProbeError(
                    "Docker returned an invalid container ID"
                ) from exc
            if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise SandboxProbeError("Docker returned an invalid container ID")
            container = _inspect(name)
            if container is None or container.get("Id") != container_id:
                raise SandboxProbeError("created probe container cannot be verified")
            host = _verify_container(
                container, image, token, str(sentinel), script=script
            )
            if host.get("MemorySwap") != _MEMORY:
                raise SandboxProbeError("Docker did not apply the required swap limit")
            observed = _json_object(
                _attached(container_id), "resource exhaustion probe"
            )
            container = _inspect(container_id)
            if container is None:
                raise SandboxProbeError("probe container disappeared before inspection")
            state = _object(container.get("State"), "container state")
            if state.get("Running") is not False or state.get("ExitCode") != 0:
                raise SandboxProbeError("resource probe did not exit successfully")
        finally:
            _cleanup(name, token)
    return observed


def diagnose_memory_exhaustion(image: str) -> dict[str, object]:
    observed = _diagnose_exhaustion(image, _MEMORY_PROBE_SCRIPT)
    passed = observed.get("child_returncode") == -9 and (
        observed.get("oom_kills_increased") is True
    )
    return {
        "probe": "synthetic_docker_memory_exhaustion",
        "image": image,
        "memory_limit_enforced": passed,
        "real_execution_enabled": False,
        "limitations": [
            "Only fixed synthetic code was run; no repository or model was accessed.",
            "Docker shares the host kernel; this probe does not establish a VM boundary.",
            "This probe does not validate PID exhaustion, cancellation or Worker integration.",
        ],
    }


def diagnose_pids_exhaustion(image: str) -> dict[str, object]:
    observed = _diagnose_exhaustion(image, _PIDS_PROBE_SCRIPT)
    passed = observed.get("fork_errno") == errno.EAGAIN and (
        observed.get("limit_events_increased") is True
    )
    return {
        "probe": "synthetic_docker_pids_exhaustion",
        "image": image,
        "pids_limit_enforced": passed,
        "real_execution_enabled": False,
        "limitations": [
            "Only fixed synthetic code was run; no repository or model was accessed.",
            "Docker shares the host kernel; this probe does not establish a VM boundary.",
            "This probe does not validate cancellation or Worker integration.",
        ],
    }


def diagnose_timeout_cleanup(image: str) -> dict[str, object]:
    baseline = diagnose(image)
    if baseline["strict_prerequisites_passed"] is not True:
        raise SandboxProbeError("baseline isolation probe did not pass")
    token = uuid4().hex
    name = f"reporelay-sandbox-probe-{token}"
    timed_out = False
    running_after_timeout = False
    with tempfile.TemporaryDirectory(
        prefix="reporelay-sandbox-probe-", dir="/tmp"
    ) as tmp:
        sentinel = Path(tmp) / "synthetic-sentinel"
        sentinel.write_bytes(b"synthetic probe; no credentials")
        sentinel.chmod(0o600)
        try:
            created = _docker(
                _create_arguments(
                    image, name, token, str(sentinel), script=_TIMEOUT_PROBE_SCRIPT
                )
            )
            try:
                container_id = created.decode("ascii").strip()
            except UnicodeDecodeError as exc:
                raise SandboxProbeError(
                    "Docker returned an invalid container ID"
                ) from exc
            if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise SandboxProbeError("Docker returned an invalid container ID")
            container = _inspect(name)
            if container is None or container.get("Id") != container_id:
                raise SandboxProbeError("created probe container cannot be verified")
            host = _verify_container(
                container, image, token, str(sentinel), script=_TIMEOUT_PROBE_SCRIPT
            )
            if host.get("MemorySwap") != _MEMORY:
                raise SandboxProbeError("Docker did not apply the required swap limit")
            try:
                _attached(container_id, timeout=2)
            except SandboxProbeError as exc:
                if str(exc) != "sandbox probe timed out":
                    raise
                timed_out = True
            container = _inspect(container_id)
            if container is None:
                raise SandboxProbeError("probe container disappeared before cleanup")
            state = _object(container.get("State"), "container state")
            running_after_timeout = state.get("Running") is True
        finally:
            _cleanup(name, token)
    return {
        "probe": "synthetic_docker_timeout_cleanup",
        "image": image,
        "timeout_cleanup_verified": timed_out and running_after_timeout,
        "real_execution_enabled": False,
        "limitations": [
            "Only fixed synthetic code was run; no repository or model was accessed.",
            "Docker shares the host kernel; this probe does not establish a VM boundary.",
            "This probe does not validate Worker cancellation, leases or restarts.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run a fixed synthetic Docker isolation probe; never execute repository code"
    )
    parser.add_argument("--image", required=True, help="trusted local sha256 image ID")
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument(
        "--memory-exhaustion",
        action="store_true",
        help="also run a fixed, memory-limited synthetic OOM test",
    )
    probes.add_argument(
        "--pids-exhaustion",
        action="store_true",
        help="also run a fixed, process-limited synthetic PID exhaustion test",
    )
    probes.add_argument(
        "--timeout-cleanup",
        action="store_true",
        help="also test cleanup after a fixed synthetic probe times out",
    )
    args = parser.parse_args()
    try:
        if args.memory_exhaustion:
            report = diagnose_memory_exhaustion(args.image)
        elif args.pids_exhaustion:
            report = diagnose_pids_exhaustion(args.image)
        elif args.timeout_cleanup:
            report = diagnose_timeout_cleanup(args.image)
        else:
            report = diagnose(args.image)
    except SandboxProbeError as exc:
        print(json.dumps({"error": str(exc), "real_execution_enabled": False}))
        raise SystemExit(2) from exc
    print(json.dumps(report, sort_keys=True))
    key = "strict_prerequisites_passed"
    if args.memory_exhaustion:
        key = "memory_limit_enforced"
    elif args.pids_exhaustion:
        key = "pids_limit_enforced"
    elif args.timeout_cleanup:
        key = "timeout_cleanup_verified"
    if not report[key]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
