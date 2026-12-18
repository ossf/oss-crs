# SPDX-License-Identifier: MIT
"""Unit tests for MCP server image preparation timeouts."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from oss_crs.src.config.mcp import ensure_mcp_server_image


def test_ensure_mcp_server_image_build_timeout(tmp_path: Path):
    """Verify ensure_mcp_server_image returns an error string on docker build timeout."""
    server = SimpleNamespace(
        name="ast-grep",
        image="oss-crs/ast-grep:latest",
        resolved_image="oss-crs/ast-grep:latest",
        build_context=str(tmp_path),
        dockerfile=None,
    )
    with patch(
        "oss_crs.src.config.mcp.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["docker", "build"], timeout=600),
    ):
        err = ensure_mcp_server_image(server, infra_root=tmp_path)

    assert err is not None
    assert "Timed out building MCP server image" in err


def test_ensure_mcp_server_image_inspect_timeout(tmp_path: Path):
    """Verify ensure_mcp_server_image returns an error string on docker inspect timeout."""
    server = SimpleNamespace(
        name="custom-mcp",
        image="example/mcp:latest",
        resolved_image="example/mcp:latest",
        build_context=None,
        dockerfile=None,
    )
    with (
        patch("oss_crs.src.config.mcp.mcp_source_dir_for_image", return_value=None),
        patch(
            "oss_crs.src.config.mcp.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["docker", "image", "inspect"], timeout=30),
        ),
    ):
        err = ensure_mcp_server_image(server, infra_root=tmp_path)

    assert err is not None
    assert "Timed out inspecting MCP server image" in err


def test_ensure_mcp_server_image_pull_timeout(tmp_path: Path):
    """Verify ensure_mcp_server_image returns an error string on docker pull timeout."""
    server = SimpleNamespace(
        name="custom-mcp",
        image="example/mcp:latest",
        resolved_image="example/mcp:latest",
        build_context=None,
        dockerfile=None,
    )
    inspect_miss = MagicMock(returncode=1)
    with (
        patch("oss_crs.src.config.mcp.mcp_source_dir_for_image", return_value=None),
        patch(
            "oss_crs.src.config.mcp.subprocess.run",
            side_effect=[inspect_miss, subprocess.TimeoutExpired(cmd=["docker", "pull"], timeout=300)],
        ),
    ):
        err = ensure_mcp_server_image(server, infra_root=tmp_path, no_pull=False)

    assert err is not None
    assert "Timed out pulling MCP server image" in err
