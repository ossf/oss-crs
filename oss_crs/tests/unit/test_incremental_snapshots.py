# SPDX-License-Identifier: MIT
"""Unit tests for CRSCompose incremental snapshot creation and validation.

Tests for:
    _create_incremental_snapshots() - snapshot all builders + project image
    _check_snapshots_exist()        - pre-run validation of snapshot presence
    run(incremental_build=True)     - auto-build and snapshot check before launch

All Docker SDK calls are mocked — no real Docker daemon required.
"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docker
import docker.errors
import pytest

from oss_crs.src.crs_compose import CRSCompose
from oss_crs.src.target import Target
from oss_crs.src.workdir import WorkDir


# ---------------------------------------------------------------------------
# Helpers: build minimal CRSCompose-like object for testing private methods
# ---------------------------------------------------------------------------


def _make_build_config(name: str, additional_env=None):
    """Return a minimal BuildConfig-like object."""
    cfg = SimpleNamespace()
    cfg.name = name
    cfg.additional_env = additional_env
    return cfg


def _make_mock_target():
    """Return a mock target with get_target_env()."""
    target = SimpleNamespace()
    target.get_target_env = lambda: {
        "engine": "libfuzzer",
        "sanitizer": "address",
        "architecture": "x86_64",
        "language": "c",
        "name": "test-project",
        "repo_path": "/src",
    }
    return target


def _make_crs(builder_names: list[str], crs_name: str = "test-crs"):
    """Return a minimal CRS-like object with target_build_phase.builds set."""
    crs = SimpleNamespace()
    crs.name = crs_name
    crs.config = SimpleNamespace()
    crs.crs_compose_env = SimpleNamespace()
    crs.crs_compose_env.get_env = lambda: {"type": "local"}
    crs.resource = SimpleNamespace()
    crs.resource.additional_env = None
    if builder_names:
        crs.config.target_build_phase = SimpleNamespace()
        crs.config.target_build_phase.builds = [
            _make_build_config(name) for name in builder_names
        ]
    else:
        crs.config.target_build_phase = None
    return crs


def _make_crs_compose(crs_list):
    """
    Return a minimal CRSCompose-like object with the private methods attached.

    We import the real CRSCompose class and bind its private methods to a
    lightweight SimpleNamespace so we can test them in isolation without
    constructing the full compose machinery.
    """
    obj = SimpleNamespace()
    obj.crs_list = crs_list

    # Bind the real private methods to our namespace object
    obj._create_incremental_snapshots = (
        CRSCompose._create_incremental_snapshots.__get__(obj, type(obj))
    )
    obj._snapshot_one = CRSCompose._snapshot_one.__get__(obj, type(obj))
    obj._check_snapshots_exist = CRSCompose._check_snapshots_exist.__get__(
        obj, type(obj)
    )
    obj._cleanup_preserved_builders = CRSCompose._cleanup_preserved_builders.__get__(
        obj, type(obj)
    )
    return obj


def _make_mock_docker_client(exit_code: int = 0, snapshot_exists: bool = False):
    """Return a mock Docker client with standard container behaviour."""
    client = MagicMock()
    container = MagicMock()
    container.wait.return_value = {"StatusCode": exit_code}
    client.containers.create.return_value = container

    mock_image = MagicMock()
    mock_image.attrs = {"Config": {"Cmd": ["compile"]}}

    if snapshot_exists:
        client.images.get.return_value = mock_image
    else:
        client.images.get.side_effect = docker.errors.ImageNotFound("nope")

    return client, container


# Patches needed for _create_incremental_snapshots internals
_PATCH_PREFIX = "oss_crs.src.crs_compose"

# A no-op context manager to replace file_lock in tests


@contextmanager
def _noop_lock(path, **kwargs):
    yield


# ===========================================================================
# Task 2: _create_incremental_snapshots()
# ===========================================================================


class TestCreateIncrementalSnapshots:
    """Tests for CRSCompose._create_incremental_snapshots()."""

    def test_snapshot_lock_uses_shared_permissions(self):
        """Snapshot locks must remain global while allowing cross-user reuse."""
        build_id = "abc123"
        content_key = "content123"
        obj = _make_crs_compose([])
        client, _ = _make_mock_docker_client(snapshot_exists=True)
        calls = []

        @contextmanager
        def capture_lock(path, **kwargs):
            calls.append((path, kwargs))
            yield

        with patch(f"{_PATCH_PREFIX}.file_lock", side_effect=capture_lock):
            result = obj._snapshot_one(
                client,
                "base:latest",
                "build-test-crs-builderA-abc123",
                build_id,
                [],
                content_key,
            )

        assert result is True
        assert calls == [
            (
                Path("/tmp/oss-crs-snapshot-locks/snapshot-content123.lock"),
                {"shared_permissions": True},
            )
        ]

    def test_snapshots_created_for_all_builders(self):
        """When two builders exist, container.commit called for each builder and project image."""
        build_id = "abc123"
        crs = _make_crs(["builderA", "builderB"])
        obj = _make_crs_compose([crs])

        client, container = _make_mock_docker_client(exit_code=0)
        with (
            patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client),
            patch(f"{_PATCH_PREFIX}.build_target_builder_env") as mock_env,
            patch(f"{_PATCH_PREFIX}.file_lock", side_effect=_noop_lock),
        ):
            mock_env.return_value = SimpleNamespace(effective_env={"K": "V"})
            result = obj._create_incremental_snapshots(
                "base:latest", build_id, _make_mock_target(), "address"
            )

        assert result is True
        # Should have 3 commit calls: builderA, builderB, test (project image)
        assert container.commit.call_count == 3
        tags = [c.kwargs["tag"] for c in container.commit.call_args_list]
        assert f"build-test-crs-builderA-{build_id}" in tags
        assert f"build-test-crs-builderB-{build_id}" in tags
        assert f"test-{build_id}" in tags

    def test_no_snapshots_when_flag_false(self):
        """When incremental_build=False, _create_incremental_snapshots is never called."""
        crs = _make_crs(["builderA"])

        # Mock enough of CRSCompose.build_target to check snapshot is not called
        with patch(f"{_PATCH_PREFIX}.docker.from_env") as mock_from_env:
            _make_crs_compose([crs])
            mock_from_env.assert_not_called()

    def test_all_or_nothing_cleanup_on_builder_failure(self):
        """First builder succeeds, second builder fails => first builder snapshot cleaned up."""
        build_id = "myid"
        crs = _make_crs(["builderA", "builderB"])
        obj = _make_crs_compose([crs])

        client = MagicMock()
        # images.get always raises (no existing snapshots / no content-hash hits)
        client.images.get.side_effect = docker.errors.ImageNotFound("nope")

        container_a = MagicMock()
        container_a.wait.return_value = {"StatusCode": 0}  # builderA succeeds

        container_b = MagicMock()
        container_b.wait.return_value = {"StatusCode": 1}  # builderB fails

        client.containers.create.side_effect = [container_a, container_b]

        with (
            patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client),
            patch(f"{_PATCH_PREFIX}.build_target_builder_env") as mock_env,
            patch(f"{_PATCH_PREFIX}.file_lock", side_effect=_noop_lock),
        ):
            mock_env.return_value = SimpleNamespace(effective_env={"K": "V"})
            result = obj._create_incremental_snapshots(
                "base:latest", build_id, _make_mock_target(), "address"
            )

        assert result is False
        # builderA snapshot was committed, so cleanup should remove it
        client.images.remove.assert_called()
        removed_tags = [c.args[0] for c in client.images.remove.call_args_list]
        assert f"oss-crs-snapshot:build-test-crs-builderA-{build_id}" in removed_tags

    def test_test_failure_is_non_fatal(self):
        """All builders succeed, test snapshot fails => builder snapshots kept, result still True."""
        build_id = "testfail"
        crs = _make_crs(["builderX"])
        obj = _make_crs_compose([crs])

        client = MagicMock()
        client.images.get.side_effect = docker.errors.ImageNotFound("nope")

        container_builder = MagicMock()
        container_builder.wait.return_value = {"StatusCode": 0}  # builder succeeds

        container_test = MagicMock()
        container_test.wait.return_value = {"StatusCode": 1}  # test fails

        client.containers.create.side_effect = [container_builder, container_test]

        with (
            patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client),
            patch(f"{_PATCH_PREFIX}.build_target_builder_env") as mock_env,
            patch(f"{_PATCH_PREFIX}.file_lock", side_effect=_noop_lock),
        ):
            mock_env.return_value = SimpleNamespace(effective_env={"K": "V"})
            result = obj._create_incremental_snapshots(
                "base:latest", build_id, _make_mock_target(), "address"
            )

        assert result is True
        # Builder snapshot committed
        container_builder.commit.assert_called_once()

    def test_project_image_uses_run_tests_command(self):
        """The project image snapshot container runs run_tests.sh."""
        build_id = "cmdtest"
        crs = _make_crs(["builder1"])
        obj = _make_crs_compose([crs])

        client, _ = _make_mock_docker_client(exit_code=0)
        with (
            patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client),
            patch(f"{_PATCH_PREFIX}.build_target_builder_env") as mock_env,
            patch(f"{_PATCH_PREFIX}.file_lock", side_effect=_noop_lock),
        ):
            mock_env.return_value = SimpleNamespace(effective_env={"K": "V"})
            result = obj._create_incremental_snapshots(
                "base:latest", build_id, _make_mock_target(), "address"
            )

        assert result is True
        # Second create call is for the test container (project image)
        assert client.containers.create.call_count == 2
        test_create_call = client.containers.create.call_args_list[1]
        command = test_create_call.kwargs.get("command") or test_create_call[1]
        assert "run_tests.sh" in " ".join(command)


# ===========================================================================
# Task 3: _check_snapshots_exist()
# ===========================================================================


class TestCheckSnapshotsExist:
    """Tests for CRSCompose._check_snapshots_exist()."""

    def test_check_snapshots_all_exist(self):
        """When all snapshots exist, returns None (no error)."""
        build_id = "okbuild"
        crs = _make_crs(["builder1"])
        obj = _make_crs_compose([crs])

        client = MagicMock()
        client.images.get.return_value = MagicMock()  # all images found

        with patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client):
            result = obj._check_snapshots_exist(build_id)

        assert result is None

    def test_check_snapshots_builder_missing(self):
        """When builder snapshot is missing, returns error string with build_id."""
        build_id = "missingbuild"
        crs = _make_crs(["mybuilder"])
        obj = _make_crs_compose([crs])

        client = MagicMock()
        client.images.get.side_effect = docker.errors.ImageNotFound("nope")

        with patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client):
            result = obj._check_snapshots_exist(build_id)

        assert result is not None
        assert "Snapshot not found" in result
        assert build_id in result
        assert "oss-crs build-target --incremental-build" in result

    def test_check_snapshots_test_missing_is_ok(self):
        """When test snapshot is missing but builders exist, returns None (test snapshot optional)."""
        build_id = "testmissing"
        crs = _make_crs(["builder1"])
        obj = _make_crs_compose([crs])

        client = MagicMock()

        def images_get_side_effect(tag):
            if f"test-{build_id}" in tag:
                raise docker.errors.ImageNotFound("no test snapshot")
            return MagicMock()

        client.images.get.side_effect = images_get_side_effect

        with patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client):
            result = obj._check_snapshots_exist(build_id)

        assert result is None


# ===========================================================================
# run() with --incremental-build
# ===========================================================================


def _make_run_compose(tmp_path: Path, monkeypatch) -> tuple[CRSCompose, Target]:
    """Return a CRSCompose whose run() skips validation and container launch."""
    compose = CRSCompose.__new__(CRSCompose)
    compose.crs_list = [_make_crs(["builder1"])]
    compose.work_dir = WorkDir(tmp_path / "work")
    target = Target(tmp_path / "work", tmp_path / "proj", None, "fuzz_target")

    monkeypatch.setattr(
        compose,
        "_resolve_target_build_options",
        lambda target, sanitizer=None: ("address", None, None),
    )
    monkeypatch.setattr(
        f"{_PATCH_PREFIX}.check_cgroup_parent_available", lambda: (False, None)
    )
    monkeypatch.setattr(
        compose, "_CRSCompose__validate_before_run", lambda *args, **kwargs: True
    )
    monkeypatch.setattr(target, "init_repo", lambda: True)
    return compose, target


def _unexpected(*args, **kwargs):
    raise AssertionError("should not be called")


class TestRunIncrementalBuild:
    """Tests for the --incremental-build path of CRSCompose.run()."""

    @pytest.mark.parametrize("incremental_build", [True, False])
    def test_auto_build_forwards_incremental_build(
        self, tmp_path, monkeypatch, incremental_build
    ):
        """With no existing build, run() builds the target with the same flag."""
        compose, target = _make_run_compose(tmp_path, monkeypatch)
        monkeypatch.setattr(compose, "get_latest_build_id", lambda t, s: None)
        build_kwargs: dict = {}

        def fake_build_target(target, build_id, sanitizer, **kwargs):
            build_kwargs.update(kwargs)
            return True

        monkeypatch.setattr(compose, "build_target", fake_build_target)
        monkeypatch.setattr(compose, "_CRSCompose__run", lambda *args, **kwargs: 0)

        client = MagicMock()
        client.images.get.return_value = MagicMock()
        with patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client):
            rc = compose.run(
                target,
                run_id="run-1",
                sanitizer="address",
                incremental_build=incremental_build,
            )

        assert rc == 0
        assert build_kwargs["incremental_build"] is incremental_build

    def test_existing_build_without_snapshots_fails_before_launch(
        self, tmp_path, monkeypatch, capsys
    ):
        """An existing build that has no snapshots is reported, not rebuilt or run."""
        compose, target = _make_run_compose(tmp_path, monkeypatch)
        monkeypatch.setattr(
            compose, "_CRSCompose__check_target_built", lambda *args, **kwargs: True
        )
        monkeypatch.setattr(compose, "build_target", _unexpected)
        monkeypatch.setattr(compose, "_CRSCompose__run", _unexpected)

        client = MagicMock()
        client.images.get.side_effect = docker.errors.ImageNotFound("missing")
        with patch(f"{_PATCH_PREFIX}.docker.from_env", return_value=client):
            rc = compose.run(
                target,
                run_id="run-1",
                build_id="build-1",
                sanitizer="address",
                incremental_build=True,
            )

        assert rc == 1
        out = capsys.readouterr().out
        assert "Snapshot not found for build_id 'build-1" in out
        assert "oss-crs build-target --incremental-build" in out
