# SPDX-License-Identifier: MIT
"""Offline CLI tests for harness scope resolution in artifacts and archive."""

import json
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from oss_crs.src.cli.crs_compose import main
from oss_crs.src.constants import UNHARNESSED
from oss_crs.src.crs_compose import CRSCompose
from oss_crs.src.target import Target


def _create_workspace(
    tmp_path: Path,
    *,
    crs_types: list[str],
    source_only_dir: bool = False,
) -> tuple[Path, Path, Path, Path | None]:
    """Create a minimal offline CRS compose workspace and target files."""
    crs_dir = tmp_path / "crs" / "dummy-crs"
    oss_crs_dir = crs_dir / "oss-crs"
    oss_crs_dir.mkdir(parents=True)
    crs_yaml = {
        "name": "dummy-crs",
        "type": crs_types,
        "version": "1.0.0",
        "crs_run_phase": {
            "runner": {
                "dockerfile": "runner.Dockerfile",
                "target_dependent": not source_only_dir,
            }
        },
        "supported_target": {
            "mode": ["full"],
            "language": ["c"],
        },
    }
    (oss_crs_dir / "crs.yaml").write_text(yaml.safe_dump(crs_yaml))

    compose_file = tmp_path / "compose.yaml"
    compose_data = {
        "run_env": "local",
        "docker_registry": "ghcr.io/example",
        "oss_crs_infra": {"cpuset": "0-1", "memory": "2G"},
        "dummy-crs": {
            "source": {"local_path": str(crs_dir)},
            "cpuset": "2-3",
            "memory": "4G",
        },
    }
    compose_file.write_text(yaml.safe_dump(compose_data))

    work_dir = tmp_path / "work"
    proj_dir = tmp_path / "projects" / "demo-target"
    proj_dir.mkdir(parents=True)
    (proj_dir / "Dockerfile").write_text("FROM scratch\n")
    (proj_dir / "project.yaml").write_text(
        yaml.safe_dump({"language": "c", "sanitizers": ["address"]})
    )

    source_dir: Path | None = None
    if source_only_dir:
        source_dir = tmp_path / "source"
        source_dir.mkdir()
        (source_dir / "main.c").write_text("int main(void) { return 0; }\n")

    return compose_file, work_dir, proj_dir, source_dir


def _seed_run_artifact(
    compose_file: Path,
    work_dir: Path,
    *,
    target_proj_path: Path | None,
    target_repo_path: Path | None,
    target_harness: str | None,
    source_only: bool,
    run_id: str,
    artifact_relpath: str,
    content: bytes,
    sanitizer: str = "address",
) -> Path:
    """Create a real WorkDir run layout and write one submitted artifact."""
    crs_compose = CRSCompose.from_yaml_file(compose_file, work_dir, skip_crs_init=True)
    proj_or_src = target_proj_path or target_repo_path
    assert proj_or_src is not None
    target = Target(
        work_dir,
        proj_or_src,
        target_repo_path,
        target_harness,
        source_only=source_only,
    )
    submit_dir = crs_compose.work_dir.get_submit_dir(
        "dummy-crs", target, run_id, sanitizer, create=True
    )
    artifact_path = submit_dir / artifact_relpath
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(content)
    return submit_dir


def _run_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    """Invoke the real CLI entrypoint with explicit argv."""
    monkeypatch.setattr(sys, "argv", ["oss-crs", *argv])
    return main()


def _base_cli_args(
    compose_file: Path,
    work_dir: Path,
    *,
    proj_dir: Path | None = None,
    source_dir: Path | None = None,
) -> list[str]:
    args = [
        "--compose-file",
        str(compose_file),
        "--work-dir",
        str(work_dir),
    ]
    if proj_dir is not None:
        args.extend(["--fuzz-proj-path", str(proj_dir)])
    if source_dir is not None:
        args.extend(["--target-source-path", str(source_dir)])
    return args


def test_harnessed_artifacts_latest_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`artifacts --latest` discovers harnessed runs when --target-harness is omitted."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )
    run_id = "1700000010ab12cd"
    _seed_run_artifact(
        compose_file,
        work_dir,
        target_proj_path=proj_dir,
        target_repo_path=None,
        target_harness="fuzz_target",
        source_only=False,
        run_id=run_id,
        artifact_relpath="povs/crash-1",
        content=b"CRASH",
    )

    rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--latest",
        ],
    )
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["run_id"] == run_id
    pov_path = Path(payload["crs"]["dummy-crs"]["pov"])
    assert pov_path.parts[-2:] == ("fuzz_target", "povs")
    assert (pov_path / "crash-1").read_bytes() == b"CRASH"
    assert UNHARNESSED not in captured.out


