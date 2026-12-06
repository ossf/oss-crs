# SPDX-License-Identifier: MIT
"""Tests for the standalone ``reproduce`` command."""

import argparse
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from oss_crs.src.cli import crs_compose as cli_module
from oss_crs.src.cli import reproduce as module


def _make_project(
    tmp_path: Path,
    language: str = "c",
    base_os_version: str | None = None,
    sanitizer: str | None = None,
) -> Path:
    project = tmp_path / "sample-project"
    project.mkdir()
    (project / "Dockerfile").write_text("FROM example/base-builder\n")
    (project / "build.sh").write_text("#!/bin/bash\n")
    yaml_lines = [f"language: {language}"]
    if base_os_version is not None:
        yaml_lines.append(f"base_os_version: {base_os_version}")
    if sanitizer is not None:
        yaml_lines.append(f"sanitizers:\n  - {sanitizer}")
    (project / "project.yaml").write_text("\n".join(yaml_lines) + "\n")
    return project


def _write_native_harness(path: Path) -> None:
    header = bytearray(20)
    header[:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # little endian
    header[16:18] = (2).to_bytes(2, "little")
    path.write_bytes(bytes(header) + b"\0LLVMFuzzerTestOneInput\0")


def _make_pov(tmp_path: Path, name: str = "crash.pov") -> Path:
    pov = tmp_path / name
    pov.write_bytes(b"CRASH_PAYLOAD")
    return pov


def _base_args(
    tmp_path: Path,
    project: Path,
    pov: Path,
    *,
    harness: str = "sample_fuzzer",
    target_repo_path: Path | None = None,
    out_dir: Path | None = None,
    sanitizer: str | None = None,
    timeout: int | None = None,
    force_rebuild: bool = False,
    fuzzer_args: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        target_proj_path=project,
        target_repo_path=target_repo_path,
        target_harness=harness,
        pov=pov,
        out_dir=out_dir,
        sanitizer=sanitizer,
        timeout=timeout,
        work_dir=tmp_path / ".oss-crs-workdir",
        force_rebuild=force_rebuild,
        fuzzer_args=fuzzer_args or [],
    )


def test_reproduce_parser_does_not_require_compose_file(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    module.add_reproduce_command(
        subparsers,
        tmp_path / "default-work",
        cli_module.add_target_arguments,
    )

    args = parser.parse_args(
        [
            "reproduce",
            "--fuzz-proj-path",
            str(tmp_path / "project"),
            "--target-harness",
            "xml",
            "--pov",
            str(tmp_path / "crash.pov"),
            "--sanitizer",
            "undefined",
            "--timeout",
            "45",
            "--",
            "-runs=100",
        ]
    )

    assert args.target_proj_path == tmp_path / "project"
    assert args.target_harness == "xml"
    assert args.pov == tmp_path / "crash.pov"
    assert args.sanitizer == "undefined"
    assert args.timeout == 45
    assert args.work_dir == tmp_path / "default-work"
    assert args.fuzzer_args == ["-runs=100"]
    assert not hasattr(args, "compose_file")


def test_cli_dispatches_reproduce_and_passes_exit_code(
    tmp_path: Path, monkeypatch
) -> None:
    received = []

    def fake_handle(args) -> int:
        received.append(args)
        return 77

    monkeypatch.setattr(cli_module, "handle_reproduce", fake_handle)
    monkeypatch.setattr(
        cli_module.sys,
        "argv",
        [
            "oss-crs",
            "reproduce",
            "--fuzz-proj-path",
            str(tmp_path / "project"),
            "--target-harness",
            "xml",
            "--pov",
            str(tmp_path / "crash.pov"),
            "--",
            "-runs=50",
        ],
    )

    assert cli_module.cli() == 77
    assert received[0].target_proj_path == (tmp_path / "project").resolve()
    assert received[0].pov == (tmp_path / "crash.pov").resolve()
    assert received[0].fuzzer_args == ["-runs=50"]


def test_validation_rejects_bad_inputs(tmp_path: Path, capsys) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)

    # Missing project dir
    assert module.handle_reproduce(_base_args(tmp_path, tmp_path / "missing", pov)) == 1
    assert "does not exist" in capsys.readouterr().err

    # Missing PoV file
    assert (
        module.handle_reproduce(_base_args(tmp_path, project, tmp_path / "no.pov")) == 1
    )
    assert "PoV file does not exist" in capsys.readouterr().err

    # Path traversal in harness name
    assert (
        module.handle_reproduce(_base_args(tmp_path, project, pov, harness="../sh"))
        == 1
    )
    assert "Invalid harness name" in capsys.readouterr().err

    # Invalid timeout
    assert module.handle_reproduce(_base_args(tmp_path, project, pov, timeout=0)) == 1
    assert "--timeout must be a positive integer" in capsys.readouterr().err

    # Unsupported sanitizer
    assert (
        module.handle_reproduce(_base_args(tmp_path, project, pov, sanitizer="asan"))
        == 1
    )
    assert "Unsupported sanitizer" in capsys.readouterr().err

    # Missing source override dir
    assert (
        module.handle_reproduce(
            _base_args(tmp_path, project, pov, target_repo_path=tmp_path / "no-src")
        )
        == 1
    )
    assert "Target source directory does not exist" in capsys.readouterr().err


def test_out_dir_skips_build_and_runs_os_matched_runner(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, language="c++", base_os_version="ubuntu-24-04")
    pov = _make_pov(tmp_path)
    out_dir = tmp_path / "prebuilt-out"
    out_dir.mkdir()
    _write_native_harness(out_dir / "xml_fuzzer")

    calls: list[tuple[list[str], int | None]] = []

    def fake_run(cmd, *, timeout=None, **_kwargs):
        calls.append((cmd, timeout))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    # If build were attempted, fail the test.
    def fail_build(*_args, **_kwargs):
        raise AssertionError("build should be skipped when --out-dir is provided")

    monkeypatch.setattr(module, "_ensure_cached_build", fail_build)

    rc = module.handle_reproduce(
        _base_args(
            tmp_path,
            project,
            pov,
            harness="xml_fuzzer",
            out_dir=out_dir,
            timeout=45,
            fuzzer_args=["-runs=100"],
        )
    )

    assert rc == 1
    assert len(calls) == 1
    cmd, timeout = calls[0]
    assert timeout == 45
    assert "gcr.io/oss-fuzz-base/base-runner:ubuntu-24-04" in cmd
    assert f"{out_dir.resolve()}:/oss-crs-out:ro" in cmd
    assert f"{pov.resolve()}:/testcase:ro" in cmd
    assert "OUT=/out" in cmd
    assert "TESTCASE=/testcase" in cmd
    assert "SANITIZER=address" in cmd
    assert "FUZZING_LANGUAGE=c++" in cmd
    assert cmd[-6:] == [
        "sh",
        "-c",
        module._CONTAINER_REPRODUCE_SCRIPT,
        "_",
        "xml_fuzzer",
        "-runs=100",
    ]


def test_missing_harness_hints_nested_build_dir_or_available_harnesses(
    tmp_path: Path, capsys
) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)

    # Nested <out_dir>/build/<harness> hint
    out_with_nested = tmp_path / "artifacts-build"
    (out_with_nested / "build").mkdir(parents=True)
    _write_native_harness(out_with_nested / "build" / "xml")

    assert (
        module.handle_reproduce(
            _base_args(tmp_path, project, pov, harness="xml", out_dir=out_with_nested)
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "--out-dir" in err
    assert str(out_with_nested / "build") in err

    # Available harness list hint
    out_other = tmp_path / "other-out"
    out_other.mkdir()
    _write_native_harness(out_other / "real_fuzzer")

    assert (
        module.handle_reproduce(
            _base_args(tmp_path, project, pov, harness="typo_fuzzer", out_dir=out_other)
        )
        == 1
    )
    assert "Available harnesses: real_fuzzer" in capsys.readouterr().err


def test_cached_build_reused_and_invalidated_on_force_rebuild_or_change(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)
    compiles: list[str] = []
    runner_calls: list[list[str]] = []

    monkeypatch.setattr(
        module.Target, "get_project_repository_head", lambda _t: "proj-head"
    )
    monkeypatch.setattr(
        module.Target, "get_source_repository_head", lambda _t: "src-head"
    )
    monkeypatch.setattr(
        module.Target, "build_docker_image", lambda _t, **_kw: "sample:tag"
    )
    monkeypatch.setattr(module, "rm_with_docker", lambda *_a, **_kw: None)

    def fake_compile(_target, _image, out_dir: Path, sanitizer: str) -> bool:
        compiles.append(sanitizer)
        out_dir.mkdir(parents=True, exist_ok=True)
        _write_native_harness(out_dir / "sample_fuzzer")
        return True

    def fake_run(cmd, **_kwargs):
        runner_calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module, "_compile_project", fake_compile)
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    # First run builds and caches
    assert module.handle_reproduce(_base_args(tmp_path, project, pov)) == 0
    # Second run hits cache
    assert module.handle_reproduce(_base_args(tmp_path, project, pov)) == 0
    assert compiles == ["address"]
    assert len(runner_calls) == 2

    # --force-rebuild bypasses cache
    assert (
        module.handle_reproduce(_base_args(tmp_path, project, pov, force_rebuild=True))
        == 0
    )
    assert compiles == ["address", "address"]

    # Switching sanitizer uses a separate cache entry
    assert (
        module.handle_reproduce(
            _base_args(tmp_path, project, pov, sanitizer="undefined")
        )
        == 0
    )
    assert compiles == ["address", "address", "undefined"]


def test_timeout_kills_named_container_and_returns_124(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _write_native_harness(out_dir / "sample_fuzzer")

    removed: list[str] = []

    def fake_run(cmd, *, timeout=None, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout or 10)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        module, "_force_remove_container", lambda name: removed.append(name)
    )

    rc = module.handle_reproduce(
        _base_args(tmp_path, project, pov, out_dir=out_dir, timeout=10)
    )

    assert rc == 124
    assert len(removed) == 1
    assert removed[0].startswith("oss-crs-reproduce-")
    assert "timed out after 10s" in capsys.readouterr().err


def test_keyboard_interrupt_kills_named_container_and_returns_130(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _write_native_harness(out_dir / "sample_fuzzer")

    removed: list[str] = []

    def fake_run(_cmd, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        module, "_force_remove_container", lambda name: removed.append(name)
    )

    rc = module.handle_reproduce(_base_args(tmp_path, project, pov, out_dir=out_dir))

    assert rc == 130
    assert len(removed) == 1
    assert removed[0].startswith("oss-crs-reproduce-")


def test_build_lock_wraps_cached_build(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path)
    pov = _make_pov(tmp_path)
    events: list[str] = []

    @contextmanager
    def capture_lock(_path: Path):
        events.append("lock_enter")
        yield
        events.append("lock_exit")

    def fake_ensure(_target, cache_dir: Path, _san: str, **_kw) -> Path:
        events.append("build")
        out_dir = cache_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        _write_native_harness(out_dir / "sample_fuzzer")
        return out_dir

    monkeypatch.setattr(module, "file_lock", capture_lock)
    monkeypatch.setattr(module, "_ensure_cached_build", fake_ensure)
    monkeypatch.setattr(
        module, "_run_reproduce_in_runner", lambda *_a, **_kw: events.append("run") or 0
    )

    assert module.handle_reproduce(_base_args(tmp_path, project, pov)) == 0
    assert events == ["lock_enter", "build", "lock_exit", "run"]


def test_compile_project_passes_sanitizer_and_platform(
    tmp_path: Path, monkeypatch
) -> None:
    project = _make_project(tmp_path, language="c")
    target = module.Target(tmp_path / "work", project, None)
    target.architecture = "aarch64"
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    assert (
        module._compile_project(target, "sample:tag", tmp_path / "out", "memory")
        is True
    )
    cmd = calls[0]
    assert "--platform" in cmd
    assert cmd[cmd.index("--platform") + 1] == "linux/arm64"
    assert "SANITIZER=memory" in cmd
    assert cmd[-2:] == ["sample:tag", "compile"]


def test_out_dir_allows_missing_dockerfile_and_warns_on_ignored_build_flags(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    project = tmp_path / "proj-no-dockerfile"
    project.mkdir()
    (project / "project.yaml").write_text("language: c\n")
    src = tmp_path / "src"
    src.mkdir()
    pov = _make_pov(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    _write_native_harness(out_dir / "sample_fuzzer")

    monkeypatch.setattr(
        module.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(returncode=0)
    )

    rc = module.handle_reproduce(
        _base_args(
            tmp_path,
            project,
            pov,
            out_dir=out_dir,
            target_repo_path=src,
            force_rebuild=True,
        )
    )

    assert rc == 0
    err = capsys.readouterr().err
    assert "--target-source-path, --force-rebuild ignored" in err
