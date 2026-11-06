import errno
import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from reporelay import sandbox_probe
from reporelay.sandbox_probe import SandboxProbeError

IMAGE = "sha256:" + "a" * 64
TOKEN = "b" * 32
NAME = f"reporelay-sandbox-probe-{TOKEN}"
SENTINEL = "/tmp/reporelay-sandbox-probe-test/synthetic-sentinel"


@pytest.fixture
def info() -> dict[str, object]:
    return {
        "OSType": "linux",
        "CgroupVersion": "2",
        "MemoryLimit": True,
        "SwapLimit": True,
        "PidsLimit": True,
        "CpuCfsPeriod": True,
        "CpuCfsQuota": True,
        "SecurityOptions": ["name=seccomp,profile=builtin", "name=cgroupns"],
        "DefaultRuntime": "runc",
    }


@pytest.fixture
def container() -> dict[str, object]:
    return {
        "Id": "c" * 64,
        "Mounts": [],
        "Config": {
            "User": "65534:65534",
            "Image": IMAGE,
            "Entrypoint": ["/usr/local/bin/python"],
            "Cmd": ["-I", "-c", sandbox_probe._PROBE_SCRIPT, SENTINEL],
            "Labels": {sandbox_probe._LABEL: TOKEN},
        },
        "State": {"Running": False, "ExitCode": 0},
        "HostConfig": {
            "NetworkMode": "none",
            "IpcMode": "none",
            "PidMode": "",
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "CapAdd": None,
            "SecurityOpt": ["no-new-privileges"],
            "Memory": 128 * 1024 * 1024,
            "MemorySwap": 128 * 1024 * 1024,
            "PidsLimit": 32,
            "NanoCpus": 500_000_000,
            "Tmpfs": {
                "/work": sandbox_probe._WORK_TMPFS,
                "/tmp": sandbox_probe._TEMP_TMPFS,
            },
            "Binds": None,
            "Devices": [],
            "DeviceRequests": None,
            "VolumesFrom": None,
            "CgroupnsMode": "private",
            "LogConfig": {"Type": "none"},
        },
    }


@pytest.fixture
def observed() -> dict[str, object]:
    return {
        "uid": 65534,
        "gid": 65534,
        "status": {
            "CapEff": "0000000000000000",
            "NoNewPrivs": "1",
            "Seccomp": "2",
        },
        "interfaces": ["lo"],
        "network_errno": errno.ENETUNREACH,
        "root_errno": errno.EROFS,
        "quota_errno": errno.ENOSPC,
        "host_sentinel_visible": False,
        "docker_socket_visible": False,
        "shared_memory_visible": False,
        "memory_max": "134217728",
        "swap_max": "0",
        "pids_max": "32",
        "cpu_max": "50000 100000",
    }


def test_all_checks_can_pass_without_enabling_real_execution(
    info: dict[str, object], container: dict[str, object], observed: dict[str, object]
) -> None:
    host = sandbox_probe._verify_container(container, IMAGE, TOKEN, SENTINEL)
    assert all(sandbox_probe._checks(info, host, observed).values())


def test_unlimited_swap_is_reported_at_all_three_layers(
    info: dict[str, object], container: dict[str, object], observed: dict[str, object]
) -> None:
    info["SwapLimit"] = False
    host = sandbox_probe._verify_container(container, IMAGE, TOKEN, SENTINEL)
    host["MemorySwap"] = -1
    observed["swap_max"] = "max"
    checks = sandbox_probe._checks(info, host, observed)
    assert {name for name, passed in checks.items() if not passed} == {
        "swap_limit_supported",
        "configured_swap_limit",
        "runtime_swap_limit",
    }


