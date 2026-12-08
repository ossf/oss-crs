# SPDX-License-Identifier: MIT
"""Unit tests for ``oss-crs doctor`` using a fake host."""

import json
import sys
from argparse import Namespace
from pathlib import Path
from typing import Optional

import pytest

from oss_crs.src.cli import doctor as doctor_mod
from oss_crs.src.cli.doctor import (
    FAIL,
    GIB,
    INFO,
    OK,
    WARNING,
    CommandResult,
    HostProbe,
    handle_doctor,
    run_doctor,
)

HEALTHY_INFO = {
    "ServerVersion": "27.3.1",
    "OperatingSystem": "Ubuntu 24.04 LTS",
    "Architecture": "x86_64",
    "NCPU": 32,
    "MemTotal": 64 * GIB,
    "CgroupVersion": "2",
    "DockerRootDir": "/var/lib/docker",
}

BUILDX_INSPECT = "Name:          default\nDriver:        docker\n"


class FakeProbe(HostProbe):
    """A healthy Linux host by default; tests override single attributes."""

    def __init__(self, **overrides):
        self.tools = {"docker", "git", "zstd"}
        self.commands: dict[tuple[str, ...], Optional[CommandResult]] = {
            ("docker", "info", "--format", "{{json .}}"): CommandResult(
                0, json.dumps(HEALTHY_INFO), ""
            ),
            ("docker", "compose", "version", "--short"): CommandResult(
                0, "2.29.7\n", ""
            ),
            ("docker", "buildx", "version"): CommandResult(
                0, "github.com/docker/buildx v0.17.1 257815a\n", ""
            ),
            ("docker", "buildx", "inspect"): CommandResult(0, BUILDX_INSPECT, ""),
        }
        self.os_name = "Linux"
        self.arch = "x86_64"
        self.free = 500 * GIB
        self.can_write = True
        self.files = {doctor_mod.INOTIFY_INSTANCES_PATH: "1024\n"}
        self.cgroup = (True, "ok")
        for key, value in overrides.items():
            setattr(self, key, value)

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.tools else None

    def run(self, cmd):
        return self.commands.get(tuple(cmd))

    def system(self):
        return self.os_name

    def machine(self):
        return self.arch

    def disk_free(self, path):
        return self.free

    def exists(self, path):
        return True

    def writable(self, path):
        return self.can_write

    def read_text(self, path):
        return self.files.get(path)

    def cgroup_parent(self):
        return self.cgroup


def _set_info(probe: FakeProbe, **fields) -> None:
    info = {**HEALTHY_INFO, **fields}
    probe.commands[("docker", "info", "--format", "{{json .}}")] = CommandResult(
        0, json.dumps(info), ""
    )


def _by_name(checks):
    return {c.name: c for c in checks}


@pytest.fixture
def work_dir(tmp_path):
    return tmp_path / "work"


def test_healthy_linux_host_is_all_ok(work_dir):
    checks = run_doctor(work_dir, FakeProbe())
    assert [c.name for c in checks] == [
        "docker",
        "compose",
        "buildx",
        "docker-resources",
        "architecture",
        "cgroups",
        "git",
        "zstd",
        "work-dir",
        "docker-disk",
        "inotify",
    ]
    assert {c.status for c in checks} == {OK}


# ---------------------------------------------------------------------------
# Docker
# ---------------------------------------------------------------------------


def test_docker_missing_skips_docker_checks(work_dir):
    probe = FakeProbe(tools={"git", "zstd"})
    checks = _by_name(run_doctor(work_dir, probe))
    assert checks["docker"].status == FAIL
    assert "not found" in checks["docker"].detail
    assert not {"compose", "buildx", "docker-resources", "docker-disk"} & set(checks)


