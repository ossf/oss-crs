# SPDX-License-Identifier: MIT
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from oss_crs.src.cli import crs_compose as cli_mod
from oss_crs.src.cli import local as local_mod


def _make_fuzz_proj(tmp_path: Path) -> Path:
    proj = tmp_path / "mock-proj"
    proj.mkdir()
    (proj / "Dockerfile").write_text("FROM gcr.io/oss-fuzz-base/base-builder\n")
    (proj / "build.sh").write_text("#!/bin/bash\n")
    (proj / "project.yaml").write_text(
        "language: c\nsanitizers:\n  - address\nfuzzing_engines:\n  - libfuzzer\narchitectures:\n  - x86_64\n"
    )
    return proj


def test_local_cli_start_status_env_stop(tmp_path: Path, monkeypatch, capsys):
    proj = _make_fuzz_proj(tmp_path)
    src = tmp_path / "mock-src"
    src.mkdir()
    work_dir = tmp_path / "workdir"

    monkeypatch.setattr(local_mod, "_ensure_sidecar_images", lambda: True)
    monkeypatch.setattr(local_mod, "_wait_health", lambda url, timeout=30.0: True)
    monkeypatch.setattr(local_mod, "_rm_container", lambda name: None)

    running = {"oss-crs-local-dev-builder": True, "oss-crs-local-dev-runner": True}
    monkeypatch.setattr(
        local_mod, "_container_running", lambda name: running.get(name, False)
    )
    monkeypatch.setattr(
        local_mod,
        "_get_published_port",
        lambda cname, port=8080: 45001 if "builder" in cname else 45002,
    )

    def fake_run(cmd, capture_output=True, text=True):
        return SimpleNamespace(returncode=0, stdout="cid123\n", stderr="")

    monkeypatch.setattr(local_mod.subprocess, "run", fake_run)

    fake_target = MagicMock()
    fake_target.proj_path = proj
    fake_target.get_docker_image_name.return_value = "gcr.io/oss-fuzz/mock-proj"
    fake_target.get_target_env.return_value = {
        "name": "mock-proj",
        "language": "c",
        "engine": "libfuzzer",
        "sanitizer": "address",
        "architecture": "x86_64",
        "repo_path": "/src/mock-proj",
    }
    monkeypatch.setattr(local_mod, "Target", lambda *a, **kw: fake_target)

    # 1. Start session with --format json --skip-build
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "oss-crs",
            "local",
            "start",
            "--fuzz-proj-path",
            str(proj),
            "--target-source-path",
            str(src),
            "--target-harness",
            "fuzz_one",
            "--crs-name",
            "my-crs",
            "--session",
            "dev",
            "--work-dir",
            str(work_dir),
            "--skip-build",
            "--format",
            "json",
        ],
    )
    assert cli_mod.main() == 0
    env_out = json.loads(capsys.readouterr().out)
    assert env_out["OSS_CRS_NAME"] == "my-crs"
    assert env_out["OSS_CRS_TARGET"] == "mock-proj"
    assert env_out["OSS_CRS_TARGET_HARNESS"] == "fuzz_one"
    assert env_out["OSS_CRS_BUILDER_SIDECAR_URL"] == "http://127.0.0.1:45001"
    assert env_out["OSS_CRS_RUNNER_SIDECAR_URL"] == "http://127.0.0.1:45002"
    assert env_out["OSS_CRS_TARGET_SOURCE"] == str(src)
    assert Path(env_out["OSS_CRS_SUBMIT_DIR"]).is_dir()

    # 2. Duplicate start fails cleanly
    assert cli_mod.main() == 1
    assert "already running" in capsys.readouterr().err

    # 3. Status shows running
    monkeypatch.setattr(
        sys,
        "argv",
        ["oss-crs", "local", "status", "--work-dir", str(work_dir), "--format", "json"],
    )
    assert cli_mod.main() == 0
    status_out = json.loads(capsys.readouterr().out)
    assert len(status_out) == 1
    assert status_out[0]["session"] == "dev"
    assert status_out[0]["builder_running"] is True
    assert status_out[0]["runner_running"] is True

    # 4. Env outputs shell exports
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "oss-crs",
            "local",
            "env",
            "--session",
            "dev",
            "--work-dir",
            str(work_dir),
        ],
    )
    assert cli_mod.main() == 0
    shell_out = capsys.readouterr().out
    assert "export OSS_CRS_NAME=my-crs" in shell_out
    assert "export OSS_CRS_BUILDER_SIDECAR_URL=" in shell_out

    # 5. Stop removes session
    monkeypatch.setattr(
        sys,
        "argv",
        ["oss-crs", "local", "stop", "--session", "dev", "--work-dir", str(work_dir)],
    )
    assert cli_mod.main() == 0
    capsys.readouterr()

    # 6. Status is now empty
    monkeypatch.setattr(
        sys,
        "argv",
        ["oss-crs", "local", "status", "--work-dir", str(work_dir)],
    )
    assert cli_mod.main() == 0
    assert "No local sessions found." in capsys.readouterr().out


def test_local_invalid_session_rejected(tmp_path: Path, monkeypatch, capsys):
    proj = _make_fuzz_proj(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "oss-crs",
            "local",
            "start",
            "--fuzz-proj-path",
            str(proj),
            "--session",
            "../bad",
            "--work-dir",
            str(tmp_path / "workdir"),
            "--skip-build",
        ],
    )
    assert cli_mod.main() == 1
    assert "Invalid session name" in capsys.readouterr().err
