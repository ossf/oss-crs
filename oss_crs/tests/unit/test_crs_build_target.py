# SPDX-License-Identifier: MIT
"""Unit tests for CRS repository initialization, target build, and output checks."""

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from oss_crs.src.config.crs_compose import CRSEntry, CRSSource
from oss_crs.src.crs import CRS, get_image_content_hash
from oss_crs.src.ui import TaskResult
from oss_crs.src.workdir import WorkDir


class _CaptureBuildProgress:
    """Progress double executing scheduled tasks and recording Docker commands."""

    def __init__(
        self,
        *,
        inspect_output: str | None = '["sha256:layer1"]',
        inspect_success: bool = True,
        tag_success: bool = True,
        on_compose_run=None,
    ):
        self.inspect_output = inspect_output
        self.inspect_success = inspect_success
        self.tag_success = tag_success
        self.on_compose_run = on_compose_run
        self.compose_builds: list[tuple[str, Path]] = []
        self.compose_runs: list[tuple[str, Path, str]] = []
        self.compose_downs: list[tuple[str, Path]] = []
        self.stream_cmds: list[list[str]] = []
        self.notes: list[str] = []
        self._tasks: list[tuple[str, object]] = []
        self._cleanup_tasks: list[tuple[str, object]] = []

    def add_task(self, name, func):
        self._tasks.append((name, func))

    def add_cleanup_task(self, name, func):
        self._cleanup_tasks.append((name, func))

    def add_note(self, text):
        self.notes.append(text)

    def run_added_tasks(self):
        pending = list(self._tasks)
        self._tasks = []
        for _name, func in pending:
            res = func(self)
            if not res.success:
                return res
        return TaskResult(success=True)

    def docker_compose_build(self, project_name, docker_compose_path):
        self.compose_builds.append((project_name, Path(docker_compose_path)))
        return TaskResult(success=True, output="built")

    def docker_compose_run(self, project_name, docker_compose_path, service):
        self.compose_runs.append((project_name, Path(docker_compose_path), service))
        if self.on_compose_run is not None:
            self.on_compose_run(project_name, service)
        return TaskResult(success=True, output="ran target_builder")

    def docker_compose_down(self, project_name, docker_compose_path):
        self.compose_downs.append((project_name, Path(docker_compose_path)))
        return TaskResult(success=True)

    def run_command_with_streaming_output(
        self, cmd, cwd=None, env=None, info_text=None
    ):
        self.stream_cmds.append(list(cmd))
        if cmd[:2] == ["docker", "inspect"]:
            if not self.inspect_success:
                return TaskResult(success=False, error="inspect failed")
            return TaskResult(success=True, output=self.inspect_output)
        if cmd[:2] == ["docker", "tag"]:
            if not self.tag_success:
                return TaskResult(success=False, error="tag failed")
            return TaskResult(success=True)
        return TaskResult(success=True)


class _FakeTarget:
    def __init__(self, key="mock-c-proj", image_name="proj:abc123def456"):
        self._key = key
        self._image_name = image_name
        self.base_runner_image = "gcr.io/oss-fuzz-base/base-runner:ubuntu-24-04"
        self.target_harness = "fuzz_target"

    def get_workdir_target_key(self):
        return self._key

    def get_docker_image_name(self):
        return self._image_name


def _write_crs_yaml(
    crs_root: Path,
    *,
    with_build: bool = True,
    outputs: list[str] | None = None,
    target_dependent_run: bool = False,
) -> None:
    data: dict = {
        "name": "test-crs",
        "type": ["bug-fixing"],
        "version": "1.2.3",
        "crs_run_phase": {
            "runner": {
                "dockerfile": "oss-crs/runner.Dockerfile",
                "target_dependent": target_dependent_run,
            }
        },
        "supported_target": {
            "mode": ["full"],
            "language": ["c"],
            "sanitizer": ["address"],
            "architecture": ["x86_64"],
        },
    }
    if with_build:
        data["target_build_phase"] = [
            {
                "name": "default-build",
                "dockerfile": "oss-crs-infra:default-builder",
                "outputs": outputs if outputs is not None else ["out.bin"],
            }
        ]
    (crs_root / "oss-crs").mkdir(parents=True, exist_ok=True)
    (crs_root / "oss-crs" / "crs.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False)
    )