def test_daemon_unreachable_reports_server_error(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "info", "--format", "{{json .}}")] = CommandResult(
        1,
        json.dumps({"ServerErrors": ["Cannot connect to the Docker daemon"]}),
        "",
    )
    checks = _by_name(run_doctor(work_dir, probe))
    assert checks["docker"].status == FAIL
    assert "Cannot connect to the Docker daemon" in checks["docker"].detail
    assert "compose" not in checks


def test_daemon_unreachable_with_plain_stderr(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "info", "--format", "{{json .}}")] = CommandResult(
        1, "", "permission denied while trying to connect\nmore\n"
    )
    checks = _by_name(run_doctor(work_dir, probe))
    assert checks["docker"].detail.endswith("permission denied while trying to connect")


def test_docker_info_timeout(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "info", "--format", "{{json .}}")] = None
    assert _by_name(run_doctor(work_dir, probe))["docker"].status == FAIL


def test_compose_missing_or_old(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "compose", "version", "--short")] = CommandResult(
        1, "", "docker: 'compose' is not a docker command."
    )
    assert _by_name(run_doctor(work_dir, probe))["compose"].status == FAIL

    probe.commands[("docker", "compose", "version", "--short")] = CommandResult(
        0, "1.29.2\n", ""
    )
    compose = _by_name(run_doctor(work_dir, probe))["compose"]
    assert compose.status == FAIL
    assert "needs v2" in compose.detail


def test_compose_version_with_v_prefix(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "compose", "version", "--short")] = CommandResult(
        0, "v2.40.0\n", ""
    )
    assert _by_name(run_doctor(work_dir, probe))["compose"].status == OK


def test_buildx_missing(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "buildx", "version")] = CommandResult(1, "", "nope")
    assert _by_name(run_doctor(work_dir, probe))["buildx"].status == FAIL


def test_buildx_non_docker_driver_warns(work_dir):
    probe = FakeProbe()
    probe.commands[("docker", "buildx", "inspect")] = CommandResult(
        0, "Name: builder\nDriver: docker-container\n", ""
    )
    buildx = _by_name(run_doctor(work_dir, probe))["buildx"]
    assert buildx.status == WARNING
    assert "'docker-container' driver" in buildx.detail


def test_low_docker_resources_warn(work_dir):
    probe = FakeProbe()
    _set_info(probe, NCPU=4, MemTotal=8 * GIB)
    resources = _by_name(run_doctor(work_dir, probe))["docker-resources"]
    assert resources.status == WARNING
    assert "4 CPUs and 8.0 GiB" in resources.detail


# ---------------------------------------------------------------------------
# Platform
# ---------------------------------------------------------------------------


def test_arm_daemon_warns_about_emulation_on_macos(work_dir):
    probe = FakeProbe(os_name="Darwin", arch="arm64")
    _set_info(probe, Architecture="aarch64")
    checks = _by_name(run_doctor(work_dir, probe))
    assert checks["architecture"].status == WARNING
    assert "faq-macos" in (checks["architecture"].hint or "")
    # No Linux-only checks on macOS.
    assert checks["cgroups"].status == INFO
    assert "inotify" not in checks
    assert "docker-disk" not in checks


def test_amd64_daemon_on_arm_host_is_ok(work_dir):
    """An x86_64 Colima/Docker VM on Apple Silicon reports the daemon's arch."""
    probe = FakeProbe(os_name="Darwin", arch="arm64")
    assert _by_name(run_doctor(work_dir, probe))["architecture"].status == OK


def test_cgroup_v1_warns(work_dir):
    probe = FakeProbe()
    _set_info(probe, CgroupVersion="1")
    assert _by_name(run_doctor(work_dir, probe))["cgroups"].status == WARNING


def test_cgroup_parent_not_configured_is_info(work_dir):
    probe = FakeProbe(cgroup=(False, "Docker using 'systemd' driver"))
    cgroups = _by_name(run_doctor(work_dir, probe))["cgroups"]
    assert cgroups.status == INFO
    assert "systemd" in cgroups.detail
    assert "oss-crs setup" in (cgroups.hint or "")


