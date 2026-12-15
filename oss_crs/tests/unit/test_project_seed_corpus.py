# SPDX-License-Identifier: MIT
import argparse
import hashlib
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace

from oss_crs.src.cli.crs_compose import add_run_command
from oss_crs.src.crs_compose import (
    CRSCompose,
    find_project_seed_corpus,
    unpack_seed_corpus,
)
from oss_crs.src.target import Target
from oss_crs.src.ui import TaskResult
from oss_crs.src.workdir import WorkDir

HARNESS = "fuzz_target"
SEED_TASK = "Seed exchange with project corpus"


class _Progress:
    def __init__(self):
        self.tasks: dict = {}
        self.notes: list[str] = []

    def add_task(self, name, func):
        self.tasks[name] = func

    def add_note(self, note):
        self.notes.append(note)

    def run_added_tasks(self, *args, **kwargs):
        return TaskResult(success=True)


def _write_zip(path: Path, members: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def test_find_returns_archive_from_first_build_output(tmp_path: Path) -> None:
    first = tmp_path / "crs-a" / "BUILD_OUT_DIR"
    second = tmp_path / "crs-b" / "BUILD_OUT_DIR"
    _write_zip(second / "build" / f"{HARNESS}_seed_corpus.zip", {"a": b"a"})
    expected = _write_zip(first / "build" / f"{HARNESS}_seed_corpus.zip", {"b": b"b"})

    assert find_project_seed_corpus([first, second], HARNESS) == expected


def test_find_skips_missing_dirs_and_other_harnesses(tmp_path: Path) -> None:
    out = tmp_path / "BUILD_OUT_DIR"
    _write_zip(out / "build" / "other_seed_corpus.zip", {"a": b"a"})

    assert find_project_seed_corpus([tmp_path / "missing", out], HARNESS) is None


def test_unpack_names_seeds_by_content_hash(tmp_path: Path) -> None:
    archive = _write_zip(
        tmp_path / "corpus.zip",
        {"one.png": b"first", "nested/two.png": b"second", "dup.png": b"first"},
    )
    dest = tmp_path / "seeds"

    assert unpack_seed_corpus(archive, dest) == (2, 0)
    assert sorted(p.name for p in dest.iterdir()) == sorted(
        [_sha1(b"first"), _sha1(b"second")]
    )
    assert (dest / _sha1(b"second")).read_bytes() == b"second"


def test_unpack_skips_directories_and_existing_seeds(tmp_path: Path) -> None:
    archive = tmp_path / "corpus.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("dir/", b"")
        zf.writestr("dir/seed", b"seed")
    dest = tmp_path / "seeds"

    assert unpack_seed_corpus(archive, dest) == (1, 0)
    assert unpack_seed_corpus(archive, dest) == (0, 0)
    assert [p.name for p in dest.iterdir()] == [_sha1(b"seed")]


def test_unpack_writes_world_readable_seeds(tmp_path: Path) -> None:
    archive = _write_zip(tmp_path / "corpus.zip", {"seed": b"seed"})
    dest = tmp_path / "seeds"

    unpack_seed_corpus(archive, dest)

    assert (dest / _sha1(b"seed")).stat().st_mode & 0o777 == 0o644


def test_unpack_skips_corrupt_entries_without_leaving_temp_files(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "corpus.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("good", b"good")
        zf.writestr("bad", b"B" * 4096)
    data = bytearray(archive.read_bytes())
    payload = data.index(zlib.compress(b"B" * 4096)[2:12])
    data[payload] ^= 0xFF
    archive.write_bytes(bytes(data))
    dest = tmp_path / "seeds"

    assert unpack_seed_corpus(archive, dest) == (1, 1)
    assert [p.name for p in dest.iterdir()] == [_sha1(b"good")]


def test_find_only_looks_one_level_into_outputs(tmp_path: Path) -> None:
    out = tmp_path / "BUILD_OUT_DIR"
    _write_zip(out / "build" / "src" / f"{HARNESS}_seed_corpus.zip", {"a": b"a"})

    assert find_project_seed_corpus([out], HARNESS) is None


def _prepare(tmp_path: Path, target, crs_names=("crs-a",), **kwargs) -> _Progress:
    fake_self = SimpleNamespace(
        offline=False,
        crs_list=[SimpleNamespace(name=name) for name in crs_names],
        work_dir=WorkDir(tmp_path / "work"),
    )
    progress = _Progress()
    CRSCompose._CRSCompose__prepare_local_running_env(
        fake_self,
        project_name="proj",
        target=target,
        tmp_docker_compose=SimpleNamespace(docker_compose=tmp_path / "compose.yaml"),
        run_id="run-1",
        build_id="build-1",
        sanitizer="address",
        progress=progress,
        **kwargs,
    )
    return progress


def _target(tmp_path: Path, harness: str | None = HARNESS) -> Target:
    return Target(tmp_path / "work", tmp_path / "proj", None, harness)


def test_run_seeds_exchange_from_build_output(tmp_path: Path) -> None:
    target = _target(tmp_path)
    work_dir = WorkDir(tmp_path / "work")
    out = work_dir.get_build_output_dir("crs-a", target, "build-1", "address")
    _write_zip(out / "build" / f"{HARNESS}_seed_corpus.zip", {"s1": b"1", "s2": b"2"})

    progress = _prepare(tmp_path, target)
    assert progress.tasks[SEED_TASK](progress).success

    seeds = work_dir.get_exchange_dir(target, "run-1", "address") / "seeds"
    assert sorted(p.name for p in seeds.iterdir()) == sorted([_sha1(b"1"), _sha1(b"2")])
    assert progress.notes == [f"Added 2 project seeds from {HARNESS}_seed_corpus.zip"]


def test_run_without_archive_continues_with_note(tmp_path: Path) -> None:
    progress = _prepare(tmp_path, _target(tmp_path))

    assert progress.tasks[SEED_TASK](progress).success
    assert "starting without project seeds" in progress.notes[0]


def test_run_tolerates_corrupt_archive(tmp_path: Path) -> None:
    target = _target(tmp_path)
    out = WorkDir(tmp_path / "work").get_build_output_dir(
        "crs-a", target, "build-1", "address"
    )
    (out / "build").mkdir(parents=True)
    (out / "build" / f"{HARNESS}_seed_corpus.zip").write_bytes(b"not a zip")

    progress = _prepare(tmp_path, target)

    assert progress.tasks[SEED_TASK](progress).success
    assert progress.notes[0].startswith("Skipped project seed corpus")


def test_seeding_is_skipped_when_disabled(tmp_path: Path) -> None:
    progress = _prepare(tmp_path, _target(tmp_path), project_seeds=False)
    assert SEED_TASK not in progress.tasks


def test_seeding_is_skipped_without_harness(tmp_path: Path) -> None:
    progress = _prepare(tmp_path, _target(tmp_path, harness=None))
    assert SEED_TASK not in progress.tasks


def test_seeding_is_skipped_for_source_only_runs(tmp_path: Path) -> None:
    progress = _prepare(tmp_path, _target(tmp_path), source_only=True)
    assert SEED_TASK not in progress.tasks


def _parse_run(*extra: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    add_run_command(parser.add_subparsers(dest="command"))
    return parser.parse_args(
        [
            "run",
            "--compose-file",
            "c.yaml",
            "--fuzz-proj-path",
            "/tmp/t",
            "--target-harness",
            "h",
            *extra,
        ]
    )


def test_cli_enables_project_seeds_by_default() -> None:
    assert _parse_run().project_seeds is True


def test_cli_no_project_seeds_flag() -> None:
    assert _parse_run("--no-project-seeds").project_seeds is False


def test_run_forwards_project_seeds_flag(tmp_path: Path, monkeypatch) -> None:
    compose = CRSCompose.__new__(CRSCompose)
    compose.crs_list = []
    compose.work_dir = WorkDir(tmp_path / "work")
    target = _target(tmp_path)
    captured: dict = {}
    monkeypatch.setattr(
        compose,
        "_resolve_target_build_options",
        lambda target, sanitizer=None: ("address", None, None),
    )
    monkeypatch.setattr(
        "oss_crs.src.crs_compose.check_cgroup_parent_available", lambda: (False, None)
    )
    monkeypatch.setattr(
        compose, "_CRSCompose__validate_before_run", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        compose, "_CRSCompose__check_target_built", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(target, "init_repo", lambda: True)
    monkeypatch.setattr(
        compose, "_CRSCompose__run", lambda *args, **kwargs: captured.update(kwargs)
    )

    compose.run(target, run_id="run-1", build_id="build-1", project_seeds=False)

    assert captured["project_seeds"] is False