@pytest.mark.parametrize(
    ("field", "value", "check"),
    [
        ("interfaces", ["eth0", "lo"], "network_disabled"),
        ("network_errno", errno.ECONNREFUSED, "network_disabled"),
        ("quota_errno", 0, "workspace_quota_enforced"),
        ("host_sentinel_visible", True, "host_sentinel_hidden"),
        ("docker_socket_visible", True, "docker_socket_hidden"),
        ("shared_memory_visible", True, "shared_memory_disabled"),
        ("memory_max", "max", "runtime_memory_limit"),
        ("pids_max", "max", "runtime_pids_limit"),
        ("cpu_max", "max 100000", "runtime_cpu_quota"),
    ],
)
def test_observed_isolation_failures_are_not_success(
    info: dict[str, object],
    container: dict[str, object],
    observed: dict[str, object],
    field: str,
    value: object,
    check: str,
) -> None:
    observed[field] = value
    host = sandbox_probe._verify_container(container, IMAGE, TOKEN, SENTINEL)
    assert not sandbox_probe._checks(info, host, observed)[check]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("NetworkMode", "host"),
        ("IpcMode", "host"),
        ("PidMode", "host"),
        ("ReadonlyRootfs", False),
        ("Privileged", True),
        ("CapDrop", []),
        ("SecurityOpt", ["seccomp=unconfined"]),
        ("Memory", 0),
        ("PidsLimit", -1),
        ("NanoCpus", 0),
        ("Tmpfs", {}),
        ("Binds", ["/:/host"]),
        ("Devices", ["/dev/sda"]),
        ("CgroupnsMode", "host"),
    ],
)
def test_unapplied_container_restrictions_fail_closed(
    container: dict[str, object], field: str, value: object
) -> None:
    host = container["HostConfig"]
    assert isinstance(host, dict)
    host[field] = value
    with pytest.raises(SandboxProbeError, match="required probe restrictions"):
        sandbox_probe._verify_container(container, IMAGE, TOKEN, SENTINEL)


def test_unknown_container_is_never_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sandbox_probe,
        "_inspect",
        lambda name: {"Config": {"Labels": {sandbox_probe._LABEL: "someone-else"}}},
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(sandbox_probe, "_docker", lambda args: commands.append(args))
    with pytest.raises(SandboxProbeError, match="unfamiliar container"):
        sandbox_probe._cleanup(NAME, TOKEN)
    assert commands == []


def test_cleanup_stops_only_the_verified_container_id(
    monkeypatch: pytest.MonkeyPatch, container: dict[str, object]
) -> None:
    state = container["State"]
    assert isinstance(state, dict)
    state["Running"] = True
    active: list[dict[str, object] | None] = [container]
    commands: list[list[str]] = []

    def docker(arguments: list[str]) -> bytes:
        commands.append(arguments)
        if arguments[0] == "stop":
            state["Running"] = False
        elif arguments[0] == "rm":
            active[0] = None
        return b""

    monkeypatch.setattr(sandbox_probe, "_inspect", lambda name: active[0])
    monkeypatch.setattr(sandbox_probe, "_docker", docker)
    sandbox_probe._cleanup(NAME, TOKEN)
    assert commands == [
        ["stop", "--timeout", "1", "c" * 64],
        ["rm", "c" * 64],
    ]


@pytest.mark.parametrize(
    ("image", "name", "token", "sentinel"),
    [
        ("python:latest", NAME, TOKEN, SENTINEL),
        (IMAGE, "existing-container", TOKEN, SENTINEL),
        (IMAGE, NAME, "bad-token", SENTINEL),
        (IMAGE, NAME, TOKEN, "/etc/shadow"),
    ],
)
def test_probe_arguments_reject_untrusted_inputs(
    image: str, name: str, token: str, sentinel: str
) -> None:
    with pytest.raises(SandboxProbeError):
        sandbox_probe._create_arguments(image, name, token, sentinel)


def test_probe_never_pulls_or_mounts_a_host_directory() -> None:
    command = sandbox_probe._create_arguments(IMAGE, NAME, TOKEN, SENTINEL)
    assert "--pull=never" in command
    assert "--network=none" in command
    assert "--read-only" in command
    assert "--cap-drop=ALL" in command
    assert not any(arg.startswith(("--mount", "--volume", "-v")) for arg in command)
    assert command[-4:] == ["-I", "-c", sandbox_probe._PROBE_SCRIPT, SENTINEL]


def test_probe_rejects_arbitrary_synthetic_script() -> None:
    with pytest.raises(SandboxProbeError, match="unknown synthetic probe"):
        sandbox_probe._create_arguments(IMAGE, NAME, TOKEN, SENTINEL, script="print(1)")