def test_harnessed_artifacts_existing_run_id_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`artifacts --run-id` infers the single on-disk harness scope when omitted."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )
    run_id = "1700000020ef34gh"
    _seed_run_artifact(
        compose_file,
        work_dir,
        target_proj_path=proj_dir,
        target_repo_path=None,
        target_harness="fuzz_target",
        source_only=False,
        run_id=run_id,
        artifact_relpath="povs/crash-1",
        content=b"CRASH",
    )

    rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--run-id",
            run_id,
        ],
    )
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    payload = json.loads(captured.out)
    pov_path = Path(payload["crs"]["dummy-crs"]["pov"])
    assert pov_path.parts[-2:] == ("fuzz_target", "povs")
    assert (pov_path / "crash-1").read_bytes() == b"CRASH"
    assert UNHARNESSED not in captured.out


def test_harnessed_artifacts_interactive_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Interactive `artifacts` lists harnessed runs when --target-harness is omitted."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )
    older_run = "1700000010older1"
    newer_run = "1700000030newer1"
    for run_id in (older_run, newer_run):
        _seed_run_artifact(
            compose_file,
            work_dir,
            target_proj_path=proj_dir,
            target_repo_path=None,
            target_harness="fuzz_target",
            source_only=False,
            run_id=run_id,
            artifact_relpath="povs/crash-1",
            content=b"CRASH",
        )

    seen_choices: list[tuple[str, str]] = []

    def _fake_select(prompt: str, choices: list[tuple[str, str]]) -> str:
        seen_choices.extend(choices)
        return older_run

    monkeypatch.setattr("oss_crs.src.cli.artifacts.select", _fake_select)

    rc = _run_cli(
        monkeypatch,
        ["artifacts", *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir)],
    )
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert [value for _label, value in seen_choices] == [newer_run, older_run]
    payload = json.loads(captured.out)
    assert payload["run_id"] == older_run
    assert Path(payload["crs"]["dummy-crs"]["pov"]).parts[-2:] == (
        "fuzz_target",
        "povs",
    )


