# SPDX-License-Identifier: MIT
"""Unit tests for importing Docker images and CRS source."""

import argparse
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from oss_crs.src.cli import import_cmd as import_mod
from oss_crs.src.cli.crs_compose import DEFAULT_WORK_DIR, add_import_command
from oss_crs.src.cli.import_cmd import _load_images, handle_import


@pytest.fixture(autouse=True)
def _stub_rm_with_docker(monkeypatch) -> list[Path]:
    removed: list[Path] = []

    def fake_rm(path: Path) -> None:
        removed.append(Path(path))
        shutil.rmtree(path, ignore_errors=True)

    monkeypatch.setattr(import_mod, "rm_with_docker", fake_rm)
    return removed


def _capture_load(monkeypatch) -> list[Path]:
    loaded: list[Path] = []

    def fake_load(staging: Path) -> bool:
        loaded.append(Path(staging))
        return True

    monkeypatch.setattr(import_mod, "_load_images", fake_load)
    return loaded


def _make_bundle(
    path: Path,
    *,
    machine: str = "x86_64",
    images: bool = True,
    crs_sources: tuple[str, ...] = ("crs-foo",),
    with_manifest: bool = True,
) -> None:
    stage = path.parent / f".stage-{path.name}"
    stage.mkdir(parents=True, exist_ok=True)
    manifest = {
        "oss_crs_export_version": 1,
        "platform": machine,
        "images": ["oss-crs-deps:latest", "crs-image:latest"] if images else [],
        "crs_sources": list(crs_sources),
        "compression": "zstd",
    }

    with tarfile.open(path, "w") as tar:
        if with_manifest:
            manifest_file = stage / "export-manifest.json"
            manifest_file.write_text(json.dumps(manifest))
            tar.add(manifest_file, arcname="export-manifest.json")
        if images:
            images_tar = stage / "images.tar.zst"
            images_tar.write_bytes(b"FAKE_DOCKER_SAVE")
            tar.add(images_tar, arcname="images.tar.zst")
        for name in crs_sources:
            src = stage / "crs_src" / name
            src.mkdir(parents=True, exist_ok=True)
            (src / "build.sh").write_text("#!/bin/sh\n")
            tar.add(src, arcname=f"crs_src/{name}")


def _args(bundle: Path, tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        in_path=str(bundle),
        work_dir=tmp_path / "work",
    )


def _crs_src_base(tmp_path: Path) -> Path:
    return tmp_path / "work" / "crs_compose" / "crs_src"