def test_memory_probe_blocks_when_baseline_is_not_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_probe, "diagnose", lambda image: {"strict_prerequisites_passed": False}
    )
    with pytest.raises(SandboxProbeError, match="baseline isolation"):
        sandbox_probe.diagnose_memory_exhaustion(IMAGE)


@pytest.mark.parametrize(
    ("result", "passed"),
    [
        ({"child_returncode": -9, "oom_kills_increased": True}, True),
        ({"child_returncode": 0, "oom_kills_increased": True}, False),
        ({"child_returncode": -9, "oom_kills_increased": False}, False),
    ],
)
def test_memory_probe_reports_actual_child_and_cgroup_evidence(
    monkeypatch: pytest.MonkeyPatch,
    container: dict[str, object],
    result: dict[str, object],
    passed: bool,
) -> None:
    monkeypatch.setattr(
        sandbox_probe, "diagnose", lambda image: {"strict_prerequisites_passed": True}
    )
    created = deepcopy(container)
    config = created["Config"]
    assert isinstance(config, dict)
    cleanup: list[tuple[str, str]] = []

    def docker(arguments: list[str], *, timeout: int = 15) -> bytes:
        assert arguments[0] == "create"
        token = arguments[arguments.index("--label") + 1].split("=", 1)[1]
        config["Labels"] = {sandbox_probe._LABEL: token}
        config["Cmd"] = ["-I", "-c", sandbox_probe._MEMORY_PROBE_SCRIPT, arguments[-1]]
        return b"c" * 64

    monkeypatch.setattr(sandbox_probe, "_docker", docker)
    monkeypatch.setattr(sandbox_probe, "_inspect", lambda name: created)
    monkeypatch.setattr(
        sandbox_probe, "_attached", lambda container_id: json.dumps(result).encode()
    )
    monkeypatch.setattr(
        sandbox_probe, "_cleanup", lambda name, token: cleanup.append((name, token))
    )
    report = sandbox_probe.diagnose_memory_exhaustion(IMAGE)
    assert report["memory_limit_enforced"] is passed
    assert report["real_execution_enabled"] is False
    assert len(cleanup) == 1


@pytest.mark.parametrize(
    ("result", "passed"),
    [
        ({"fork_errno": errno.EAGAIN, "limit_events_increased": True}, True),
        ({"fork_errno": errno.ENOMEM, "limit_events_increased": True}, False),
        ({"fork_errno": errno.EAGAIN, "limit_events_increased": False}, False),
    ],
)
def test_pids_probe_requires_fork_failure_and_cgroup_evidence(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, object], passed: bool
) -> None:
    def diagnose(image: str, script: str) -> dict[str, object]:
        assert image == IMAGE
        assert script == sandbox_probe._PIDS_PROBE_SCRIPT
        return result

    monkeypatch.setattr(sandbox_probe, "_diagnose_exhaustion", diagnose)
    report = sandbox_probe.diagnose_pids_exhaustion(IMAGE)
    assert report["pids_limit_enforced"] is passed
    assert report["real_execution_enabled"] is False


@pytest.mark.parametrize("reason", ["sandbox probe timed out", "unexpected error"])
def test_timeout_probe_cleans_up_and_does_not_hide_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
    container: dict[str, object],
    reason: str,
) -> None:
    monkeypatch.setattr(
        sandbox_probe, "diagnose", lambda image: {"strict_prerequisites_passed": True}
    )
    created = deepcopy(container)
    config = created["Config"]
    state = created["State"]
    assert isinstance(config, dict) and isinstance(state, dict)
    cleanup: list[tuple[str, str]] = []

    def docker(arguments: list[str], *, timeout: int = 15) -> bytes:
        token = arguments[arguments.index("--label") + 1].split("=", 1)[1]
        config["Labels"] = {sandbox_probe._LABEL: token}
        config["Cmd"] = [
            "-I",
            "-c",
            sandbox_probe._TIMEOUT_PROBE_SCRIPT,
            arguments[-1],
        ]
        return b"c" * 64

    def attached(container_id: str, *, timeout: float = 20) -> bytes:
        assert timeout == 2
        state["Running"] = True
        raise SandboxProbeError(reason)

    monkeypatch.setattr(sandbox_probe, "_docker", docker)
    monkeypatch.setattr(sandbox_probe, "_inspect", lambda name: created)
    monkeypatch.setattr(sandbox_probe, "_attached", attached)
    monkeypatch.setattr(
        sandbox_probe, "_cleanup", lambda name, token: cleanup.append((name, token))
    )
    if reason == "sandbox probe timed out":
        report = sandbox_probe.diagnose_timeout_cleanup(IMAGE)
        assert report["timeout_cleanup_verified"] is True
        assert report["real_execution_enabled"] is False
    else:
        with pytest.raises(SandboxProbeError, match="unexpected error"):
            sandbox_probe.diagnose_timeout_cleanup(IMAGE)
    assert len(cleanup) == 1


