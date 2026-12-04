# SPDX-License-Identifier: MIT
"""Unit tests for registry-backed BuildKit layer caching of target base images."""

from pathlib import Path

from oss_crs.src.crs_compose import CRSCompose
from oss_crs.src.target import Target
from oss_crs.src.ui import TaskResult


class _CaptureProgress:
    def __init__(self) -> None:
        self.cmd: list[str] = []

    def run_command_with_streaming_output(self, cmd, cwd=None, info_text=None):
        self.cmd = list(cmd)
        return TaskResult(success=True)


def _cache_pairs(cmd: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for flag in ("--cache-from", "--cache-to"):
        if flag in cmd:
            pairs.append((flag, cmd[cmd.index(flag) + 1]))
    return pairs


def _make_target(tmp_path: Path, *, with_repo: bool) -> Target:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "Dockerfile").write_text("FROM base\n")
    work = tmp_path / "work"
    work.mkdir()
    target = Target.__new__(Target)
    target.name = "demo"
    target.proj_path = proj
    target.work_dir = work
    if with_repo:
        target.repo_path = tmp_path / "repo"
        target.repo_path.mkdir()
    return target


def _build(target: Target, *, with_repo: bool, **kwargs) -> _CaptureProgress:
    progress = _CaptureProgress()
    method = (
        target._Target__build_docker_image_with_repo
        if with_repo
        else target._Target__build_docker_image_plain
    )
    result = method("demo:tag", progress, **kwargs)
    assert result.success
    return progress


class TestBuildxCacheFlags:
    def test_with_repo_build_uses_registry_cache(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=True)
        progress = _build(
            target,
            with_repo=True,
            docker_registry="ghcr.io/my-org/my-crs",
        )
        assert "--no-cache" not in progress.cmd
        assert _cache_pairs(progress.cmd) == [
            (
                "--cache-from",
                "type=registry,ref=ghcr.io/my-org/my-crs/demo:buildcache",
            ),
            (
                "--cache-to",
                "type=registry,ref=ghcr.io/my-org/my-crs/demo:buildcache,mode=max",
            ),
        ]

    def test_plain_build_uses_registry_cache(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=False)
        progress = _build(
            target,
            with_repo=False,
            docker_registry="registry.example.com/team",
        )
        assert _cache_pairs(progress.cmd) == [
            (
                "--cache-from",
                "type=registry,ref=registry.example.com/team/demo:buildcache",
            ),
            (
                "--cache-to",
                "type=registry,ref=registry.example.com/team/demo:buildcache,mode=max",
            ),
        ]

    def test_no_registry_keeps_status_quo(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=True)
        progress = _build(target, with_repo=True)
        assert _cache_pairs(progress.cmd) == []
        assert "--no-cache" not in progress.cmd

    def test_force_rebuild_bypasses_external_cache(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=True)
        progress = _build(
            target,
            with_repo=True,
            no_cache=True,
            docker_registry="ghcr.io/my-org/my-crs",
        )
        assert "--no-cache" in progress.cmd
        assert _cache_pairs(progress.cmd) == []

    def test_trailing_slash_in_registry_is_normalized(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=False)
        progress = _build(
            target,
            with_repo=False,
            docker_registry="ghcr.io/my-org/my-crs/",
        )
        refs = [value for _flag, value in _cache_pairs(progress.cmd)]
        assert len(refs) == 2
        assert all(
            ref.startswith("type=registry,ref=ghcr.io/my-org/my-crs/demo:buildcache")
            for ref in refs
        )
        assert "//demo" not in " ".join(progress.cmd)

    def test_empty_registry_string_is_ignored(self, tmp_path: Path) -> None:
        target = _make_target(tmp_path, with_repo=False)
        progress = _build(target, with_repo=False, docker_registry="")
        assert _cache_pairs(progress.cmd) == []


class TestBuildDockerImagePlumbing:
    def test_registry_flows_to_repo_overlay_builder(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        proj = tmp_path / "proj"
        proj.mkdir()
        (proj / "Dockerfile").write_text("FROM base\n")
        repo = tmp_path / "repo"
        repo.mkdir()

        target = Target.__new__(Target)
        target.name = "demo"
        target.proj_path = proj
        target.work_dir = tmp_path / "work"
        target.work_dir.mkdir()
        target.repo_path = repo
        target._user_provided_repo = True
        target.repo_hash = "deadbeef1234"
        target.init_repo = lambda: True

        captured: dict = {}

        def fake_build(image_tag, progress, *, no_cache, docker_registry):
            captured["no_cache"] = no_cache
            captured["docker_registry"] = docker_registry
            return TaskResult(success=True)

        class _FakeMultiTaskProgress:
            def __init__(self, tasks, title=None, console=None):
                self._tasks = tasks

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def add_items_to_head(self, items):
                pass

            def run_added_tasks(self):
                for _label, fn in self._tasks:
                    if not fn(self).success:
                        return TaskResult(success=False)
                return TaskResult(success=True)

        class _Completed:
            returncode = 1

        monkeypatch.setattr(
            "oss_crs.src.target.subprocess.run", lambda *_a, **_k: _Completed()
        )
        monkeypatch.setattr(
            "oss_crs.src.target.MultiTaskProgress", _FakeMultiTaskProgress
        )
        monkeypatch.setattr(target, "_Target__build_docker_image_with_repo", fake_build)

        tag = target.build_docker_image(docker_registry="ghcr.io/my-org/my-crs")

        assert tag == target.get_docker_image_name()
        assert captured == {
            "no_cache": False,
            "docker_registry": "ghcr.io/my-org/my-crs",
        }


class TestCrsComposeRegistryResolution:
    def _compose(self, *, build_cache: bool, registry: str) -> CRSCompose:
        compose = CRSCompose.__new__(CRSCompose)
        compose.build_cache = build_cache

        class _Config:
            docker_registry = registry

        compose.config = _Config()
        return compose

    def test_registry_returned_when_enabled(self) -> None:
        compose = self._compose(build_cache=True, registry="ghcr.io/my-org")
        assert compose.target_build_cache_registry() == "ghcr.io/my-org"

    def test_none_when_disabled(self) -> None:
        compose = self._compose(build_cache=False, registry="ghcr.io/my-org")
        assert compose.target_build_cache_registry() is None

    def test_none_when_registry_empty(self) -> None:
        compose = self._compose(build_cache=True, registry="")
        assert compose.target_build_cache_registry() is None