def test_import_restores_images_and_sources(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(import_mod.platform, "machine", lambda: "x86_64")
    loaded = _capture_load(monkeypatch)
    bundle = tmp_path / "prepared.tar"
    _make_bundle(bundle, crs_sources=("crs-foo", "crs-bar"))

    assert handle_import(_args(bundle, tmp_path)) is True
    assert len(loaded) == 1
    base = _crs_src_base(tmp_path)
    assert (base / "crs-foo" / "build.sh").exists()
    assert (base / "crs-bar" / "build.sh").exists()


def test_import_missing_bundle(tmp_path: Path, monkeypatch) -> None:
    assert handle_import(_args(tmp_path / "missing.tar", tmp_path)) is False


def test_import_missing_manifest(tmp_path: Path, monkeypatch) -> None:
    _capture_load(monkeypatch)
    bundle = tmp_path / "bad.tar"
    _make_bundle(bundle, with_manifest=False)

    assert handle_import(_args(bundle, tmp_path)) is False


def test_import_image_platform_mismatch_errors(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(import_mod.platform, "machine", lambda: "x86_64")
    _capture_load(monkeypatch)
    bundle = tmp_path / "arm.tar"
    _make_bundle(bundle, machine="aarch64")

    assert handle_import(_args(bundle, tmp_path)) is False
    assert not (_crs_src_base(tmp_path) / "crs-foo").exists()


def test_import_source_only_allows_platform_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(import_mod.platform, "machine", lambda: "x86_64")
    loaded = _capture_load(monkeypatch)
    bundle = tmp_path / "source.tar"
    _make_bundle(bundle, machine="aarch64", images=False)

    assert handle_import(_args(bundle, tmp_path)) is True
    # _load_images is still called, but the bundle has no images.tar.zst,
    # so it should return True without actually loading anything.
    assert len(loaded) == 1
    assert (_crs_src_base(tmp_path) / "crs-foo" / "build.sh").exists()


def test_import_replaces_existing_source_with_docker(
    tmp_path: Path, monkeypatch, _stub_rm_with_docker: list[Path]
) -> None:
    monkeypatch.setattr(import_mod.platform, "machine", lambda: "x86_64")
    _capture_load(monkeypatch)
    bundle = tmp_path / "prepared.tar"
    _make_bundle(bundle)
    source = _crs_src_base(tmp_path) / "crs-foo"
    source.mkdir(parents=True)
    (source / "stale.txt").write_text("old")

    assert handle_import(_args(bundle, tmp_path)) is True
    assert source in _stub_rm_with_docker
    assert not (source / "stale.txt").exists()
    assert (source / "build.sh").exists()


def test_import_load_failure_returns_false(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(import_mod.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(import_mod, "_load_images", lambda _path: False)
    bundle = tmp_path / "prepared.tar"
    _make_bundle(bundle)

    assert handle_import(_args(bundle, tmp_path)) is False


def test_import_cli_does_not_require_compose_file() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_import_command(subparsers)

    args = parser.parse_args(["import", "--in", "prepared.tar"])

    assert args.in_path == "prepared.tar"
    assert args.work_dir == DEFAULT_WORK_DIR
    assert not hasattr(args, "compose_file")


def _mock_load_procs(
    monkeypatch,
    *,
    dc_rc: int,
    dc_stderr: bytes = b"",
    ld_rc: int = 0,
    load_stdout: bytes = b"",
    load_stderr: bytes = b"",
) -> None:
    dc_proc = MagicMock()
    dc_proc.stdout = io.BytesIO(b"tar-stream")
    dc_proc.stderr = io.BytesIO(dc_stderr)
    dc_proc.wait.return_value = dc_rc

    ld_proc = MagicMock()
    ld_proc.returncode = ld_rc
    ld_proc.communicate.return_value = (load_stdout, load_stderr)

    calls = [dc_proc, ld_proc]
    monkeypatch.setattr(
        import_mod.subprocess, "Popen", lambda *args, **kwargs: calls.pop(0)
    )


def test_load_images_fails_on_nonzero_decompress_with_empty_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "images.tar.zst").write_bytes(b"fake")
    _mock_load_procs(monkeypatch, dc_rc=1, dc_stderr=b"", ld_rc=0)

    assert _load_images(tmp_path) is False
    err = capsys.readouterr().err
    assert "zstd -d" in err
    assert "1" in err


def test_load_images_fails_on_nonzero_load_with_empty_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "images.tar.zst").write_bytes(b"fake")
    _mock_load_procs(monkeypatch, dc_rc=0, ld_rc=1, load_stderr=b"")

    assert _load_images(tmp_path) is False
    err = capsys.readouterr().err
    assert "docker load" in err
    assert "1" in err


def test_load_images_reports_load_stderr_when_decompress_also_fails(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "images.tar.zst").write_bytes(b"fake")
    _mock_load_procs(
        monkeypatch, dc_rc=-13, dc_stderr=b"", ld_rc=1, load_stderr=b"daemon error"
    )

    assert _load_images(tmp_path) is False
    err = capsys.readouterr().err
    assert "daemon error" in err


def test_load_images_drains_large_stdout_and_stderr_without_deadlock(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    (tmp_path / "images.tar.zst").write_bytes(b"fake")
    real_popen = subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        if cmd[0] == "zstd":
            script = (
                "import sys; "
                "sys.stderr.buffer.write(b'D' * 262144); sys.stderr.buffer.flush(); "
                "sys.stdout.buffer.write(b'tar-bytes' * 1024); sys.stdout.buffer.flush()"
            )
            return real_popen([sys.executable, "-c", script], *args, **kwargs)
        if cmd[0] == "docker":
            script = (
                "import sys; "
                "sys.stdin.buffer.read(); "
                "sys.stdout.buffer.write(b'Loaded image: test\\n' * 16384); sys.stdout.buffer.flush(); "
                "sys.stderr.buffer.write(b'L' * 262144); sys.stderr.buffer.flush()"
            )
            return real_popen([sys.executable, "-c", script], *args, **kwargs)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(import_mod.subprocess, "Popen", fake_popen)

    assert _load_images(tmp_path) is True
    assert "Loaded image: test" in capsys.readouterr().out


def test_load_images_terminates_decompress_when_load_spawn_fails(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "images.tar.zst").write_bytes(b"fake")
    dc_proc = MagicMock()
    dc_proc.stdout = io.BytesIO(b"")
    dc_proc.stderr = io.BytesIO(b"")
    attempt = 0

    def fake_popen(*args, **kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return dc_proc
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(import_mod.subprocess, "Popen", fake_popen)

    with pytest.raises(FileNotFoundError):
        _load_images(tmp_path)

    dc_proc.terminate.assert_called_once()
    dc_proc.wait.assert_called_once()