def _make_crs(
    tmp_path: Path,
    *,
    with_build: bool = True,
    outputs: list[str] | None = None,
    target_dependent_run: bool = False,
) -> CRS:
    crs_root = tmp_path / "crs"
    _write_crs_yaml(
        crs_root,
        with_build=with_build,
        outputs=outputs,
        target_dependent_run=target_dependent_run,
    )
    resource = CRSEntry(
        cpuset="0-1",
        memory="2G",
        source=CRSSource(local_path=str(crs_root)),
        additional_env={},
    )
    return CRS(
        name="test-crs",
        crs_path=crs_root,
        work_dir=WorkDir(tmp_path / "work"),
        resource=resource,
        crs_compose_env=None,
    )


# ---------------------------------------------------------------------------
# CRS construction / compose entry initialization
# ---------------------------------------------------------------------------


def test_from_yaml_file_loads_config(tmp_path):
    crs_root = tmp_path / "crs"
    _write_crs_yaml(crs_root, with_build=False)
    work_dir = WorkDir(tmp_path / "work")

    crs = CRS.from_yaml_file(crs_root, work_dir)

    assert crs.name == "test-crs"
    assert crs.crs_path == crs_root.resolve()
    assert crs.resource is None
    assert crs.crs_compose_env is None


def test_from_crs_compose_entry_missing_source_raises(tmp_path):
    entry = CRSEntry(cpuset="0-1", memory="2G", source=None)
    work_dir = WorkDir(tmp_path / "work")

    with pytest.raises(ValueError, match="missing source configuration"):
        CRS.from_crs_compose_entry("test-crs", entry, work_dir, crs_compose_env=None)


def test_from_crs_compose_entry_local_path_skips_init(tmp_path):
    crs_root = tmp_path / "local-crs"
    _write_crs_yaml(crs_root, with_build=False)
    entry = CRSEntry(
        cpuset="0-1",
        memory="2G",
        source=CRSSource(local_path=str(crs_root)),
    )
    work_dir = WorkDir(tmp_path / "work")

    with patch("oss_crs.src.crs.init_crs_repo") as mock_init:
        crs = CRS.from_crs_compose_entry(
            "entry-name", entry, work_dir, crs_compose_env=None
        )

    mock_init.assert_not_called()
    assert crs.name == "entry-name"
    assert crs.crs_path == crs_root.resolve()


def test_from_crs_compose_entry_remote_url_calls_init_and_returns_crs(tmp_path):
    work_dir = WorkDir(tmp_path / "work")
    expected_dest = work_dir.path / "../crs_src" / "remote-crs"
    _write_crs_yaml(expected_dest, with_build=False)

    entry = CRSEntry(
        cpuset="0-1",
        memory="2G",
        source=CRSSource(url="https://example.com/crs.git", ref="v1.0.0"),
    )

    with patch(
        "oss_crs.src.crs.init_crs_repo", return_value=TaskResult(success=True)
    ) as mock_init:
        crs = CRS.from_crs_compose_entry(
            "remote-crs",
            entry,
            work_dir,
            crs_compose_env=None,
            skip_init=True,
            offline=True,
        )

    mock_init.assert_called_once_with(
        "remote-crs",
        "https://example.com/crs.git",
        "v1.0.0",
        expected_dest,
        skip_if_exists=True,
        offline=True,
    )
    assert crs.name == "remote-crs"


def test_from_crs_compose_entry_remote_init_failure_raises_with_reason(tmp_path):
    work_dir = WorkDir(tmp_path / "work")
    entry = CRSEntry(
        cpuset="0-1",
        memory="2G",
        source=CRSSource(url="https://example.com/crs.git", ref="main"),
    )

    with patch(
        "oss_crs.src.crs.init_crs_repo",
        return_value=TaskResult(success=False, error="git clone failed"),
    ):
        with pytest.raises(ValueError, match="git clone failed"):
            CRS.from_crs_compose_entry(
                "remote-crs", entry, work_dir, crs_compose_env=None
            )


# ---------------------------------------------------------------------------
# is_target_built & output checks
# ---------------------------------------------------------------------------


def test_is_target_built_returns_true_without_build_phase(tmp_path):
    crs = _make_crs(tmp_path, with_build=False)
    progress = _CaptureBuildProgress()

    res = crs.is_target_built(_FakeTarget(), "proj:base", progress, "b1", "address")

    assert res.success is True
    assert progress.notes == []


