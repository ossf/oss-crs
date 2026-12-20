# SPDX-License-Identifier: MIT
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from oss_crs.src.cli import dedup_povs
from oss_crs.src.workdir import WorkDir

RUN_ID = "1700000001ab"
BUILD_ID = "build-1"
SANITIZER = "address"


def _crash(function: str) -> str:
    return (
        "==1==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\n"
        f"    #0 0x1 in {function} /src/a.c:1:1\n"
        "    #1 0x2 in LLVMFuzzerTestOneInput /src/fuzz.c:1:1\n"
    )


OUTPUTS = {
    b"chunk": (1, _crash("parse_chunk")),
    b"chunk-longer": (1, _crash("parse_chunk")),
    b"name": (1, _crash("parse_name")),
    b"clean": (0, "Executed\n"),
    b"broken": (127, "fuzz: error while loading shared libraries\n"),
    b"hang": (124, ""),
}


@pytest.fixture
def target():
    return SimpleNamespace(
        target_harness="fuzz",
        architecture="x86_64",
        base_runner_image="base-runner:test",
        get_workdir_target_key=lambda: "proj_hash",
    )


@pytest.fixture
def compose(tmp_path: Path, target):
    work_dir = WorkDir(tmp_path / "work")
    crs_list = [
        SimpleNamespace(name=name, config=SimpleNamespace(is_triage=triage))
        for name, triage in (("crs-a", False), ("crs-b", False), ("crs-t", True))
    ]
    work_dir.write_build_id_for_run(RUN_ID, SANITIZER, BUILD_ID)
    for crs in crs_list:
        work_dir.get_submit_dir(crs.name, target, RUN_ID, SANITIZER)
    build = work_dir.get_build_output_dir("crs-b", target, BUILD_ID, SANITIZER)
    (build / "build").mkdir()
    (build / "build" / "fuzz").write_bytes(b"\x7fELF" + b"\0" * 14 + b"\xb7\0")
    return SimpleNamespace(
        work_dir=work_dir,
        crs_list=crs_list,
        resolve_effective_sanitizer=lambda _target: SANITIZER,
    )


@pytest.fixture
def submit(compose, target):
    def _submit(crs: str, name: str, content: bytes) -> Path:
        povs = compose.work_dir.get_submit_dir(crs, target, RUN_ID, SANITIZER) / "povs"
        povs.mkdir(exist_ok=True)
        path = povs / name
        path.write_bytes(content)
        return path

    return _submit


@pytest.fixture
def docker(monkeypatch):
    calls: list[list[str]] = []

    def _run(command, **_kwargs):
        calls.append(command)
        mounts: dict[str, str] = {}
        for flag, value in zip(command, command[1:]):
            if flag == "-v":
                source, destination = value.split(":")[:2]
                mounts[destination] = source
        for pov in Path(mounts["/povs"]).iterdir():
            exit_code, output = OUTPUTS[pov.read_bytes()]
            results = Path(mounts["/results"])
            (results / f"{pov.name}.exit").write_text(f"{exit_code}\n")
            (results / f"{pov.name}.log").write_text(output)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(dedup_povs.subprocess, "run", _run)
    return calls


def _args(**overrides) -> SimpleNamespace:
    values = dict(
        target_harness="fuzz",
        sanitizer=None,
        run_id=RUN_ID,
        latest=False,
        reference_crs=None,
        frames=3,
        jobs=2,
        timeout=25,
        offline=False,
    )
    return SimpleNamespace(**(values | overrides))


def _report_path(compose, target) -> Path:
    logs = compose.work_dir.get_run_logs_dir(target, RUN_ID, SANITIZER)
    return logs / "dedup-povs" / "report.json"


def test_groups_povs_and_attributes_bugs(compose, target, submit, docker):
    submit("crs-a", "1", b"chunk-longer")
    submit("crs-a", "2", b"name")
    submit("crs-a", "3", b"clean")
    smallest = submit("crs-b", "4", b"chunk")
    submit("crs-b", "5", b"chunk-longer")
    submit("crs-b", "6", b"broken")
    submit("crs-b", "7", b"hang")
    submit("crs-t", "8", b"name")

    assert dedup_povs.handle_dedup_povs(_args(), compose, target)

    report = json.loads(_report_path(compose, target).read_text())
    assert report["reference_crs"] == "crs-b"
    shared, single = report["bugs"]
    assert shared["crs"] == ["crs-a", "crs-b"]
    assert shared["representative"] == str(smallest)
    assert "parse_chunk" in Path(shared["log"]).read_text()
    assert len(shared["povs"]) == 2
    assert single["crs"] == ["crs-a"]
    assert len(report["not_reproduced"]) == 1
    assert sorted(pov["reason"] for pov in report["unclassified"]) == [
        "exit code 127 without a crash report: "
        "fuzz: error while loading shared libraries",
        "replay timed out or was killed",
    ]
    assert report["crs"] == {
        "crs-a": {"submitted": 3, "reproduced": 2, "bugs": 2, "exclusive_bugs": 1},
        "crs-b": {"submitted": 4, "reproduced": 2, "bugs": 1, "exclusive_bugs": 0},
    }


