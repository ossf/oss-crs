# SPDX-License-Identifier: MIT
"""Unit tests for oss_crs.src.cli.clean._dir_size."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from oss_crs.src.cli.clean import _dir_size


def test_dir_size_docker_fallback_timeout_returns_unknown(tmp_path: Path):
    """Verify _dir_size returns 'unknown' when the docker du fallback times out."""
    with (
        patch.object(Path, "rglob", side_effect=PermissionError("denied")),
        patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["docker", "run"], timeout=30),
        ),
    ):
        assert _dir_size(tmp_path) == "unknown"


def test_dir_size_docker_fallback_oserror_returns_unknown(tmp_path: Path):
    """Verify _dir_size returns 'unknown' when docker is unavailable."""
    with (
        patch.object(Path, "rglob", side_effect=PermissionError("denied")),
        patch("subprocess.run", side_effect=FileNotFoundError("docker not found")),
    ):
        assert _dir_size(tmp_path) == "unknown"


def test_dir_size_docker_fallback_parses_bytes(tmp_path: Path):
    """Verify _dir_size parses byte output from docker du fallback."""
    mock_result = MagicMock(returncode=0, stdout="2048\t/data\n")
    with (
        patch.object(Path, "rglob", side_effect=PermissionError("denied")),
        patch("subprocess.run", return_value=mock_result) as mock_run,
    ):
        assert _dir_size(tmp_path) == "2.0 KB"
        assert mock_run.call_args.kwargs["timeout"] == 30