def test_is_target_built_succeeds_when_all_outputs_exist(tmp_path):
    crs = _make_crs(tmp_path, outputs=["bin/fuzzer", "meta.json"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")
    (out_dir / "bin").mkdir(parents=True)
    (out_dir / "bin" / "fuzzer").write_text("elf")
    (out_dir / "meta.json").write_text("{}")

    res = crs.is_target_built(
        target, "proj:base", _CaptureBuildProgress(), "b1", "address"
    )

    assert res.success is True


def test_is_target_built_succeeds_with_skip_marker(tmp_path):
    crs = _make_crs(tmp_path, outputs=["optional.tar"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")
    (out_dir / ".optional.tar.skip").write_text("")
    progress = _CaptureBuildProgress()

    res = crs.is_target_built(target, "proj:base", progress, "b1", "address")

    assert res.success is True
    assert any(".optional.tar.skip" in note for note in progress.notes)


def test_is_target_built_fails_when_output_and_skip_marker_missing(tmp_path):
    crs = _make_crs(tmp_path, outputs=["missing.bin"])
    target = _FakeTarget()

    res = crs.is_target_built(
        target, "proj:base", _CaptureBuildProgress(), "b1", "address"
    )

    assert res.success is False


# ---------------------------------------------------------------------------
# build_target & __build_target_one
# ---------------------------------------------------------------------------


def test_build_target_noop_when_no_builds_and_no_target_dependent_modules(tmp_path):
    crs = _make_crs(tmp_path, with_build=False, target_dependent_run=False)
    progress = _CaptureBuildProgress()

    res = crs.build_target(_FakeTarget(), "proj:base", progress, "b1", "address")

    assert res.success is True
    assert progress.compose_builds == []
    assert progress.compose_runs == []
    assert progress.stream_cmds == []


def test_build_target_runs_full_build_writes_cache_and_tags_image(tmp_path):
    crs = _make_crs(tmp_path, outputs=["out.bin"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")
    fetch_dir = tmp_path / "fetch"
    src_dir = tmp_path / "src"

    def _produce_output(_project_name, _service):
        (out_dir / "out.bin").write_text("built-binary")

    layers = '["sha256:aaa","sha256:bbb"]'
    expected_hash = hashlib.sha256(layers.encode()).hexdigest()[:12]
    progress = _CaptureBuildProgress(
        inspect_output=layers, on_compose_run=_produce_output
    )

    with patch(
        "oss_crs.src.crs.renderer.render_build_target_docker_compose",
        return_value=("services:\n  target_builder: {}\n", ["render warning"]),
    ) as mock_render:
        res = crs.build_target(
            target,
            "proj:base",
            progress,
            "b1",
            "address",
            build_fetch_dir=fetch_dir,
            input_hash="deadbeef",
            target_source_path=src_dir,
        )

    assert res.success is True
    assert len(progress.compose_builds) == 1
    assert len(progress.compose_runs) == 1
    assert "render warning" in progress.notes
    assert mock_render.call_args.kwargs["build_fetch_dir"] == fetch_dir
    assert mock_render.call_args.kwargs["target_source_path"] == src_dir

    cache_file = out_dir / ".default-build.deadbeef.cache"
    assert cache_file.read_text() == expected_hash

    tag_cmds = [c for c in progress.stream_cmds if c[:2] == ["docker", "tag"]]
    assert len(tag_cmds) == 1
    project_name = progress.compose_builds[0][0]
    assert tag_cmds[0] == [
        "docker",
        "tag",
        f"{project_name}-target_builder",
        "oss-crs-builder:test-crs-default-build-b1",
    ]


def test_build_target_cache_hit_skips_compose_run(tmp_path):
    crs = _make_crs(tmp_path, outputs=["out.bin"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")
    (out_dir / "out.bin").write_text("cached")

    layers = '["sha256:cached"]'
    expected_hash = hashlib.sha256(layers.encode()).hexdigest()[:12]
    (out_dir / ".default-build.cache").write_text(expected_hash)

    progress = _CaptureBuildProgress(inspect_output=layers)

    with patch(
        "oss_crs.src.crs.renderer.render_build_target_docker_compose",
        return_value=("services:\n  target_builder: {}\n", []),
    ):
        res = crs.build_target(target, "proj:base", progress, "b1", "address")

    assert res.success is True
    assert len(progress.compose_builds) == 1
    assert progress.compose_runs == []
    assert any("Build cache is up-to-date" in n for n in progress.notes)
    assert any(c[:2] == ["docker", "tag"] for c in progress.stream_cmds)


def test_build_target_cache_hit_with_missing_outputs_rebuilds(tmp_path):
    crs = _make_crs(tmp_path, outputs=["out.bin"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")

    layers = '["sha256:cached"]'
    expected_hash = hashlib.sha256(layers.encode()).hexdigest()[:12]
    (out_dir / ".default-build.cache").write_text(expected_hash)

    def _produce_output(_project_name, _service):
        (out_dir / "out.bin").write_text("rebuilt")

    progress = _CaptureBuildProgress(
        inspect_output=layers, on_compose_run=_produce_output
    )

    with patch(
        "oss_crs.src.crs.renderer.render_build_target_docker_compose",
        return_value=("services:\n  target_builder: {}\n", []),
    ):
        res = crs.build_target(target, "proj:base", progress, "b1", "address")

    assert res.success is True
    assert len(progress.compose_runs) == 1
    assert any("outputs missing. Rebuilding" in n for n in progress.notes)


def test_build_target_fails_when_image_hash_unavailable(tmp_path):
    crs = _make_crs(tmp_path, outputs=["out.bin"])
    target = _FakeTarget()
    progress = _CaptureBuildProgress(inspect_success=False)

    with patch(
        "oss_crs.src.crs.renderer.render_build_target_docker_compose",
        return_value=("services:\n  target_builder: {}\n", []),
    ):
        res = crs.build_target(target, "proj:base", progress, "b1", "address")

    assert res.success is False
    assert "Failed to get target_builder image hash." in res.error
    assert "services:\n  target_builder: {}" in res.error


def test_build_target_fails_when_docker_tag_fails(tmp_path):
    crs = _make_crs(tmp_path, outputs=["out.bin"])
    target = _FakeTarget()
    out_dir = crs.work_dir.get_build_output_dir("test-crs", target, "b1", "address")

    def _produce_output(_project_name, _service):
        (out_dir / "out.bin").write_text("built")

    progress = _CaptureBuildProgress(tag_success=False, on_compose_run=_produce_output)

    with patch(
        "oss_crs.src.crs.renderer.render_build_target_docker_compose",
        return_value=("services:\n  target_builder: {}\n", []),
    ):
        res = crs.build_target(target, "proj:base", progress, "b1", "address")

    assert res.success is False
    assert "Failed to tag builder image: tag failed" in res.error
    assert "ran target_builder" in res.error


def test_build_target_builds_target_dependent_run_image(tmp_path):
    crs = _make_crs(tmp_path, with_build=False, target_dependent_run=True)
    target = _FakeTarget(image_name="proj:deadbeef99")
    progress = _CaptureBuildProgress()

    with patch(
        "oss_crs.src.crs.subprocess.run", return_value=SimpleNamespace(returncode=1)
    ):
        res = crs.build_target(target, "proj:deadbeef99", progress, "b1", "address")

    assert res.success is True
    assert len(progress.stream_cmds) == 1
    cmd_str = " ".join(progress.stream_cmds[0])
    assert "oss-crs-runner:test-crs-runner-deadbeef99" in cmd_str
    assert "target_base_image=proj:deadbeef99" in cmd_str
    assert f"base_runner_image={target.base_runner_image}" in cmd_str


# ---------------------------------------------------------------------------
# get_image_content_hash
# ---------------------------------------------------------------------------


def test_get_image_content_hash_returns_12_char_sha256_prefix():
    layers = '["sha256:111","sha256:222"]'
    progress = _CaptureBuildProgress(inspect_output=f"  {layers}\n")

    digest = get_image_content_hash("test-img:latest", progress)

    assert digest == hashlib.sha256(layers.encode()).hexdigest()[:12]
    assert progress.stream_cmds[0] == [
        "docker",
        "inspect",
        "--format",
        "{{json .RootFS.Layers}}",
        "test-img:latest",
    ]


def test_get_image_content_hash_returns_none_on_failure_or_empty_output():
    assert (
        get_image_content_hash(
            "missing:latest", _CaptureBuildProgress(inspect_success=False)
        )
        is None
    )
    assert (
        get_image_content_hash(
            "empty:latest", _CaptureBuildProgress(inspect_output=None)
        )
        is None
    )
