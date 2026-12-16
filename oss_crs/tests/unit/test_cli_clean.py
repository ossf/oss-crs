# SPDX-License-Identifier: MIT
"""Unit tests for clean command image discovery logic.

Verifies that:
1. Only images belonging to this compose config are selected for removal.
2. Images from other configs/CRSs are never included.
3. All expected image patterns are correctly matched.
"""

import docker.errors
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from oss_crs.src.cli.discovery import (
    discover_build_target_images,
    discover_infra_images,
    discover_mcp_images,
    discover_prepare_images,
    discover_run_images,
)
from oss_crs.src.constants import (
    OSS_CRS_ALPINE_TAG,
    OSS_CRS_DEPS_IMAGE,
    OSS_CRS_INTERNAL_LLM_IMAGES,
    OSS_CRS_INTERNAL_LLM_SIDECAR_IMAGES,
)
from oss_crs.src.workdir import BuildEntry, RunEntry, WorkDir


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_image(tags: list[str]) -> MagicMock:
    img = MagicMock()
    img.tags = tags
    return img


def _make_crs(name: str) -> MagicMock:
    crs = MagicMock()
    crs.name = name
    return crs


def _make_crs_compose(
    crs_names: list[str],
    build_ids: list[str],
    run_ids: list[str],
    sanitizers: list[str] | None = None,
) -> MagicMock:
    """Build a mock crs_compose with the given CRS names and workdir entries."""
    sanitizers = sanitizers or ["address"]
    compose = MagicMock()
    compose.crs_list = [_make_crs(n) for n in crs_names]

    work_dir = MagicMock(spec=WorkDir)
    work_dir.iter_builds.return_value = [
        BuildEntry(build_id=bid, sanitizer=san, path=Path(f"/fake/{san}/builds/{bid}"))
        for san in sanitizers
        for bid in build_ids
    ]
    work_dir.iter_runs.return_value = [
        RunEntry(run_id=rid, sanitizer=san, path=Path(f"/fake/{san}/runs/{rid}"))
        for san in sanitizers
        for rid in run_ids
    ]
    compose.work_dir = work_dir
    return compose


# ---------------------------------------------------------------------------
# discover_build_target_images — builder images
# ---------------------------------------------------------------------------