def test_replays_all_povs_in_one_isolated_container(compose, target, submit, docker):
    submit("crs-a", "1", b"chunk")
    submit("crs-a", "2", b"name")

    assert dedup_povs.handle_dedup_povs(_args(offline=True), compose, target)

    (command,) = docker
    joined = " ".join(command)
    assert "--network none" in joined
    assert "--pull never" in joined
    assert "--platform linux/arm64" in joined
    assert "base-runner:test" in command
    run_dir = compose.work_dir.get_run_dir(RUN_ID, SANITIZER)
    assert not list(run_dir.glob(".dedup-povs-*"))


def test_rerun_replaces_previous_report(compose, target, submit, docker):
    pov = submit("crs-a", "1", b"chunk")
    assert dedup_povs.handle_dedup_povs(_args(), compose, target)
    pov.write_bytes(b"name")
    assert dedup_povs.handle_dedup_povs(_args(), compose, target)

    assert len(list(_report_path(compose, target).parent.glob("*.log"))) == 1


def test_collect_skips_hidden_files_and_symlinks(compose, target, submit):
    pov = submit("crs-a", "1", b"chunk")
    submit("crs-a", ".partial", b"name")
    (pov.parent / "link").symlink_to(pov)

    povs = dedup_povs.collect_povs(compose, target, RUN_ID, SANITIZER)

    assert [entry.paths for entry in povs.values()] == [{"crs-a": [str(pov)]}]


def test_run_without_povs_succeeds_without_docker(compose, target, docker, capsys):
    assert dedup_povs.handle_dedup_povs(_args(), compose, target)
    assert docker == []
    assert "No PoVs were submitted" in capsys.readouterr().out


def test_missing_reference_build_fails(compose, target, submit, docker, capsys):
    submit("crs-a", "1", b"chunk")

    args = _args(reference_crs="crs-a")
    assert not dedup_povs.handle_dedup_povs(args, compose, target)
    assert docker == []
    assert "not found in the build output of crs-a" in capsys.readouterr().err


def test_container_failure_is_reported(compose, target, submit, monkeypatch, capsys):
    submit("crs-a", "1", b"chunk")
    monkeypatch.setattr(
        dedup_povs.subprocess,
        "run",
        lambda command, **_: subprocess.CompletedProcess(command, 125, "", "no image"),
    )

    assert not dedup_povs.handle_dedup_povs(_args(), compose, target)
    assert "no image" in capsys.readouterr().err
    assert not _report_path(compose, target).exists()


def test_interrupt_removes_container(compose, target, submit, monkeypatch):
    submit("crs-a", "1", b"chunk")
    calls: list[list[str]] = []

    def _run(command, **_kwargs):
        calls.append(command)
        if command[1] == "run":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(dedup_povs.subprocess, "run", _run)

    with pytest.raises(KeyboardInterrupt):
        dedup_povs.handle_dedup_povs(_args(), compose, target)
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "-f", name]


@pytest.mark.parametrize("selection", [{"run_id": RUN_ID}, {"latest": True}])
def test_harness_defaults_to_the_one_used_by_the_run(
    compose, target, submit, docker, selection
):
    submit("crs-a", "1", b"chunk")
    target.target_harness = None

    args = _args(**({"target_harness": None, "run_id": None} | selection))
    assert dedup_povs.handle_dedup_povs(args, compose, target)
    assert target.target_harness == "fuzz"
    assert _report_path(compose, target).exists()


def test_source_only_run_is_rejected(compose, target, docker, capsys):
    run_id = "1700000002cd"
    target.target_harness = None
    compose.work_dir.get_submit_dir("crs-a", target, run_id, SANITIZER)

    args = _args(target_harness=None, run_id=run_id)
    assert not dedup_povs.handle_dedup_povs(args, compose, target)
    assert docker == []
    assert "no target harness" in capsys.readouterr().err
