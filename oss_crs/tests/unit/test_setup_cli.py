# SPDX-License-Identifier: MIT
"""Unit tests for oss_crs.src.cli.setup."""

import subprocess
from unittest.mock import MagicMock, patch

from oss_crs.src.cli.setup import SetupRunner


def test_run_command_avoids_shell_true():
    """Ensure SetupRunner.run_command parses command with shlex and avoids shell=True."""
    runner = SetupRunner(yes=True)
    mock_result = MagicMock(returncode=0, stdout="", stderr="")

    with patch("oss_crs.src.cli.setup.subprocess.run", return_value=mock_result) as mock_run:
        ok = runner.run_command("Test step", "echo 'hello world'")

    assert ok is True
    mock_run.assert_called_once_with(
        ["echo", "hello world"],
        input=None,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_run_command_supports_argv_and_stdin():
    """Ensure SetupRunner.run_command passes stdin input for (argv, stdin) tuples."""
    runner = SetupRunner(yes=True)
    mock_result = MagicMock(returncode=0, stdout="", stderr="")

    with patch("oss_crs.src.cli.setup.subprocess.run", return_value=mock_result) as mock_run:
        ok = runner.run_command(
            "Write cgroup",
            (["sudo", "tee", "/sys/fs/cgroup/cgroup.subtree_control"], "+cpuset +memory\n"),
        )

    assert ok is True
    mock_run.assert_called_once_with(
        ["sudo", "tee", "/sys/fs/cgroup/cgroup.subtree_control"],
        input="+cpuset +memory\n",
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_run_command_handles_nonzero_exit():
    """Ensure SetupRunner.run_command returns False on non-zero exit code."""
    runner = SetupRunner(yes=True)
    mock_result = MagicMock(returncode=1, stdout="", stderr="permission denied")

    with patch("oss_crs.src.cli.setup.subprocess.run", return_value=mock_result):
        ok = runner.run_command("Failing step", "false")

    assert ok is False


def test_run_command_handles_timeout():
    """Ensure SetupRunner.run_command returns False on TimeoutExpired."""
    runner = SetupRunner(yes=True)

    with patch(
        "oss_crs.src.cli.setup.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["sleep", "200"], timeout=120),
    ):
        ok = runner.run_command("Slow step", "sleep 200")

    assert ok is False