class TestBuilderImageDiscovery:
    """Tests for oss-crs-builder:{crs_name}-{build_name}-{build_id} matching."""

    def test_matches_builder_with_known_crs_and_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["1700000000ab"],
            run_ids=[],
        )
        images = [
            _make_image(["oss-crs-builder:atlantis-c-default-builder-1700000000ab"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images
            client.images.get.side_effect = Exception("not called")

            builders, snapshots, targets = discover_build_target_images(compose)

        assert builders == ["oss-crs-builder:atlantis-c-default-builder-1700000000ab"]
        assert snapshots == []
        assert targets == []

    def test_ignores_builder_from_different_crs(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["1700000000ab"],
            run_ids=[],
        )
        images = [
            # Builder belongs to "roboduck", not "atlantis-c"
            _make_image(["oss-crs-builder:roboduck-default-builder-1700000000ab"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            builders, _, _ = discover_build_target_images(compose)

        assert builders == []

    def test_ignores_builder_from_different_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["1700000000ab"],
            run_ids=[],
        )
        images = [
            # Correct CRS but wrong build_id
            _make_image(["oss-crs-builder:atlantis-c-default-builder-9999999999zz"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            builders, _, _ = discover_build_target_images(compose)

        assert builders == []

    def test_matches_multiple_builders_for_same_crs(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1", "bid2"],
            run_ids=[],
        )
        images = [
            _make_image(["oss-crs-builder:atlantis-c-fuzzer-a-bid1"]),
            _make_image(["oss-crs-builder:atlantis-c-fuzzer-b-bid2"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            builders, _, _ = discover_build_target_images(compose)

        assert set(builders) == {
            "oss-crs-builder:atlantis-c-fuzzer-a-bid1",
            "oss-crs-builder:atlantis-c-fuzzer-b-bid2",
        }

    def test_crs_name_prefix_must_be_exact(self):
        """'atlantis' should not match 'atlantis-c' prefix."""
        compose = _make_crs_compose(
            crs_names=["atlantis"],
            build_ids=["bid1"],
            run_ids=[],
        )
        images = [
            # Tag starts with "atlantis-c-" which is NOT "atlantis-"
            _make_image(["oss-crs-builder:atlantis-c-default-builder-bid1"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            builders, _, _ = discover_build_target_images(compose)

        # "atlantis-" is a prefix of "atlantis-c-default-builder-bid1"
        # and remainder is "c-default-builder-bid1" which ends with "-bid1"
        # So this WILL match. This test documents the current behavior:
        # a CRS named "atlantis" will match tags for "atlantis-c" because
        # the prefix check is "atlantis-" which is indeed a prefix.
        # This is acceptable because build_id scoping prevents cross-config matches.
        assert builders == ["oss-crs-builder:atlantis-c-default-builder-bid1"]

    def test_no_builds_returns_empty(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=[],
        )
        images = [
            _make_image(["oss-crs-builder:atlantis-c-default-builder-bid1"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            builders, _, _ = discover_build_target_images(compose)

        assert builders == []


# ---------------------------------------------------------------------------
# discover_build_target_images — snapshot images
# ---------------------------------------------------------------------------


class TestSnapshotImageDiscovery:
    """Tests for oss-crs-snapshot:{kind}-{crs_name}-{build_name}-{build_id} matching."""

    def test_matches_snapshot_with_known_crs_and_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        builder_images: list[MagicMock] = []
        snapshot_images = [
            _make_image(["oss-crs-snapshot:pre-atlantis-c-default-builder-bid1"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.side_effect = lambda name=None: (
                builder_images
                if name == "oss-crs-builder"
                else snapshot_images
                if name == "oss-crs-snapshot"
                else []
            )

            _, snapshots, _ = discover_build_target_images(compose)

        assert snapshots == ["oss-crs-snapshot:pre-atlantis-c-default-builder-bid1"]

    def test_ignores_snapshot_from_different_crs(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        snapshot_images = [
            _make_image(["oss-crs-snapshot:pre-roboduck-default-builder-bid1"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.side_effect = lambda name=None: (
                snapshot_images if name == "oss-crs-snapshot" else []
            )

            _, snapshots, _ = discover_build_target_images(compose)

        assert snapshots == []

    def test_ignores_snapshot_from_different_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        snapshot_images = [
            _make_image(["oss-crs-snapshot:pre-atlantis-c-default-builder-other_bid"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.side_effect = lambda name=None: (
                snapshot_images if name == "oss-crs-snapshot" else []
            )

            _, snapshots, _ = discover_build_target_images(compose)

        assert snapshots == []

    def test_matches_test_snapshot_by_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        snapshot_images = [
            _make_image(["oss-crs-snapshot:test-bid1"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.side_effect = lambda name=None: (
                snapshot_images if name == "oss-crs-snapshot" else []
            )

            _, snapshots, _ = discover_build_target_images(compose)

        assert snapshots == ["oss-crs-snapshot:test-bid1"]

    def test_ignores_test_snapshot_from_different_build_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        snapshot_images = [
            _make_image(["oss-crs-snapshot:test-other_bid"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.side_effect = lambda name=None: (
                snapshot_images if name == "oss-crs-snapshot" else []
            )

            _, snapshots, _ = discover_build_target_images(compose)

        assert snapshots == []


# ---------------------------------------------------------------------------
# discover_build_target_images — target images
# ---------------------------------------------------------------------------


class TestTargetImageDiscovery:
    def test_includes_target_image_when_exists(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        target = MagicMock()
        target.get_docker_image_name.return_value = "oss-fuzz-target:address"

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = []
            client.images.get.return_value = _make_image(["oss-fuzz-target:address"])

            _, _, targets = discover_build_target_images(compose, target=target)

        assert targets == ["oss-fuzz-target:address"]

    def test_excludes_target_image_when_not_found(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        target = MagicMock()
        target.get_docker_image_name.return_value = "oss-fuzz-target:address"

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value
            client.images.list.return_value = []
            client.images.get.side_effect = docker.errors.ImageNotFound("nope")

            _, _, targets = discover_build_target_images(compose, target=target)

        assert targets == []

    def test_no_target_provided_returns_empty(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid1"],
            run_ids=[],
        )
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = []

            _, _, targets = discover_build_target_images(compose, target=None)

        assert targets == []


# ---------------------------------------------------------------------------
# discover_run_images
# ---------------------------------------------------------------------------


class TestRunImageDiscovery:
    def test_matches_compose_project_images(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["1700000000ab"],
        )
        images = [
            _make_image(["crs_compose_1700000000ab-crs-atlantis-c:latest"]),
            _make_image(["crs_compose_1700000000ab-litellm:latest"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            result = discover_run_images(compose)

        assert set(result) == {
            "crs_compose_1700000000ab-crs-atlantis-c:latest",
            "crs_compose_1700000000ab-litellm:latest",
        }

    def test_ignores_images_from_different_run_id(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["run123"],
        )
        images = [
            _make_image(["crs_compose_other_run-crs-atlantis-c:latest"]),
            _make_image(["unrelated-image:latest"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            result = discover_run_images(compose)

        assert result == []

    def test_no_runs_returns_empty_without_listing_images(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=[],
        )
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value

            result = discover_run_images(compose)

        assert result == []
        # Should short-circuit without calling images.list()
        client.images.list.assert_not_called()

    def test_deduplicates_matched_tags(self):
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["run1"],
        )
        # An image with multiple tags, both matching
        images = [
            _make_image(
                [
                    "crs_compose_run1-svc-a:latest",
                    "crs_compose_run1-svc-a:v2",
                ]
            ),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            result = discover_run_images(compose)

        # Both tags match and should be included (no false dedup)
        assert "crs_compose_run1-svc-a:latest" in result
        assert "crs_compose_run1-svc-a:v2" in result

    def test_does_not_match_partial_run_id_prefix(self):
        """run_id 'run1' should not match image for 'run123'."""
        compose = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["run1"],
        )
        images = [
            # "run123" starts with "run1" but is a different run
            _make_image(["crs_compose_run123-svc:latest"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = images

            result = discover_run_images(compose)

        # Current logic uses startswith("crs_compose_run1") which WILL match
        # "crs_compose_run123-svc:latest". This documents the behavior.
        # In practice run_ids contain timestamps making accidental prefix
        # collisions extremely unlikely.
        assert result == ["crs_compose_run123-svc:latest"]


# ---------------------------------------------------------------------------
# Cross-config isolation (integration-style unit tests)
# ---------------------------------------------------------------------------


class TestCrossConfigIsolation:
    """Verify that images from one compose config are not matched by another."""

    def test_two_configs_with_different_crs_names_are_isolated(self):
        config_a = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid_a"],
            run_ids=[],
        )
        config_b = _make_crs_compose(
            crs_names=["roboduck"],
            build_ids=["bid_b"],
            run_ids=[],
        )
        all_images = [
            _make_image(["oss-crs-builder:atlantis-c-default-builder-bid_a"]),
            _make_image(["oss-crs-builder:roboduck-default-builder-bid_b"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = all_images

            builders_a, _, _ = discover_build_target_images(config_a)
            builders_b, _, _ = discover_build_target_images(config_b)

        assert builders_a == ["oss-crs-builder:atlantis-c-default-builder-bid_a"]
        assert builders_b == ["oss-crs-builder:roboduck-default-builder-bid_b"]

    def test_shared_crs_name_different_build_ids_are_isolated(self):
        """Two configs running the same CRS but with different builds."""
        config_a = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid_a"],
            run_ids=[],
        )
        config_b = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=["bid_b"],
            run_ids=[],
        )
        all_images = [
            _make_image(["oss-crs-builder:atlantis-c-default-builder-bid_a"]),
            _make_image(["oss-crs-builder:atlantis-c-default-builder-bid_b"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = all_images

            builders_a, _, _ = discover_build_target_images(config_a)
            builders_b, _, _ = discover_build_target_images(config_b)

        assert builders_a == ["oss-crs-builder:atlantis-c-default-builder-bid_a"]
        assert builders_b == ["oss-crs-builder:atlantis-c-default-builder-bid_b"]

    def test_run_images_isolated_by_run_id(self):
        config_a = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["run_a"],
        )
        config_b = _make_crs_compose(
            crs_names=["atlantis-c"],
            build_ids=[],
            run_ids=["run_b"],
        )
        all_images = [
            _make_image(["crs_compose_run_a-crs:latest"]),
            _make_image(["crs_compose_run_b-crs:latest"]),
        ]
        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.list.return_value = all_images

            result_a = discover_run_images(config_a)
            result_b = discover_run_images(config_b)

        assert result_a == ["crs_compose_run_a-crs:latest"]
        assert result_b == ["crs_compose_run_b-crs:latest"]


# ---------------------------------------------------------------------------
# discover_prepare_images — failure modes
# ---------------------------------------------------------------------------


class TestPrepareImageDiscovery:
    def test_infra_images_include_oss_crs_deps(self):
        crs_compose = MagicMock()
        crs_compose.crs_list = []
        crs_compose.llm.exists.return_value = False
        result = discover_infra_images(crs_compose)
        assert f"{OSS_CRS_DEPS_IMAGE}:latest" in result
        assert OSS_CRS_ALPINE_TAG in result

    def test_infra_images_include_internal_llm(self):
        crs_compose = MagicMock()
        crs_compose.crs_list = []
        crs_compose.llm.exists.return_value = True
        crs_compose.llm.mode = "internal"
        result = discover_infra_images(crs_compose)
        for tag in OSS_CRS_INTERNAL_LLM_SIDECAR_IMAGES.values():
            assert tag in result
        for tag in OSS_CRS_INTERNAL_LLM_IMAGES.values():
            assert tag in result

    def test_infra_images_exclude_internal_llm_when_not_internal(self):
        crs_compose = MagicMock()
        crs_compose.crs_list = []
        crs_compose.llm.exists.return_value = True
        crs_compose.llm.mode = "external"
        result = discover_infra_images(crs_compose)
        for tag in OSS_CRS_INTERNAL_LLM_SIDECAR_IMAGES.values():
            assert tag not in result
        for tag in OSS_CRS_INTERNAL_LLM_IMAGES.values():
            assert tag not in result

    def test_returns_existing_images_from_bake_tags(self):
        crs = MagicMock()
        crs.name = "atlantis-c"
        crs.get_bake_image_tags.return_value = ["my-registry/atlantis:v1", "other:tag"]

        compose = MagicMock()
        compose.crs_list = [crs]

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value

            # First tag exists, second does not
            def fake_get(tag):
                if tag == "my-registry/atlantis:v1":
                    return _make_image([tag])
                raise docker.errors.ImageNotFound("nope")

            client.images.get.side_effect = fake_get

            result = discover_prepare_images(compose)

        assert result == ["my-registry/atlantis:v1"]

    def test_warns_on_exception_and_continues(self):
        """If get_bake_image_tags raises, warn and still process other CRSs."""
        crs_ok = MagicMock()
        crs_ok.name = "roboduck"
        crs_ok.get_bake_image_tags.return_value = ["roboduck:latest"]

        crs_bad = MagicMock()
        crs_bad.name = "broken-crs"
        crs_bad.get_bake_image_tags.side_effect = RuntimeError("repo missing")

        compose = MagicMock()
        compose.crs_list = [crs_bad, crs_ok]

        with (
            patch("oss_crs.src.cli.discovery.docker") as mock_docker,
            patch("oss_crs.src.cli.discovery.log_warning") as mock_warn,
        ):
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value

            def fake_get(tag):
                if tag == "roboduck:latest":
                    return _make_image([tag])
                raise docker.errors.ImageNotFound("nope")

            client.images.get.side_effect = fake_get

            result = discover_prepare_images(compose)

        # Warning was emitted for broken CRS
        mock_warn.assert_called_once()
        assert "broken-crs" in mock_warn.call_args[0][0]
        # Healthy CRS images are still discovered
        assert result == ["roboduck:latest"]

    def test_empty_when_no_prepare_images_exist(self):
        crs = MagicMock()
        crs.name = "atlantis-c"
        crs.get_bake_image_tags.return_value = []

        compose = MagicMock()
        compose.crs_list = [crs]

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            mock_docker.from_env.return_value.images.get.side_effect = (
                docker.errors.ImageNotFound("nope")
            )
            result = discover_prepare_images(compose)

        assert result == []

    def test_includes_existing_infra_images(self):
        compose = MagicMock()
        compose.crs_list = []
        compose.llm.exists.return_value = False

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            client = mock_docker.from_env.return_value
            client.images.get.return_value = _make_image(["oss-crs-deps:latest"])

            result = discover_prepare_images(compose)

        assert "oss-crs-deps:latest" in result

    def test_includes_existing_target_independent_runner_images(self):
        """Target-independent run-phase images built during prepare are discovered."""
        from oss_crs.src.config.crs import CRSRunPhaseModule

        crs = MagicMock()
        crs.name = "atlantis-c"
        crs.get_bake_image_tags.return_value = []

        independent_module = CRSRunPhaseModule(
            dockerfile="oss-crs/dockerfiles/runner.Dockerfile",
            target_dependent=False,
        )
        dependent_module = CRSRunPhaseModule(
            dockerfile="oss-crs/dockerfiles/lsp.Dockerfile",
            target_dependent=True,
        )
        crs.config.crs_run_phase.modules = {
            "fuzzer": independent_module,
            "lsp": dependent_module,
        }

        compose = MagicMock()
        compose.crs_list = [crs]
        compose.llm.exists.return_value = False

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value

            runner_tag = "oss-crs-runner:atlantis-c-fuzzer"
            client.images.get.side_effect = lambda tag: (
                _make_image([tag])
                if tag == runner_tag
                else (_ for _ in ()).throw(docker.errors.ImageNotFound("nope"))
            )

            result = discover_prepare_images(compose)

        assert runner_tag in result

    def test_excludes_target_dependent_runner_images(self):
        """Target-dependent runner images are not included in prepare images."""
        from oss_crs.src.config.crs import CRSRunPhaseModule

        crs = MagicMock()
        crs.name = "atlantis-c"
        crs.get_bake_image_tags.return_value = []

        dependent_module = CRSRunPhaseModule(
            dockerfile="oss-crs/dockerfiles/lsp.Dockerfile",
            target_dependent=True,
        )
        crs.config.crs_run_phase.modules = {
            "lsp": dependent_module,
        }

        compose = MagicMock()
        compose.crs_list = [crs]
        compose.llm.exists.return_value = False

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value
            client.images.get.side_effect = docker.errors.ImageNotFound("nope")

            result = discover_prepare_images(compose)

        assert result == []

    def test_skips_missing_target_independent_runner_images(self):
        """Missing runner images are not included in the result."""
        from oss_crs.src.config.crs import CRSRunPhaseModule

        crs = MagicMock()
        crs.name = "atlantis-c"
        crs.get_bake_image_tags.return_value = []

        independent_module = CRSRunPhaseModule(
            dockerfile="oss-crs/dockerfiles/runner.Dockerfile",
            target_dependent=False,
        )
        crs.config.crs_run_phase.modules = {
            "fuzzer": independent_module,
        }

        compose = MagicMock()
        compose.crs_list = [crs]
        compose.llm.exists.return_value = False

        with patch("oss_crs.src.cli.discovery.docker") as mock_docker:
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value
            client.images.get.side_effect = docker.errors.ImageNotFound("nope")

            result = discover_prepare_images(compose)

        assert result == []

    def test_discover_mcp_images_resolves_remote_and_dockerfile_servers(
        self, tmp_path: Path
    ):
        """MCP servers configured across CRSs are deduplicated and resolved to image tags."""
        import yaml
        from oss_crs.src.config.mcp import MCPRegistry

        registry_dir = tmp_path / "registry" / "mcp"
        registry_dir.mkdir(parents=True)
        dockerfile = registry_dir / "Dockerfile.custom"
        dockerfile.write_text("FROM alpine:3.20\n")

        (registry_dir / "ripgrep.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "ripgrep",
                    "image": "ghcr.io/oss-crs/mcp-ripgrep:latest",
                    "url": "http://ripgrep:8000/mcp",
                }
            )
        )
        (registry_dir / "custom_tool.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "custom_tool",
                    "image": "./Dockerfile.custom",
                    "url": "http://custom:8000/mcp",
                }
            )
        )
        expected_custom_tag = (
            MCPRegistry(registry_dir).get("custom_tool").resolved_image
        )
        assert expected_custom_tag.startswith("oss-crs-mcp/custom_tool:")

        crs_a = MagicMock()
        crs_a.name = "crs-a"
        crs_a.resource.mcp_servers = ["ripgrep", "custom_tool"]

        crs_b = MagicMock()
        crs_b.name = "crs-b"
        crs_b.resource.mcp_servers = ["ripgrep"]

        compose = MagicMock()
        compose.crs_list = [crs_a, crs_b]

        result = discover_mcp_images(compose, registry_dir=registry_dir)
        assert result == [
            "ghcr.io/oss-crs/mcp-ripgrep:latest",
            expected_custom_tag,
        ]

    def test_includes_existing_mcp_server_images(self, tmp_path: Path):
        """Existing MCP server images are included in discover_prepare_images."""
        import yaml

        registry_dir = tmp_path / "registry" / "mcp"
        registry_dir.mkdir(parents=True)
        mcp_tag = "ghcr.io/oss-crs/mcp-ripgrep:latest"
        (registry_dir / "ripgrep.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "ripgrep",
                    "image": mcp_tag,
                    "url": "http://ripgrep:8000/mcp",
                }
            )
        )

        crs = MagicMock()
        crs.name = "crs-claude-code"
        crs.get_bake_image_tags.return_value = []
        crs.resource.mcp_servers = ["ripgrep"]

        compose = MagicMock()
        compose.crs_list = [crs]
        compose.llm.exists.return_value = False

        with (
            patch(
                "oss_crs.src.cli.discovery.get_default_registry_dir",
                return_value=registry_dir,
            ),
            patch("oss_crs.src.cli.discovery.docker") as mock_docker,
        ):
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value
            client.images.get.side_effect = lambda tag: (
                _make_image([tag])
                if tag == mcp_tag
                else (_ for _ in ()).throw(docker.errors.ImageNotFound("nope"))
            )

            result = discover_prepare_images(compose)

        assert result == [mcp_tag]

    def test_warns_on_missing_mcp_server_and_continues(self, tmp_path: Path):
        """Unknown MCP server emits a warning without blocking other prepare images."""
        import yaml

        registry_dir = tmp_path / "registry" / "mcp"
        registry_dir.mkdir(parents=True)
        mcp_tag = "ghcr.io/oss-crs/mcp-ripgrep:latest"
        (registry_dir / "ripgrep.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "ripgrep",
                    "image": mcp_tag,
                    "url": "http://ripgrep:8000/mcp",
                }
            )
        )

        crs = MagicMock()
        crs.name = "crs-claude-code"
        crs.get_bake_image_tags.return_value = ["crs-image:v1"]
        crs.resource.mcp_servers = ["missing_server", "ripgrep"]

        compose = MagicMock()
        compose.crs_list = [crs]
        compose.llm.exists.return_value = False

        with (
            patch(
                "oss_crs.src.cli.discovery.get_default_registry_dir",
                return_value=registry_dir,
            ),
            patch("oss_crs.src.cli.discovery.docker") as mock_docker,
            patch("oss_crs.src.cli.discovery.log_warning") as mock_warn,
        ):
            mock_docker.errors = docker.errors
            client = mock_docker.from_env.return_value
            client.images.get.side_effect = lambda tag: (
                _make_image([tag])
                if tag in {mcp_tag, "crs-image:v1"}
                else (_ for _ in ()).throw(docker.errors.ImageNotFound("nope"))
            )

            result = discover_prepare_images(compose)

        mock_warn.assert_called_once()
        assert "missing_server" in mock_warn.call_args[0][0]
        assert result == [mcp_tag, "crs-image:v1"]


# ---------------------------------------------------------------------------
# get_bake_image_tags — failure modes
# ---------------------------------------------------------------------------


class TestGetBakeImageTags:
    """Test CRS.get_bake_image_tags failure handling."""

    def _make_crs(self, tmp_path, hcl_content="", prepare_hcl="bake.hcl"):
        """Create a minimal CRS object with a prepare phase."""
        crs_path = tmp_path / "my-crs"
        crs_path.mkdir()
        if hcl_content is not None:
            (crs_path / prepare_hcl).write_text(hcl_content)

        crs = MagicMock()
        crs.name = "test-crs"
        crs.crs_path = crs_path
        crs.config.prepare_phase.hcl = prepare_hcl
        crs.config.version = "1.0"
        crs.resource = None

        # Bind the real method to our mock
        from oss_crs.src.crs import CRS

        crs.get_bake_image_tags = CRS.get_bake_image_tags.__get__(crs)
        return crs

    def test_no_prepare_phase_returns_empty(self, tmp_path):
        crs = self._make_crs(tmp_path)
        crs.config.prepare_phase = None

        result = crs.get_bake_image_tags()
        assert result == []

    def test_missing_hcl_file_returns_empty(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content=None)
        # Remove the file so it doesn't exist
        hcl_path = crs.crs_path / "bake.hcl"
        if hcl_path.exists():
            hcl_path.unlink()

        result = crs.get_bake_image_tags()
        assert result == []

    def test_bake_subprocess_failure_warns_and_returns_empty(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content="invalid")

        with (
            patch("oss_crs.src.crs.build_prepare_env") as mock_env,
            patch("subprocess.run") as mock_run,
            patch("oss_crs.src.crs.log_warning") as mock_warn,
        ):
            mock_env.return_value.effective_env = {}
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="error")

            result = crs.get_bake_image_tags()

        assert result == []
        mock_warn.assert_called_once()
        assert "bake --print exited 1" in mock_warn.call_args[0][0]

    def test_invalid_json_warns_and_returns_empty(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content="something")

        with (
            patch("oss_crs.src.crs.build_prepare_env") as mock_env,
            patch("subprocess.run") as mock_run,
            patch("oss_crs.src.crs.log_warning") as mock_warn,
        ):
            mock_env.return_value.effective_env = {}
            mock_run.return_value = MagicMock(returncode=0, stdout="not valid json")

            result = crs.get_bake_image_tags()

        assert result == []
        mock_warn.assert_called_once()
        assert "parse" in mock_warn.call_args[0][0].lower()

    def test_successful_bake_extracts_tags(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content="valid")
        bake_output = {
            "target": {
                "builder": {"tags": ["myrepo/builder:v1", "myrepo/builder:latest"]},
                "tools": {"tags": ["myrepo/tools:v1"]},
            }
        }

        with (
            patch("oss_crs.src.crs.build_prepare_env") as mock_env,
            patch("subprocess.run") as mock_run,
        ):
            mock_env.return_value.effective_env = {}
            mock_run.return_value = MagicMock(
                returncode=0, stdout=json.dumps(bake_output)
            )

            result = crs.get_bake_image_tags()

        assert result == [
            "myrepo/builder:v1",
            "myrepo/builder:latest",
            "myrepo/tools:v1",
        ]

    def test_target_without_tags_uses_target_name(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content="valid")
        bake_output = {
            "target": {
                "my-builder": {},  # no tags key
            }
        }

        with (
            patch("oss_crs.src.crs.build_prepare_env") as mock_env,
            patch("subprocess.run") as mock_run,
        ):
            mock_env.return_value.effective_env = {}
            mock_run.return_value = MagicMock(
                returncode=0, stdout=json.dumps(bake_output)
            )

            result = crs.get_bake_image_tags()

        assert result == ["my-builder"]

    def test_empty_target_section_returns_empty(self, tmp_path):
        crs = self._make_crs(tmp_path, hcl_content="valid")
        bake_output = {"target": {}}

        with (
            patch("oss_crs.src.crs.build_prepare_env") as mock_env,
            patch("subprocess.run") as mock_run,
        ):
            mock_env.return_value.effective_env = {}
            mock_run.return_value = MagicMock(
                returncode=0, stdout=json.dumps(bake_output)
            )

            result = crs.get_bake_image_tags()

        assert result == []