@pytest.mark.parametrize(
    "selector",
    [
        ["--latest"],
        ["--run-id", "1700000040runid1"],
    ],
)
def test_harnessed_archive_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selector: list[str],
) -> None:
    """`archive` packages harnessed artifacts when --target-harness is omitted."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )
    run_id = "1700000040runid1"
    _seed_run_artifact(
        compose_file,
        work_dir,
        target_proj_path=proj_dir,
        target_repo_path=None,
        target_harness="fuzz_target",
        source_only=False,
        run_id=run_id,
        artifact_relpath="povs/crash-1",
        content=b"POV-PAYLOAD",
    )
    out_tar = tmp_path / "out" / "results.tar.gz"

    rc = _run_cli(
        monkeypatch,
        [
            "archive",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            *selector,
            "--out",
            str(out_tar),
        ],
    )
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    assert out_tar.exists()
    with tarfile.open(out_tar, "r:gz") as tar:
        assert "povs/crash-1" in tar.getnames()
        member = tar.extractfile("povs/crash-1")
        assert member is not None
        assert member.read() == b"POV-PAYLOAD"


def test_artifacts_and_archive_reject_ambiguous_multi_scope_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Omitting --target-harness errors clearly when a run has multiple harness scopes."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )
    run_id = "1700000050multi1"
    for harness in ("fuzz_a", "fuzz_b"):
        _seed_run_artifact(
            compose_file,
            work_dir,
            target_proj_path=proj_dir,
            target_repo_path=None,
            target_harness=harness,
            source_only=False,
            run_id=run_id,
            artifact_relpath="povs/crash-1",
            content=harness.encode(),
        )

    art_rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--run-id",
            run_id,
        ],
    )
    art_err = capsys.readouterr().err
    assert art_rc == 1
    assert "multiple harness scopes" in art_err
    assert "fuzz_a" in art_err
    assert "fuzz_b" in art_err

    out_tar = tmp_path / "out" / "multi.tar.gz"
    arc_rc = _run_cli(
        monkeypatch,
        [
            "archive",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--run-id",
            run_id,
            "--out",
            str(out_tar),
        ],
    )
    arc_err = capsys.readouterr().err
    assert arc_rc == 1
    assert "multiple harness scopes" in arc_err
    assert not out_tar.exists()

    # Specifying --target-harness disambiguates the multi-scope run cleanly.
    scoped_tar = tmp_path / "out" / "fuzz_a.tar.gz"
    scoped_rc = _run_cli(
        monkeypatch,
        [
            "archive",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--run-id",
            run_id,
            "--target-harness",
            "fuzz_a",
            "--out",
            str(scoped_tar),
        ],
    )
    assert scoped_rc == 0, capsys.readouterr().err
    with tarfile.open(scoped_tar, "r:gz") as tar:
        member = tar.extractfile("povs/crash-1")
        assert member is not None
        assert member.read() == b"fuzz_a"


def test_harnessed_prerun_artifacts_omits_scope_when_target_harness_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pre-run `artifacts` without --target-harness does not emit UNHARNESSED scope."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["bug-finding"]
    )

    rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--run-id",
            "1700000055prerun",
        ],
    )
    captured = capsys.readouterr()

    assert rc == 0, captured.err
    payload = json.loads(captured.out)
    crs_info = payload.get("crs", {}).get("dummy-crs", {})
    assert "pov" not in crs_info
    assert "submit_dir" not in crs_info
    assert UNHARNESSED not in captured.out


@pytest.mark.parametrize(
    ("on_disk_harness", "expected_scope"),
    [
        (None, UNHARNESSED),
        ("generated_fuzz", "generated_fuzz"),
    ],
)
def test_harness_gen_artifacts_and_archive_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    on_disk_harness: str | None,
    expected_scope: str,
) -> None:
    """harness-gen runs (either UNHARNESSED or named harness) resolve without --target-harness."""
    compose_file, work_dir, proj_dir, _ = _create_workspace(
        tmp_path, crs_types=["harness-gen"]
    )
    run_id = "1700000060hgen01"
    _seed_run_artifact(
        compose_file,
        work_dir,
        target_proj_path=proj_dir,
        target_repo_path=None,
        target_harness=on_disk_harness,
        source_only=False,
        run_id=run_id,
        artifact_relpath="harnesses/gen_fuzzer.c",
        content=b"int LLVMFuzzerTestOneInput() { return 0; }\n",
    )

    art_rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--latest",
        ],
    )
    art_out = capsys.readouterr()
    assert art_rc == 0, art_out.err
    payload = json.loads(art_out.out)
    assert payload["run_id"] == run_id
    harness_dir = Path(payload["crs"]["dummy-crs"]["harness"])
    assert harness_dir.parts[-2:] == (expected_scope, "harnesses")
    assert (harness_dir / "gen_fuzzer.c").exists()

    out_tar = tmp_path / "out" / "hgen.tar.gz"
    arc_rc = _run_cli(
        monkeypatch,
        [
            "archive",
            *_base_cli_args(compose_file, work_dir, proj_dir=proj_dir),
            "--latest",
            "--out",
            str(out_tar),
        ],
    )
    arc_out = capsys.readouterr()
    assert arc_rc == 0, arc_out.err
    with tarfile.open(out_tar, "r:gz") as tar:
        assert "harnesses/gen_fuzzer.c" in tar.getnames()


def test_source_only_artifacts_and_archive_without_target_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Source-only auditing runs keep UNHARNESSED scope pre-run and post-run."""
    compose_file, work_dir, _proj_dir, source_dir = _create_workspace(
        tmp_path, crs_types=["auditing"], source_only_dir=True
    )
    assert source_dir is not None

    # Pre-run resolution: UNHARNESSED scope should still be emitted.
    prerun_rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, source_dir=source_dir),
            "--run-id",
            "1700000070prerun",
        ],
    )
    prerun_out = capsys.readouterr()
    assert prerun_rc == 0, prerun_out.err
    prerun_payload = json.loads(prerun_out.out)
    assert Path(prerun_payload["crs"]["dummy-crs"]["report"]).parts[-2:] == (
        UNHARNESSED,
        "reports",
    )

    run_id = "1700000080audit1"
    _seed_run_artifact(
        compose_file,
        work_dir,
        target_proj_path=None,
        target_repo_path=source_dir,
        target_harness=None,
        source_only=True,
        run_id=run_id,
        artifact_relpath="reports/finding.md",
        content=b"# Finding\n",
    )

    art_rc = _run_cli(
        monkeypatch,
        [
            "artifacts",
            *_base_cli_args(compose_file, work_dir, source_dir=source_dir),
            "--latest",
        ],
    )
    art_out = capsys.readouterr()
    assert art_rc == 0, art_out.err
    art_payload = json.loads(art_out.out)
    assert art_payload["run_id"] == run_id
    report_dir = Path(art_payload["crs"]["dummy-crs"]["report"])
    assert report_dir.parts[-2:] == (UNHARNESSED, "reports")
    assert (report_dir / "finding.md").exists()

    out_tar = tmp_path / "out" / "audit.tar.gz"
    arc_rc = _run_cli(
        monkeypatch,
        [
            "archive",
            *_base_cli_args(compose_file, work_dir, source_dir=source_dir),
            "--latest",
            "--out",
            str(out_tar),
        ],
    )
    arc_out = capsys.readouterr()
    assert arc_rc == 0, arc_out.err
    with tarfile.open(out_tar, "r:gz") as tar:
        assert "reports/finding.md" in tar.getnames()
