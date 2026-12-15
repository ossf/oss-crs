# SPDX-License-Identifier: MIT
"""Unit tests for Docker reachability handling in cgroup and setup checks (#694)."""

import subprocess
from unittest.mock import patch

from oss_crs.src.cgroup import check_cgroup_parent_available, check_docker_cgroup_driver
from oss_crs.src.cli.setup import SetupRunner, check_docker_driver


def test_check_docker_cgroup_driver_preserves_stderr_on_error():
    err = subprocess.CalledProcessError(
        returncode=1,
        cmd=["docker", "info", "--format", "{{.CgroupDriver}}"],
        stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\nIs the docker daemon running?\n",
    )
    with patch("oss_crs.src.cgroup.subprocess.run", side_effect=err):
        ok, driver = check_docker_cgroup_driver()

    assert ok is False
    assert driver == (
        "docker_unreachable: Cannot connect to the Docker daemon at unix:///var/run/docker.sock."
    )


def test_check_docker_cgroup_driver_empty_stderr_returns_unreachable():
    err = subprocess.CalledProcessError(
        returncode=1,
        cmd=["docker", "info", "--format", "{{.CgroupDriver}}"],
        stderr="",
    )
    with patch("oss_crs.src.cgroup.subprocess.run", side_effect=err):
        ok, driver = check_docker_cgroup_driver()

    assert ok is False
    assert driver == "docker_unreachable"


def test_check_docker_driver_unreachable_is_fatal_not_needs_fix():
    with patch(
        "oss_crs.src.cli.setup.check_docker_cgroup_driver",
        return_value=(
            False,
            "docker_unreachable: The command 'docker' could not be found in this WSL 2 distro",
        ),
    ):
        res = check_docker_driver()

    assert res.ok is False
    assert res.needs_fix is False
    assert res.detail == (
        "Docker daemon not reachable: The command 'docker' could not be found in this WSL 2 distro"
    )


def test_check_docker_driver_systemd_still_marks_needs_fix():
    with patch(
        "oss_crs.src.cli.setup.check_docker_cgroup_driver",
        return_value=(False, "systemd"),
    ):
        res = check_docker_driver()

    assert res.ok is False
    assert res.needs_fix is True
    assert res.detail == "using 'systemd', needs 'cgroupfs'"


def test_setup_runner_aborts_without_modifying_docker_when_unreachable():
    with (
        patch("oss_crs.src.cli.setup.configure_logging"),
        patch(
            "oss_crs.src.cli.setup.check_docker_cgroup_driver",
            return_value=(False, "docker_unreachable: daemon stopped"),
        ),
        patch(
            "oss_crs.src.cli.setup.check_cgroup_delegation",
            return_value=(False, ["cpuset"]),
        ),
        patch(
            "oss_crs.src.cli.setup.check_oss_crs_directory",
            return_value=(False, "not_exists"),
        ),
    ):
        runner = SetupRunner(yes=True)
        with patch.object(runner, "execute_step") as mock_exec:
            ok = runner._run_cgroup_setup(check_only=False)

    assert ok is False
    mock_exec.assert_not_called()


def test_check_cgroup_parent_available_reports_unreachable_docker():
    with patch(
        "oss_crs.src.cgroup.check_docker_cgroup_driver",
        return_value=(False, "docker_unreachable: permission denied"),
    ):
        available, msg = check_cgroup_parent_available()

    assert available is False
    assert msg == "Docker daemon not reachable: permission denied"