def test_inspect_accepts_docker_lowercase_missing_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"", stderr=b"error: no such object: probe"
        )

    monkeypatch.setattr(sandbox_probe.subprocess, "run", run)
    assert sandbox_probe._inspect(NAME) is None


def test_inspect_does_not_hide_daemon_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args=[], returncode=1, stdout=b"", stderr=b"cannot connect to Docker"
        )

    monkeypatch.setattr(sandbox_probe.subprocess, "run", run)
    with pytest.raises(SandboxProbeError, match="cannot connect to Docker"):
        sandbox_probe._inspect(NAME)


def _fake_docker_binary(tmp_path: Path, source: str) -> Path:
    binary = tmp_path / "docker"
    binary.write_text(f"#!{sys.executable}\n{source}\n", encoding="utf-8")
    binary.chmod(0o700)
    return binary


def test_attached_probe_enforces_output_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_docker_binary(tmp_path, "print('x' * 100000)")
    monkeypatch.setattr(sandbox_probe, "_DOCKER", str(binary))
    with pytest.raises(SandboxProbeError, match="output limit"):
        sandbox_probe._attached("synthetic-container")


def test_attached_probe_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_docker_binary(tmp_path, "import time; time.sleep(10)")
    monkeypatch.setattr(sandbox_probe, "_DOCKER", str(binary))
    with pytest.raises(SandboxProbeError, match="timed out"):
        sandbox_probe._attached("synthetic-container", timeout=0.1)


@pytest.mark.parametrize("swap_supported", [True, False])
def test_diagnostic_keeps_real_execution_disabled_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    info: dict[str, object],
    container: dict[str, object],
    observed: dict[str, object],
    swap_supported: bool,
) -> None:
    info["SwapLimit"] = swap_supported
    observed["swap_max"] = "0" if swap_supported else "max"
    state: dict[str, object] = {"container": None, "removed": False}

    def docker(arguments: list[str], *, timeout: int = 15) -> bytes:
        if arguments[0] == "info":
            return json.dumps(info).encode()
        if arguments[:2] == ["image", "inspect"]:
            return json.dumps({"Id": IMAGE, "Config": {}}).encode()
        if arguments[0] == "create":
            created = deepcopy(container)
            host = created["HostConfig"]
            config = created["Config"]
            assert isinstance(host, dict) and isinstance(config, dict)
            host["MemorySwap"] = 128 * 1024 * 1024 if swap_supported else -1
            token = arguments[arguments.index("--label") + 1].split("=", 1)[1]
            config["Labels"] = {sandbox_probe._LABEL: token}
            config["Cmd"] = ["-I", "-c", sandbox_probe._PROBE_SCRIPT, arguments[-1]]
            state["container"] = created
            return b"c" * 64
        if arguments[0] == "rm":
            state["container"] = None
            state["removed"] = True
            return b""
        raise AssertionError(f"unexpected Docker command: {arguments[0]}")

    def inspect(name: str) -> dict[str, object] | None:
        value = state["container"]
        assert value is None or isinstance(value, dict)
        return value

    monkeypatch.setattr(sandbox_probe, "_docker", docker)
    monkeypatch.setattr(sandbox_probe, "_inspect", inspect)
    monkeypatch.setattr(
        sandbox_probe, "_attached", lambda container_id: json.dumps(observed).encode()
    )
    report = sandbox_probe.diagnose(IMAGE)
    assert report["strict_prerequisites_passed"] is swap_supported
    assert report["real_execution_enabled"] is False
    assert state["removed"] is True
    assert report["blockers"] == (
        []
        if swap_supported
        else [
            "swap_limit_supported",
            "configured_swap_limit",
            "runtime_swap_limit",
        ]
    )