# ---------------------------------------------------------------------------
# Tools, disk, inotify
# ---------------------------------------------------------------------------


def test_missing_git_fails_and_missing_zstd_warns(work_dir):
    probe = FakeProbe(tools={"docker"})
    checks = _by_name(run_doctor(work_dir, probe))
    assert checks["git"].status == FAIL
    assert checks["zstd"].status == WARNING


@pytest.mark.parametrize(
    ("free", "status"),
    [(500 * GIB, OK), (30 * GIB, WARNING), (5 * GIB, FAIL)],
)
def test_disk_thresholds(work_dir, free, status):
    checks = _by_name(run_doctor(work_dir, FakeProbe(free=free)))
    assert checks["work-dir"].status == status
    assert checks["docker-disk"].status == status


def test_unreadable_disk_space_warns(work_dir):
    checks = _by_name(run_doctor(work_dir, FakeProbe(free=None)))
    assert checks["work-dir"].status == WARNING


def test_unwritable_work_dir_fails(work_dir):
    work = _by_name(run_doctor(work_dir, FakeProbe(can_write=False)))["work-dir"]
    assert work.status == FAIL
    assert "cannot write" in work.detail


def test_work_dir_is_not_created(work_dir):
    run_doctor(work_dir, FakeProbe())
    assert not work_dir.exists()


def test_nearest_existing_parent(tmp_path):
    assert doctor_mod._nearest_existing(tmp_path / "a" / "b") == tmp_path


@pytest.mark.parametrize(
    ("value", "status"),
    [("128\n", WARNING), ("1024\n", OK), ("8192\n", OK), ("junk", WARNING)],
)
def test_inotify_limit(work_dir, value, status):
    probe = FakeProbe(files={doctor_mod.INOTIFY_INSTANCES_PATH: value})
    inotify = _by_name(run_doctor(work_dir, probe))["inotify"]
    assert inotify.status == status
    if value == "128\n":
        assert "sysctl fs.inotify.max_user_instances=1024" in (inotify.hint or "")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _args(work_dir: Path, **overrides) -> Namespace:
    values = dict(work_dir=work_dir, json=False, strict=False)
    values.update(overrides)
    return Namespace(**values)


def test_exit_status_and_strict(work_dir):
    assert handle_doctor(_args(work_dir), FakeProbe()) is True

    warn_only = FakeProbe(tools={"docker", "git"})  # zstd missing -> warning
    assert handle_doctor(_args(work_dir), warn_only) is True
    assert handle_doctor(_args(work_dir, strict=True), warn_only) is False

    failing = FakeProbe(tools={"git"})
    assert handle_doctor(_args(work_dir), failing) is False


def test_text_output_shows_hints_for_problems_only(work_dir, capsys):
    handle_doctor(_args(work_dir), FakeProbe(tools={"docker", "git"}))
    out = capsys.readouterr().out
    assert "warning zstd" in out
    assert out.count("hint:") == 1
    assert out.rstrip().endswith("0 failures, 1 warning")


def test_json_output(work_dir, capsys):
    handle_doctor(_args(work_dir, json=True), FakeProbe(tools={"git", "zstd"}))
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["failures"] == 1
    assert out["checks"][0] == {
        "name": "docker",
        "status": "fail",
        "detail": "docker not found on PATH",
        "hint": "Install Docker Engine (Linux) or Docker Desktop (macOS).",
    }


def test_cli_dispatches_doctor_without_a_compose_file(work_dir, monkeypatch):
    from oss_crs.src.cli import crs_compose as cli_mod

    calls = []

    def fake_handle(args):
        calls.append(args)
        return True

    monkeypatch.setattr(cli_mod, "handle_doctor", fake_handle)
    monkeypatch.setattr(
        sys, "argv", ["oss-crs", "doctor", "--work-dir", str(work_dir), "--json"]
    )
    assert cli_mod.cli() is True
    assert calls[0].json is True
    assert calls[0].work_dir == work_dir.resolve()
