# SPDX-License-Identifier: MIT
"""Unit tests for builder server upload limits, path containment, and timeouts."""

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oss_crs.src.templates import oss_crs_builder_server as server


def test_read_upload_with_limit_accepts_within_limit():
    """Verify _read_upload_with_limit reads chunks up to max_bytes."""
    upload = MagicMock()
    upload.read = AsyncMock(side_effect=[b"hello ", b"world", b""])

    data = asyncio.run(server._read_upload_with_limit(upload, max_bytes=32))
    assert data == b"hello world"


def test_read_upload_with_limit_rejects_oversized_upload():
    """Verify _read_upload_with_limit raises _PayloadTooLargeError when exceeding limit."""
    upload = MagicMock()
    upload.read = AsyncMock(side_effect=[b"a" * 16, b"b" * 16])

    with pytest.raises(server._PayloadTooLargeError):
        asyncio.run(server._read_upload_with_limit(upload, max_bytes=20))


def test_resolve_build_out_rejects_traversal(tmp_path: Path, monkeypatch):
    """Verify _resolve_build_out rejects build_id values that escape BUILDS_DIR."""
    monkeypatch.setattr(server, "BUILDS_DIR", tmp_path)

    with pytest.raises(ValueError):
        server._resolve_build_out("../../etc")


def test_resolve_build_out_accepts_valid_id(tmp_path: Path, monkeypatch):
    """Verify _resolve_build_out resolves valid build_id inside BUILDS_DIR."""
    monkeypatch.setattr(server, "BUILDS_DIR", tmp_path)
    resolved = server._resolve_build_out("abc123")
    assert resolved == (tmp_path / "abc123" / "out").resolve()


def test_handle_build_timeout_returns_124(tmp_path: Path):
    """Verify _handle_build returns exit code 124 on TimeoutExpired."""
    req_dir = tmp_path / "req"
    resp_dir = tmp_path / "resp"
    req_dir.mkdir()
    resp_dir.mkdir()

    with patch(
        "oss_crs.src.templates.oss_crs_builder_server.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["handler"], timeout=10),
    ):
        res = server._handle_build("job1", req_dir, resp_dir)

    assert res["build_exit_code"] == 124
    assert "timed out" in res["build_stderr"]


def test_handle_run_test_timeout_returns_124(tmp_path: Path, monkeypatch):
    """Verify _handle_run_test returns exit code 124 on TimeoutExpired."""
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    (proj_dir / "test.sh").write_text("#!/bin/bash\nexit 0\n")
    monkeypatch.setattr(server, "OSS_CRS_PROJ_PATH", proj_dir)
    monkeypatch.setattr(server, "BUILDS_DIR", tmp_path / "builds")

    req_dir = tmp_path / "req"
    resp_dir = tmp_path / "resp"
    req_dir.mkdir()
    resp_dir.mkdir()
    (req_dir / "build_id").write_text("b1")

    with patch(
        "oss_crs.src.templates.oss_crs_builder_server.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["bash"], timeout=10),
    ):
        res = server._handle_run_test("job2", req_dir, resp_dir)

    assert res["test_exit_code"] == 124
    assert "timed out" in res["test_stderr"]
