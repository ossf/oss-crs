# SPDX-License-Identifier: MIT
"""Unit tests for exporting prepared images and CRS source."""

import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from oss_crs.src.cli import export as export_mod
from oss_crs.src.cli.export import _stream_images, handle_export


def _make_compose(crs_list: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(crs_list=crs_list or [])


def _make_crs(tmp_path: Path, name: str) -> SimpleNamespace:
    crs_path = tmp_path / "crs_src" / name
    crs_path.mkdir(parents=True, exist_ok=True)
    (crs_path / "build.sh").write_text("#!/bin/sh\n")
    return SimpleNamespace(name=name, crs_path=crs_path)


def _members(tar_path: Path) -> set[str]:
    with tarfile.open(tar_path, "r") as tar:
        return {member.name for member in tar.getmembers()}


def test_export_source_without_images(tmp_path: Path, monkeypatch) -> None:
    compose = _make_compose([_make_crs(tmp_path, "crs-codex")])
    monkeypatch.setattr(export_mod, "discover_prepare_images", lambda _c: [])
    out = tmp_path / "prepared.tar"

    assert handle_export(SimpleNamespace(out=str(out)), compose) is True
    assert "images.tar" not in _members(out)
    assert "crs_src/crs-codex/build.sh" in _members(out)

    with tarfile.open(out, "r") as tar:
        manifest = json.loads(tar.extractfile("export-manifest.json").read())
    assert manifest["images"] == []
    assert manifest["crs_sources"] == ["crs-codex"]
    assert "libcrs" not in manifest


def test_export_includes_images_and_source(tmp_path: Path, monkeypatch) -> None:
    compose = _make_compose([_make_crs(tmp_path, "crs-codex")])
    monkeypatch.setattr(
        export_mod,
        "discover_prepare_images",
        lambda _c: ["oss-crs-deps:latest", "crs-image:latest"],
    )

    def fake_stream(tags, dest):
        assert tags == ["oss-crs-deps:latest", "crs-image:latest"]
        Path(dest).write_bytes(b"FAKE_DOCKER_SAVE")
        return True

    monkeypatch.setattr(export_mod, "_stream_images", fake_stream)
    out = tmp_path / "prepared.tar"

    assert handle_export(SimpleNamespace(out=str(out)), compose) is True
    members = _members(out)
    assert "images.tar.zst" in members
    assert "crs_src/crs-codex/build.sh" in members
    assert not any(name.startswith("libcrs/") for name in members)

    with tarfile.open(out, "r") as tar:
        manifest = json.loads(tar.extractfile("export-manifest.json").read())
    assert manifest["images"] == ["oss-crs-deps:latest", "crs-image:latest"]
    assert manifest["crs_sources"] == ["crs-codex"]
    assert manifest["compression"] == "zstd"


def test_export_nothing_to_export(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(export_mod, "discover_prepare_images", lambda _c: [])
    out = tmp_path / "prepared.tar"

    assert handle_export(SimpleNamespace(out=str(out)), _make_compose()) is False
    assert not out.exists()


def test_export_save_failure_returns_false(tmp_path: Path, monkeypatch) -> None:
    compose = _make_compose([_make_crs(tmp_path, "crs-codex")])
    monkeypatch.setattr(export_mod, "discover_prepare_images", lambda _c: ["img:1"])
    monkeypatch.setattr(export_mod, "_stream_images", lambda tags, dest: False)
    out = tmp_path / "prepared.tar"

    assert handle_export(SimpleNamespace(out=str(out)), compose) is False
    assert not out.exists()


def _mock_stream_procs(
    monkeypatch,
    *,
    save_rc: int,
    save_stderr: bytes = b"",
    zstd_rc: int = 0,
    zstd_stderr: bytes = b"",
) -> None:
    save_proc = MagicMock()
    save_proc.stdout = io.BytesIO(b"tar-stream")
    save_proc.stderr = io.BytesIO(save_stderr)
    save_proc.wait.return_value = save_rc

    zstd_proc = MagicMock()
    zstd_proc.returncode = zstd_rc
    zstd_proc.communicate.return_value = (None, zstd_stderr)

    calls = [save_proc, zstd_proc]
    monkeypatch.setattr(
        export_mod.subprocess, "Popen", lambda *args, **kwargs: calls.pop(0)
    )


def test_stream_images_fails_on_nonzero_save_with_empty_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _mock_stream_procs(monkeypatch, save_rc=1, save_stderr=b"", zstd_rc=0)

    assert _stream_images(["img:1"], tmp_path / "images.tar.zst") is False
    err = capsys.readouterr().err
    assert "docker save" in err
    assert "1" in err


def test_stream_images_fails_on_nonzero_zstd_with_empty_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _mock_stream_procs(monkeypatch, save_rc=0, zstd_rc=1, zstd_stderr=b"")

    assert _stream_images(["img:1"], tmp_path / "images.tar.zst") is False
    err = capsys.readouterr().err
    assert "zstd" in err
    assert "1" in err


def test_stream_images_drains_large_stderr_without_deadlock(
    tmp_path: Path, monkeypatch
) -> None:
    real_popen = subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        if cmd[0] == "docker":
            script = (
                "import sys; "
                "sys.stderr.buffer.write(b'S' * 262144); sys.stderr.buffer.flush(); "
                "sys.stdout.buffer.write(b'tar-bytes' * 1024); sys.stdout.buffer.flush()"
            )
            return real_popen([sys.executable, "-c", script], *args, **kwargs)
        if cmd[0] == "zstd":
            script = (
                "import sys; "
                "sys.stdin.buffer.read(); "
                "sys.stderr.buffer.write(b'Z' * 262144); sys.stderr.buffer.flush()"
            )
            return real_popen([sys.executable, "-c", script], *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(export_mod.subprocess, "Popen", fake_popen)

    assert _stream_images(["img:1"], tmp_path / "images.tar.zst") is True


def test_stream_images_terminates_save_when_zstd_spawn_fails(
    tmp_path: Path, monkeypatch
) -> None:
    save_proc = MagicMock()
    save_proc.stdout = io.BytesIO(b"")
    save_proc.stderr = io.BytesIO(b"")
    attempt = 0

    def fake_popen(*args, **kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return save_proc
        raise FileNotFoundError("zstd not found")

    monkeypatch.setattr(export_mod.subprocess, "Popen", fake_popen)

    with pytest.raises(FileNotFoundError):
        _stream_images(["img:1"], tmp_path / "images.tar.zst")

    save_proc.terminate.assert_called_once()
    save_proc.wait.assert_called_once()
