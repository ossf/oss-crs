# SPDX-License-Identifier: MIT
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from .ca_certs import resolve_extra_ca_certs, validate_extra_ca_certs
from .config.crs_compose import CRSComposeConfig, CRSComposeEnv, RunEnv
from .config.mcp import prepare_mcp_server_images
from .env_policy import (
    OSS_FUZZ_TARGET_ENV,
    additional_env_value_is_resolved,
    build_target_builder_env,
    unresolved_env_references,
)
from .llm import LLM
from .crs import CRS
from .config.crs import CRSType
from .ui import MultiTaskProgress, TaskResult, EarlyExitConfig
from .target import Target, file_lock
from .templates import renderer
from .utils import (
    TmpDockerCompose,
    normalize_run_id,
    generate_run_id,
    build_snapshot_tag,
    preserved_builder_image_name,
    rm_with_docker,
    log_success,
    log_warning,
    log_dim,
    select,
    multi_select,
)
from .workdir import WorkDir
from . import webui
from .cgroup import (
    check_cgroup_parent_available,
    create_run_cgroups,
    cleanup_cgroup,
)
from .constants import (
    ALPINE_IMAGE,
    OSS_CRS_ALPINE_TAG,
    OSS_CRS_INFRA_SIDECAR_IMAGES,
    OSS_CRS_INTERNAL_LLM_IMAGES,
    OSS_CRS_INTERNAL_LLM_SIDECAR_IMAGES,
    SUBMITTED_ARTIFACT_DIR_NAMES,
)
from .templates.renderer import OSS_CRS_ROOT_PATH
from .libcrs_nix import build_deps_image

import docker
import docker.errors
import requests.exceptions


@dataclass(frozen=True)
class ArtifactInputSpec:
    """CLI/run policy for generic exchange artifact inputs."""

    name: str
    dest_dir_name: str
    flag: str
    dir_flag: str | None = None
    allow_file: bool = True
    allow_dir: bool = True
    recursive_dir: bool = True


RUN_ARTIFACT_INPUT_SPECS: tuple[ArtifactInputSpec, ...] = (
    ArtifactInputSpec("pov", "povs", "pov", "pov-dir", recursive_dir=False),
    ArtifactInputSpec(
        "seed",
        "seeds",
        "seed",
        "seed-dir",
        allow_file=False,
        recursive_dir=False,
    ),
    ArtifactInputSpec(
        "bug-candidate", "bug-candidates", "bug-candidate", "bug-candidate-dir"
    ),
    ArtifactInputSpec("report", "reports", "report", "report-dir"),
    ArtifactInputSpec("patch", "patches", "patch", "patch-dir"),
)


RUN_ARTIFACT_INPUT_SPECS_BY_NAME: dict[str, ArtifactInputSpec] = {
    spec.name: spec for spec in RUN_ARTIFACT_INPUT_SPECS
}

FORWARD_ARTIFACT_DIRS: tuple[str, ...] = tuple(
    spec.dest_dir_name for spec in RUN_ARTIFACT_INPUT_SPECS
)
PROCESSED_FORWARD_ARTIFACT_DIRS = {"povs", "seeds"}


def count_forwardable_files(path: Path | None) -> int:
    """Count artifacts in an exchange subdirectory.

    Recursive, because host-provided inputs (``--bug-candidate-dir`` and
    friends) keep their nesting when copied into the exchange. Shares
    ``WorkDir.count_data_files`` so these counts agree with the ones the
    archive/WebUI report for the same directory.
    """
    if path is None:
        return 0
    return WorkDir.count_data_files(path, recursive=True)


@dataclass(frozen=True)
class ArtifactInput:
    """Resolved host paths for one exchange artifact input type."""

    file: Path | None = None
    directory: Path | None = None

    @property
    def provided(self) -> bool:
        return self.file is not None or self.directory is not None


ArtifactInputs = dict[str, ArtifactInput]


@dataclass(frozen=True)
class ForwardArtifactSource:
    """Resolved source run target/harness whose artifacts can be forwarded."""

    requested_run_id: str
    run_id: str
    sanitizer: str
    compose_hash: str
    run_dir: Path
    target_key: str
    harness: str
    exchange_dir: Path | None = None
    processed_exchange_dir: Path | None = None

    def source_dir_for(self, artifact_dir: str) -> Path | None:
        if (
            artifact_dir in PROCESSED_FORWARD_ARTIFACT_DIRS
            and self.processed_exchange_dir is not None
            and count_forwardable_files(self.processed_exchange_dir / artifact_dir)
        ):
            return self.processed_exchange_dir / artifact_dir
        if (
            self.exchange_dir is not None
            and (self.exchange_dir / artifact_dir).is_dir()
        ):
            return self.exchange_dir / artifact_dir
        return None


ForwardArtifactSources = list[ForwardArtifactSource]


def _lifecycle_needed(crs_list) -> bool:
    """Whether the lifecycle sidecar will ever be started for this config.

    Mirrors the run-compose template gate for ``oss-crs-lifecycle``: it is only
    injected when there is a bug-fix ensemble *and* at least one non-ensemble
    bug-fixing CRS with a run-phase module to watch (``exchange_dir`` in the
    template is always truthy, so it drops out). All inputs come from static CRS
    config, so this is fully determinable at prepare time -- letting prepare skip
    building lifecycle for configs that can never use it.
    """
    has_bug_fix_ensemble = any(crs.config.is_bug_fixing_ensemble for crs in crs_list)
    if not has_bug_fix_ensemble:
        return False
    return any(
        crs.config.is_bug_fixing
        and not crs.config.is_bug_fixing_ensemble
        and any(
            module.dockerfile for module in crs.config.crs_run_phase.modules.values()
        )
        for crs in crs_list
    )


# Hidden, so artifact counting and early exit skip it; kept in the run
# directory, outside every container mount, so no CRS sees or removes it.
RUN_START_SENTINEL = ".run-window-start"


@dataclass
class RunWindow:
    """Wall-clock bounds of the window in which the CRS containers ran.

    Only the "Run CRSs!" step is timed, so build/setup and teardown don't skew
    comparisons between CRSs. The window ends when the containers exit on
    their own or when the deadline, early exit or Ctrl-C asks them to stop,
    so the graceful shutdown that follows is not counted. Both ends stay None
    when the run fails before the containers start.

    ``sentinel`` is a file created when the window opens, on the same
    filesystem as SUBMIT_DIR. Its ctime is stamped by the same clock as the
    artifacts' ctimes, so first-artifact times stay right when that clock is
    not the host's (an NFS server, a Docker Desktop VM).
    """

    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    sentinel: Optional[Path] = None

    def open(self) -> None:
        """Stamp the start of the window and (re)create the sentinel."""
        if self.sentinel is not None:
            try:
                self.sentinel.parent.mkdir(parents=True, exist_ok=True)
                # Recreate rather than touch, so a reused run id gets a
                # fresh ctime on every filesystem.
                self.sentinel.unlink(missing_ok=True)
                self.sentinel.touch()
            except OSError as exc:
                log_dim(f"Note: Could not create run start marker: {exc}")
        self.started_at = datetime.now(timezone.utc)

    def close(self, stop_requested_at: Optional[float] = None) -> None:
        """Stamp the end of the window: the stop request if there was one."""
        if stop_requested_at is not None:
            self.finished_at = datetime.fromtimestamp(stop_requested_at, timezone.utc)
        else:
            self.finished_at = datetime.now(timezone.utc)

    def reference_timestamp(self) -> Optional[float]:
        """Start of the window on the clock that stamps SUBMIT_DIR files.

        The sentinel's ctime when it can be read, else the host's start time.
        """
        if self.started_at is None:
            return None
        host_start = self.started_at.timestamp()
        if self.sentinel is None:
            return host_start
        try:
            fs_start = self.sentinel.stat().st_ctime
        except OSError:
            return host_start
        skew = fs_start - host_start
        if abs(skew) > 1.0:
            log_dim(
                f"Note: The filesystem clock under the run directory differs "
                f"from this host's by {skew:+.1f}s; first-artifact times use "
                f"the filesystem clock."
            )
        return fs_start


def run_outcome(ret: TaskResult) -> str:
    """Classify a finished run as success, early_exit, timeout, interrupted or error."""
    if ret.success:
        return "early_exit" if ret.interrupt_reason == "early_exit" else "success"
    if ret.interrupt_reason == "user":
        return "interrupted"
    if ret.interrupted:
        return "timeout"
    return "error"


def _run_info(window: Optional[RunWindow], outcome: Optional[str]) -> dict:
    started = window.started_at if window else None
    finished = window.finished_at if window else None
    duration = None
    if started is not None and finished is not None:
        duration = round((finished - started).total_seconds(), 1)
    return {
        "started_at": started.isoformat(timespec="milliseconds") if started else None,
        "finished_at": (
            finished.isoformat(timespec="milliseconds") if finished else None
        ),
        "duration_seconds": duration,
        "outcome": outcome,
    }


class CRSCompose:
    @classmethod
    def from_yaml_file(
        cls,
        compose_file: Path,
        work_dir: Path,
        skip_crs_init: bool = False,
        offline: bool = False,
        extra_ca_certs: Optional[Path] = None,
    ) -> "CRSCompose":
        config = CRSComposeConfig.from_yaml_file(compose_file)
        return cls(
            config,
            work_dir,
            skip_crs_init=skip_crs_init,
            offline=offline,
            extra_ca_certs=extra_ca_certs,
        )

    def __init__(
        self,
        config: CRSComposeConfig,
        work_dir: Path,
        skip_crs_init: bool = False,
        offline: bool = False,
        extra_ca_certs: Optional[Path] = None,
    ):
        hash = config.md5_hash()
        self.config = config
        self.extra_ca_certs = resolve_extra_ca_certs(
            extra_ca_certs, config.extra_ca_certs
        )
        self.llm = LLM(self.config.llm_config, self.extra_ca_certs)
        self.work_dir = WorkDir(work_dir / f"crs_compose/{hash}")
        self.crs_compose_env = CRSComposeEnv(self.config.run_env)
        self.offline = offline
        self.crs_list = [
            CRS.from_crs_compose_entry(
                name,
                crs_cfg,
                self.work_dir,
                self.crs_compose_env,
                skip_init=skip_crs_init,
                offline=offline,
            )
            for name, crs_cfg in self.config.crs_entries.items()
        ]
        self.deadline: Optional[float] = None

    def _validate_source_only_run(self) -> TaskResult:
        non_auditing = [crs.name for crs in self.crs_list if not crs.config.is_auditing]
        if non_auditing:
            return TaskResult(
                success=False,
                error=(
                    "Source-only runs (without --target-harness) require all "
                    "CRSs to be of type 'auditing'. Incompatible CRSs: "
                    + ", ".join(sorted(non_auditing))
                ),
            )
        incompatible = [
            crs.name
            for crs in self.crs_list
            if any(
                module.target_dependent
                for module in crs.config.crs_run_phase.modules.values()
            )
        ]
        if incompatible:
            return TaskResult(
                success=False,
                error=(
                    "Runs without --target-harness require target-independent CRS "
                    "modules. Set target_dependent: false for all run modules and run "
                    "`oss-crs prepare` first. Incompatible CRSs: "
                    + ", ".join(sorted(incompatible))
                ),
            )
        return TaskResult(success=True)

    def is_source_only_run(self, target: Target) -> bool:
        """Return whether a no-harness run should skip target builds."""
        return target.source_only

    def _resolve_target_build_options(
        self,
        target: Target,
        *,
        sanitizer: str | None = None,
    ) -> tuple[str, str, str] | None:
        target_env = target.get_target_env()
        if sanitizer is not None:
            return (
                sanitizer,
                target_env.get("engine", Target.DEFAULT_ENGINE),
                target_env.get("architecture", Target.DEFAULT_ARCHITECTURE),
            )
        compose_sanitizers: set[str] = set()
        for crs in self.crs_list:
            if crs.resource and crs.resource.additional_env:
                v = crs.resource.additional_env.get("SANITIZER")
                if v:
                    compose_sanitizers.add(str(v))
        if len(compose_sanitizers) > 1:
            print(
                "Error: conflicting SANITIZER values in compose additional_env: "
                + ", ".join(sorted(compose_sanitizers))
            )
            return None
        compose_sanitizer = next(iter(compose_sanitizers), None)
        return (
            compose_sanitizer or target_env.get("sanitizer", Target.DEFAULT_SANITIZER),
            target_env.get("engine", Target.DEFAULT_ENGINE),
            target_env.get("architecture", Target.DEFAULT_ARCHITECTURE),
        )

    def resolve_effective_sanitizer(
        self, target: Target, sanitizer: str | None = None
    ) -> str | None:
        resolved = self._resolve_target_build_options(target, sanitizer=sanitizer)
        if resolved is None:
            return None
        return resolved[0]

    def set_deadline(self, deadline: float) -> None:
        self.deadline = deadline

    def get_latest_build_id(
        self,
        target: Target,
        sanitizer: str,
    ) -> str | None:
        """Find the latest build-id (by unix timestamp) for the given target and sanitizer."""
        latest_build_id = None
        latest_score = float("-inf")

        for entry in self.work_dir.iter_builds(sanitizer=sanitizer):
            # Check if any CRS has build output for this target
            for crs in self.crs_list:
                build_out_dir = self.work_dir.get_build_output_dir(
                    crs.name, target, entry.build_id, sanitizer, create=False
                )
                if build_out_dir.exists():
                    # Prefer embedded unix timestamp; fall back to directory mtime.
                    match = re.search(r"\d{10}", entry.build_id)
                    if match:
                        score = float(int(match.group()))
                    else:
                        score = entry.path.stat().st_mtime
                    if score > latest_score:
                        latest_score = score
                        latest_build_id = entry.build_id
                    break  # Found at least one CRS with this build, no need to check others
        return latest_build_id

    def _get_build_metadata_path(
        self, target: Target, build_id: str, sanitizer: str, create_parent: bool = True
    ) -> Path:
        return self.work_dir.get_build_metadata_file(
            target, build_id, sanitizer, create_parent=create_parent
        )

    def _write_build_metadata(
        self,
        target: Target,
        build_id: str,
        sanitizer: str,
        diff_sha256: Optional[str],
        bug_candidate_sha256: Optional[str],
        input_sha256: Optional[str],
    ) -> None:
        metadata_path = self._get_build_metadata_path(
            target, build_id, sanitizer, create_parent=True
        )
        metadata = {
            "build_id": build_id,
            "sanitizer": sanitizer,
            "diff_sha256": diff_sha256,
            "bug_candidate_sha256": bug_candidate_sha256,
            "input_sha256": input_sha256,
        }
        metadata_path.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")

    def _snapshot_one(
        self,
        client: "docker.DockerClient",
        base_image: str,
        tag: str,
        build_id: str,
        committed_tags: "list[str]",
        content_key: str,
        command: "list[str] | None" = None,
        timeout: int = 1800,
        extra_env: "dict[str, str] | None" = None,
        volumes: "dict | None" = None,
    ) -> bool:
        """Run a container from base_image and commit as snapshot on success.

        Uses content-hash deduplication keyed on the target repo state (not
        the Docker image ID, which changes on every rebuild). If a snapshot
        for the same content_key already exists, it is reused without
        recompiling.

        Args:
            client: Docker SDK client.
            base_image: Image to run.
            tag: Snapshot tag (without repository prefix).
            build_id: Build ID for container env.
            committed_tags: List to append full tag on success (for cleanup tracking).
            content_key: Deterministic hash for dedup (e.g. from target repo hash + sanitizer).
            command: Override command. If None, uses image CMD.
            timeout: Max wait seconds.

        Returns:
            True if snapshot committed, False on failure.
        """
        full_tag = f"oss-crs-snapshot:{tag}"
        content_tag = f"oss-crs-snapshot:content-{content_key}"

        # File lock keyed on the content hash — serializes concurrent snapshot
        # creation for the same content across processes.
        lock_dir = Path("/tmp/oss-crs-snapshot-locks")
        lock_path = lock_dir / f"snapshot-{content_key}.lock"

        with file_lock(lock_path, shared_permissions=True):
            # Re-check after acquiring lock — another process may have built it.
            try:
                img = client.images.get(content_tag)
                img.tag("oss-crs-snapshot", tag=tag)
                committed_tags.append(full_tag)
                return True
            except docker.errors.ImageNotFound:
                pass

            # Inline CMD extraction (same logic as docker_ops.get_image_cmd):
            if command is None:
                try:
                    img = client.images.get(base_image)
                    cmd = img.attrs.get("Config", {}).get("Cmd")
                    command = cmd if cmd else ["compile"]
                except docker.errors.ImageNotFound:
                    command = ["compile"]

            container = None
            try:
                env = {"OSS_CRS_BUILD_ID": build_id}
                if extra_env:
                    env.update(extra_env)
                container = client.containers.create(
                    base_image,
                    command=command,
                    environment=env,
                    volumes=volumes or {},
                    detach=True,
                )
                container.start()

                try:
                    result = container.wait(timeout=timeout)
                except requests.exceptions.ReadTimeout:
                    try:
                        container.kill()
                    except Exception:
                        pass
                    return False

                exit_code = result["StatusCode"]
                if exit_code == 0:
                    container.commit(repository="oss-crs-snapshot", tag=tag)
                    committed_tags.append(full_tag)
                    # Also tag with the content hash for future dedup
                    try:
                        img = client.images.get(full_tag)
                        img.tag("oss-crs-snapshot", tag=f"content-{content_key}")
                    except docker.errors.ImageNotFound:
                        pass
                    return True
                return False
            finally:
                if container is not None:
                    try:
                        container.remove(force=True)
                    except docker.errors.NotFound:
                        pass

    def _create_incremental_snapshots(
        self, target_base_image: str, build_id: str, target: "Target", sanitizer: str
    ) -> bool:
        """Create snapshot images for all builders and the project image.

        Implements D-03/D-04/D-05/D-06: Docker SDK snapshots with all-or-nothing cleanup.
        Called from build_target() when incremental_build=True.

        Builder snapshots use preserved builder images (created by __build_target_one)
        which carry the correct CMD and installed scripts from each builder Dockerfile.

        Args:
            target_base_image: The target's base Docker image (used for test snapshot).
            build_id: The build ID for snapshot tagging.
            target: Target object for env vars.
            sanitizer: Resolved sanitizer string.

        Returns:
            True if all snapshots committed successfully, False otherwise (with cleanup).
        """
        client = docker.from_env(timeout=3600)
        committed_tags: list[str] = []
        target_env = target.get_target_env()
        oss_fuzz_env = {k: target_env[v] for k, v in OSS_FUZZ_TARGET_ENV.items()}
        oss_fuzz_env["SANITIZER"] = sanitizer
        # Forward additional target_env keys (e.g. rts_on, rts_tool) generically
        _STANDARD_TARGET_KEYS = set(OSS_FUZZ_TARGET_ENV.values()) | {
            "sanitizer",
            "harness",
            "name",
            "repo_path",
        }
        for key, val in target_env.items():
            if key not in _STANDARD_TARGET_KEYS and val:
                oss_fuzz_env[key.upper()] = val
        # Merge CRS additional_env (e.g. RTS_ON, RTS_TOOL) so the test
        # snapshot also runs with RTS enabled and preserves .ekstazi data.
        for crs in self.crs_list:
            if crs.resource and crs.resource.additional_env:
                for key, val in crs.resource.additional_env.items():
                    upper_key = key.upper()
                    if upper_key not in _STANDARD_TARGET_KEYS and val:
                        oss_fuzz_env[upper_key] = str(val)

        # Resolve run_tests.sh path from infra root
        run_tests_script = str(
            renderer.OSS_CRS_ROOT_PATH
            / "oss-crs-infra"
            / "builder-sidecar"
            / "run_tests.sh"
        )

        # Content key is derived from the target image name (includes repo hash),
        # so it's deterministic across rebuilds of the same source state.
        # target_base_image is "{name}:{repo_hash}" — stable across runs.
        base_content_key = hashlib.sha256(target_base_image.encode()).hexdigest()[:16]

        try:
            # D-04: Snapshot each builder using its preserved builder image
            for crs in self.crs_list:
                if (
                    not crs.config.target_build_phase
                    or not crs.config.target_build_phase.builds
                ):
                    continue
                for build_config in crs.config.target_build_phase.builds:
                    tag = f"build-{crs.name}-{build_config.name}-{build_id}"
                    builder_image = preserved_builder_image_name(
                        crs.name,
                        build_config.name,
                        build_id,
                    )
                    # Per-builder content key includes builder name + sanitizer
                    builder_content_key = hashlib.sha256(
                        f"{base_content_key}:{crs.name}:{build_config.name}:{sanitizer}".encode()
                    ).hexdigest()[:16]
                    # Compute the full env the builder needs (same as compose run)
                    env_plan = build_target_builder_env(
                        target_env=target_env,
                        run_env_type=crs.crs_compose_env.get_env()["type"]
                        if crs.crs_compose_env
                        else "local",
                        build_id=build_id,
                        crs_additional_env=crs.resource.additional_env
                        if crs.resource
                        else None,
                        build_additional_env=build_config.additional_env,
                        harness=target_env.get("harness"),
                        scope=f"{crs.name}:snapshot:{build_config.name}",
                    )
                    if not self._snapshot_one(
                        client,
                        builder_image,
                        tag,
                        build_id,
                        committed_tags,
                        content_key=builder_content_key,
                        extra_env=env_plan.effective_env,
                    ):
                        raise RuntimeError(
                            f"Builder snapshot failed: {build_config.name}"
                        )

            # D-05: Snapshot project image via run_tests.sh (optional)
            test_tag = f"test-{build_id}"
            # Include RTS env in content key so RTS-enabled snapshots are
            # not confused with non-RTS snapshots during dedup.
            rts_key = oss_fuzz_env.get("RTS_ON", "") + oss_fuzz_env.get("RTS_TOOL", "")
            test_content_key = hashlib.sha256(
                f"{base_content_key}:test:{sanitizer}:{rts_key}".encode()
            ).hexdigest()[:16]
            test_env = {
                **oss_fuzz_env,
                "OSS_CRS_PROJ_PATH": "/OSS_CRS_PROJ_PATH",
            }
            test_ok = self._snapshot_one(
                client,
                target_base_image,
                test_tag,
                build_id,
                committed_tags,
                content_key=test_content_key,
                command=["bash", "/usr/local/bin/run_tests.sh"],
                extra_env=test_env,
                volumes={
                    run_tests_script: {
                        "bind": "/usr/local/bin/run_tests.sh",
                        "mode": "ro",
                    }
                },
            )
            if not test_ok:
                print("Warning: test snapshot failed or not available, skipping")

            return True

        except Exception as e:
            # D-06: All-or-nothing cleanup
            print(f"Snapshot creation failed: {e}")
            print(f"Cleaning up {len(committed_tags)} committed snapshot(s)...")
            for full_tag in committed_tags:
                try:
                    client.images.remove(full_tag, force=True)
                except docker.errors.ImageNotFound:
                    pass
            return False

    def _cleanup_preserved_builders(self, build_id: str) -> None:
        """Remove preserved builder images created for snapshot generation.

        Called after _create_incremental_snapshots (success or failure) and on
        build failure to clean up temporary builder image copies.
        """
        client = docker.from_env()
        for crs in self.crs_list:
            if (
                not crs.config.target_build_phase
                or not crs.config.target_build_phase.builds
            ):
                continue
            for build_config in crs.config.target_build_phase.builds:
                image_name = preserved_builder_image_name(
                    crs.name,
                    build_config.name,
                    build_id,
                )
                try:
                    client.images.remove(image_name, force=True)
                except docker.errors.ImageNotFound:
                    pass

    def _check_snapshots_exist(self, build_id: str) -> "str | None":
        """Check that all required snapshot images exist for incremental run.

        Implements SNAP-05/D-09: pre-run validation with clear error message.

        Args:
            build_id: The build ID whose snapshots to check.

        Returns:
            Error message string if any snapshot is missing, None if all exist.
        """
        client = docker.from_env()

        # Check builder snapshots
        for crs in self.crs_list:
            if (
                not crs.config.target_build_phase
                or not crs.config.target_build_phase.builds
            ):
                continue
            for build_config in crs.config.target_build_phase.builds:
                tag = build_snapshot_tag(crs.name, build_config.name, build_id)
                try:
                    client.images.get(tag)
                except docker.errors.ImageNotFound:
                    return (
                        f"Snapshot not found for build_id '{build_id}' "
                        f"(missing: {tag}). "
                        f"Run `oss-crs build-target --incremental-build` first."
                    )

        # Test snapshot is optional — not all projects have test.sh
        test_tag = f"oss-crs-snapshot:test-{build_id}"
        try:
            client.images.get(test_tag)
        except docker.errors.ImageNotFound:
            pass  # test snapshot is optional

        return None

    @staticmethod
    def _hash_file(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()

    def _hash_bug_candidate_input(
        self,
        bug_candidate: Optional[Path],
        bug_candidate_dir: Optional[Path],
    ) -> Optional[str]:
        if bug_candidate is not None:
            return self._hash_file(bug_candidate)
        if bug_candidate_dir is not None:
            hasher = hashlib.sha256()
            for root, dirs, files in os.walk(bug_candidate_dir):
                dirs.sort()
                for name in sorted(files):
                    f = Path(root) / name
                    rel = f.relative_to(bug_candidate_dir).as_posix()
                    file_hash = self._hash_file(f)
                    hasher.update(rel.encode())
                    hasher.update(b"\0")
                    hasher.update(file_hash.encode())
                    hasher.update(b"\n")
            return hasher.hexdigest()
        return None

    @staticmethod
    def _hash_directed_inputs(
        diff_sha256: Optional[str], bug_candidate_sha256: Optional[str]
    ) -> Optional[str]:
        if diff_sha256 is None and bug_candidate_sha256 is None:
            return None
        payload = (
            f"diff_sha256={diff_sha256 or ''}\n"
            f"bug_candidate_sha256={bug_candidate_sha256 or ''}\n"
        ).encode()
        return hashlib.sha256(payload).hexdigest()

    def _read_build_metadata(
        self, target: Target, build_id: str, sanitizer: str
    ) -> Optional[dict]:
        metadata_path = self._get_build_metadata_path(
            target, build_id, sanitizer, create_parent=False
        )
        if not metadata_path.is_file():
            return None
        try:
            content = json.loads(metadata_path.read_text())
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(content, dict):
            return None
        return content

    def _prepare_build_fetch_dir(
        self,
        target: Target,
        build_id: str,
        sanitizer: str,
        diff: Optional[Path],
        bug_candidate: Optional[Path],
        bug_candidate_dir: Optional[Path],
    ) -> Optional[Path]:
        if diff is None and bug_candidate is None and bug_candidate_dir is None:
            return None
        build_fetch_dir = self.work_dir.get_build_fetch_dir(
            target, build_id, sanitizer, create=False
        )
        if build_fetch_dir.exists():
            rm_with_docker(build_fetch_dir)
        build_fetch_dir.mkdir(parents=True, exist_ok=True)
        if diff is not None:
            diff_subdir = build_fetch_dir / "diffs"
            diff_subdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(diff, diff_subdir / "ref.diff")
        if bug_candidate is not None:
            bc_subdir = build_fetch_dir / "bug-candidates"
            bc_subdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bug_candidate, bc_subdir / bug_candidate.name)
        if bug_candidate_dir is not None:
            bc_subdir = build_fetch_dir / "bug-candidates"
            bc_subdir.mkdir(parents=True, exist_ok=True)
            for f in bug_candidate_dir.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(bug_candidate_dir)
                    dst = bc_subdir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, dst)
        return build_fetch_dir

    def __prepare_oss_crs_infra(
        self, publish: bool = False, docker_registry: Optional[str] = None
    ) -> "TaskResult":
        result = self.__build_infra_sidecar_images(self.__needed_infra_sidecar_images())
        if not result.success:
            return result
        # The alpine cleanup image is used by run teardown and `oss-crs clean`
        # regardless of LLM mode, so pull it unconditionally here (before the
        # internal-mode gate) so offline teardown/clean find it locally.
        result = self.__pull_cleanup_image()
        if not result.success:
            return result

        result = self.__build_oss_crs_deps()
        if not result.success:
            return result
        # The internal LiteLLM stack (litellm-key-gen sidecar + the pinned
        # LiteLLM/Postgres images) only runs in internal-LLM mode. Prepare it
        # here, gated on that mode, so the run phase (and especially offline
        # runs) finds these images locally instead of building/pulling per run.
        if self.llm.exists() and self.llm.mode == "internal":
            result = self.__build_infra_sidecar_images(
                OSS_CRS_INTERNAL_LLM_SIDECAR_IMAGES
            )
            if not result.success:
                return result
            return self.__pull_internal_llm_images()
        return result

    def __needed_infra_sidecar_images(self) -> dict:
        """The base infra sidecar images this config can actually use.

        exchange and the builder/runner sidecars are unconditionally injected
        into every run, so they are always built. lifecycle is conditional on
        the (config-derivable) bug-fix-ensemble topology, so it is dropped when
        ``_lifecycle_needed`` says no run will ever start it.
        """

        images = dict(OSS_CRS_INFRA_SIDECAR_IMAGES)
        if "lifecycle" in images and not _lifecycle_needed(self.crs_list):
            del images["lifecycle"]
        return images

    def __pull_cleanup_image(self) -> "TaskResult":
        """Pull the pinned alpine cleanup image once, at prepare time.

        ``rm_with_docker`` and the ``oss-crs clean`` size fallback shell out to
        ``docker run --rm ... oss-crs-alpine ...`` to delete/measure root-owned
        files during run teardown and clean. Those run regardless of LLM mode, so
        this is pulled unconditionally. The pinned digest is tagged with
        ``OSS_CRS_ALPINE_TAG`` so offline teardown/clean resolve it locally
        instead of pulling per invocation.
        """

        result = subprocess.run(
            ["docker", "pull", ALPINE_IMAGE],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return TaskResult(
                success=False,
                error=(
                    f"Failed to pull cleanup image '{ALPINE_IMAGE}':\n{result.stderr}"
                ),
            )
        tag_result = subprocess.run(
            ["docker", "tag", ALPINE_IMAGE, OSS_CRS_ALPINE_TAG],
            capture_output=True,
            text=True,
        )
        if tag_result.returncode != 0:
            return TaskResult(
                success=False,
                error=(
                    f"Failed to tag cleanup image '{ALPINE_IMAGE}' as "
                    f"'{OSS_CRS_ALPINE_TAG}':\n{tag_result.stderr}"
                ),
            )
        return TaskResult(success=True)

    def __pull_internal_llm_images(self) -> "TaskResult":
        """Pull the pinned internal LiteLLM/Postgres images once, at prepare time.

        These sidecars only run when the LLM stack is in ``internal`` mode, so
        pulling is gated on that mode. The images are referenced by immutable
        digests, so a single pull serves every CRS module and target. Each
        pulled image is then tagged with a stable, infra-owned local tag: the
        tag is additive (the image keeps its RepoDigest, so the digest
        references in the run template still resolve), but it makes the image
        visible in ``docker images`` and gives it a usable, stable handle.
        """
        for image, local_tag in OSS_CRS_INTERNAL_LLM_IMAGES.items():
            result = subprocess.run(
                ["docker", "pull", image],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                return TaskResult(
                    success=False,
                    error=(
                        f"Failed to pull internal LLM image '{image}':\n{result.stderr}"
                    ),
                )
            tag_result = subprocess.run(
                ["docker", "tag", image, local_tag],
                capture_output=True,
                text=True,
            )
            if tag_result.returncode != 0:
                return TaskResult(
                    success=False,
                    error=(
                        f"Failed to tag internal LLM image '{image}' "
                        f"as '{local_tag}':\n{tag_result.stderr}"
                    ),
                )
        return TaskResult(success=True)

    def __build_infra_sidecar_images(
        self, images: Optional[dict] = None
    ) -> "TaskResult":
        """Build shared infra sidecar images once, with stable tags.

        The exchange, lifecycle and builder/runner sidecars (the default
        ``images`` registry) are built from fixed oss-crs-infra contexts and
        take no target/CRS build args, so a single image serves every CRS module
        and every target. Building them here (at prepare time) with
        run-independent tags lets the run phase reuse them instead of rebuilding
        per run; offline runs rely on them already existing locally. The same
        machinery builds the internal-LLM-only sidecars when an explicit
        ``images`` registry is passed.
        """
        if images is None:
            images = OSS_CRS_INFRA_SIDECAR_IMAGES

        infra_root = OSS_CRS_ROOT_PATH / "oss-crs-infra"
        for subdir, tag in images.items():
            context = infra_root / subdir
            result = subprocess.run(
                ["docker", "build", "-t", tag, str(context)],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                return TaskResult(
                    success=False,
                    error=(
                        f"Failed to build infra sidecar image '{tag}' "
                        f"from {context}:\n{result.stderr}"
                    ),
                )

        return TaskResult(success=True)

    def __build_oss_crs_deps(self) -> "TaskResult":
        """Build the oss-crs-deps Docker image (libCRS + rsync via Nix).

        This is a framework-level prepare step that runs once during prepare.
        The image is built with ``docker build`` (Nix runs inside the build
        stage) and tagged ``oss-crs-deps:latest``. CRS builder Dockerfiles can
        then use ``COPY --from=oss-crs-deps`` to get libCRS and rsync without
        any network access at build time.
        """
        libcrs_dir = renderer.LIBCRS_PATH
        success, detail = build_deps_image(libcrs_dir)

        error = ""
        if not success:
            error = f"Failed to build oss-crs-deps image: {detail}"

        return TaskResult(success=success, error=error)

    def prepare(self, publish: bool = False, no_pull: bool = False) -> bool:
        # Collect task names (infra + all CRS)
        tasks = [
            (
                "oss-crs-infra",
                lambda progress: self.__prepare_oss_crs_infra(
                    publish=publish, docker_registry=self.config.docker_registry
                ),
            ),
            (
                "mcp-servers",
                lambda progress: self.__prepare_mcp_servers(no_pull=no_pull),
            ),
        ]
        for crs in self.crs_list:
            tasks.append(
                (
                    crs.name,
                    lambda progress, crs=crs: crs.prepare(
                        publish=publish,
                        docker_registry=self.config.docker_registry,
                        multi_task_progress=progress,
                        no_pull=no_pull,
                    ),
                )
            )

        with MultiTaskProgress(
            tasks=tasks,
            title="CRS Compose Prepare",
        ) as progress:
            return progress.run_added_tasks().success

        return True

    def __prepare_mcp_servers(self, no_pull: bool = False) -> "TaskResult":
        """Build or pull this compose's per-CRS MCP server images once.

        Collects the union of every CRS entry's ``mcp_servers`` (each CRS
        owns its instances; shared images are built once). Local-source
        servers are rebuilt every prepare (Docker layer caching keeps
        no-change rebuilds cheap) so a stale ``latest`` tag can never
        linger into a run; remote-only images are pulled when missing.
        """
        names: list[str] = []
        for crs in self.crs_list:
            for name in getattr(crs.resource, "mcp_servers", None) or []:
                if name not in names:
                    names.append(name)
        try:
            error = prepare_mcp_server_images(
                names or None,
                no_pull=no_pull,
            )
        except ValueError as e:
            return TaskResult(success=False, error=str(e))
        if error is not None:
            return TaskResult(success=False, error=error)
        return TaskResult(success=True)

    def build_target(
        self,
        target: Target,
        build_id: str | None = None,
        sanitizer: str | None = None,
        bug_candidate: Optional[Path] = None,
        bug_candidate_dir: Optional[Path] = None,
        diff: Optional[Path] = None,
        incremental_build: bool = False,
        coverage: bool = False,
    ) -> bool:
        resolved_options = self._resolve_target_build_options(
            target,
            sanitizer=sanitizer,
        )
        if resolved_options is None:
            return False
        sanitizer, _, _ = resolved_options

        # Normalize build_id at library boundary; generate timestamp-based ID if not provided
        build_id = normalize_run_id(build_id) if build_id else generate_run_id()

        target_base_image = target.build_docker_image()
        if target_base_image is None:
            return False

        # Resolve target source path: user-provided repo or extracted WORKDIR
        if target._has_repo:
            resolved_source_path = target.repo_path.resolve()
        else:
            source_dir = self.work_dir.get_target_source_dir(
                target, build_id, sanitizer
            )
            if not target.extract_workdir_to_host(source_dir, target_base_image):
                return False
            resolved_source_path = source_dir

        tasks = []

        if bug_candidate is not None and bug_candidate_dir is not None:
            print(
                "Error: --bug-candidate and --bug-candidate-dir are mutually exclusive."
            )
            return False
        if bug_candidate is not None and not bug_candidate.exists():
            print(f"Error: --bug-candidate path does not exist: {bug_candidate}")
            return False
        if bug_candidate is not None and not bug_candidate.is_file():
            print(
                "Error: --bug-candidate must be a file. "
                "Use --bug-candidate-dir for directories."
            )
            return False
        if bug_candidate_dir is not None and not bug_candidate_dir.exists():
            print(
                f"Error: --bug-candidate-dir path does not exist: {bug_candidate_dir}"
            )
            return False
        if bug_candidate_dir is not None and not bug_candidate_dir.is_dir():
            print("Error: --bug-candidate-dir must be a directory.")
            return False

        diff_sha256: Optional[str] = None
        bug_candidate_sha256 = self._hash_bug_candidate_input(
            bug_candidate, bug_candidate_dir
        )
        if diff is not None:
            if not diff.is_file():
                print(f"Error: Diff file does not exist: {diff}")
                return False
            diff_sha256 = hashlib.sha256(diff.read_bytes()).hexdigest()
        input_sha256 = self._hash_directed_inputs(diff_sha256, bug_candidate_sha256)
        input_hash = input_sha256[:12] if input_sha256 else None

        build_fetch_dir = self._prepare_build_fetch_dir(
            target=target,
            build_id=build_id,
            sanitizer=sanitizer,
            diff=diff,
            bug_candidate=bug_candidate,
            bug_candidate_dir=bug_candidate_dir,
        )

        for crs in self.crs_list:
            tasks.append(
                (
                    crs.name,
                    lambda progress, crs=crs: crs.build_target(
                        target,
                        target_base_image,
                        progress,
                        build_id,
                        sanitizer,
                        build_fetch_dir=build_fetch_dir,
                        diff_path=diff,
                        bug_candidate_dir=bug_candidate
                        if bug_candidate
                        else bug_candidate_dir,
                        input_hash=input_hash,
                        target_source_path=resolved_source_path,
                    ),
                )
            )

        # NOTE: the coverage build is intentionally NOT added to `tasks` — it is
        # best-effort and runs after the critical builds (below), so its failure
        # can never fail build_target.

        with MultiTaskProgress(
            tasks=tasks,
            title="CRS Compose Build Target",
        ) as progress:
            ret = progress.run_added_tasks()
            if ret.success and incremental_build:
                try:
                    if not self._create_incremental_snapshots(
                        target_base_image, build_id, target, sanitizer
                    ):
                        return False
                finally:
                    # Incremental: sidecar uses snapshots, so preserved builders can go
                    self._cleanup_preserved_builders(build_id)
            elif not ret.success:
                # Build failed: clean up any preserved builders from successful sub-builds
                self._cleanup_preserved_builders(build_id)
            # Non-incremental success: preserved builders persist for sidecar BASE_IMAGE_*
            if ret.success:
                self._write_build_metadata(
                    target=target,
                    build_id=build_id,
                    sanitizer=sanitizer,
                    diff_sha256=diff_sha256,
                    bug_candidate_sha256=bug_candidate_sha256,
                    input_sha256=input_sha256,
                )

        # Best-effort coverage build (post-critical so it can't fail the build).
        if ret.success and coverage:
            webui.build_coverage_best_effort(
                self,
                target,
                target_base_image,
                build_id,
                sanitizer,
                target_source_path=resolved_source_path,
            )
        return ret.success

    def run(
        self,
        target: Target,
        run_id: str | None = None,
        build_id: str | None = None,
        sanitizer: str | None = None,
        diff: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forward_artifacts: list[str] | None = None,
        prompt_forward_artifacts: bool = False,
        early_exit: bool = False,
        incremental_build: bool = False,
        web_ui: bool = False,
    ) -> int:
        source_only = self.is_source_only_run(target)
        if source_only:
            if not target._has_repo:
                print("Error: --target-source-path is required for source-only runs")
                return 1
            if build_id is not None:
                print("Error: --build-id requires --target-harness")
                return 1
            if incremental_build:
                print("Error: --incremental-build requires --target-harness")
                return 1
            if web_ui:
                print("Error: --web-ui requires --target-harness")
                return 1
            source_only_check = self._validate_source_only_run()
            if not source_only_check.success:
                print(f"Error: {source_only_check.error}")
                return 1

        resolved_options = self._resolve_target_build_options(
            target,
            sanitizer=sanitizer,
        )
        if resolved_options is None:
            return 1
        sanitizer, _, _ = resolved_options

        # Normalize IDs at library boundary
        run_id = normalize_run_id(run_id) if run_id else generate_run_id()

        # Auto-detect cgroup-parent availability
        cgroup_parent, _ = check_cgroup_parent_available()

        # Determine build_id: use provided, find latest, or generate new.
        # Source-only runs do not have target build outputs, but a build_id still
        # gives artifact paths a stable run/build namespace.
        if build_id:
            build_id = normalize_run_id(build_id)
        elif source_only:
            build_id = f"source-only-{run_id}"
        else:
            # Look for latest existing build for this target/sanitizer
            build_id = self.get_latest_build_id(target, sanitizer)
            # build_id may be None if no builds exist yet

        if diff is not None and not diff.is_file():
            print(f"Error: Diff file does not exist: {diff}")
            return 1
        artifact_inputs = artifact_inputs or {}
        artifact_error = self._validate_artifact_inputs(artifact_inputs)
        if artifact_error:
            print(artifact_error)
            return 1
        forward_sources = self._resolve_forward_artifact_sources(
            forward_artifacts,
            target=target,
            prompt_if_missing=prompt_forward_artifacts,
        )
        if forward_sources is None:
            return 1
        if not self.__validate_before_run(
            target,
            diff=diff,
            artifact_inputs=artifact_inputs,
            forwarded_artifact_names=self._forwarded_artifact_names(forward_sources),
        ):
            return 1
        if not target.init_repo():
            print(f"Error: Failed to initialize target source: {target.repo_path}")
            return 1

        # Check if we need to build
        if source_only:
            need_build = False
        elif build_id:
            need_build = not self.__check_target_built(target, build_id, sanitizer)
        else:
            need_build = True  # No builds exist yet

        if need_build:
            # Generate new build_id if we don't have one
            if not build_id:
                build_id = generate_run_id()
            # Normalize so run() and build_target() use the same directory
            build_id = normalize_run_id(build_id)
            # Directed build inputs come from the same run-phase flags.
            bug_candidate_input = artifact_inputs.get("bug-candidate", ArtifactInput())
            if not self.build_target(
                target,
                build_id,
                sanitizer,
                bug_candidate=bug_candidate_input.file,
                bug_candidate_dir=bug_candidate_input.directory,
                diff=diff,
                coverage=web_ui,
            ):
                return 1
        elif web_ui:
            # CRS builds exist but the best-effort coverage build may be missing.
            if not webui.ensure_coverage_build(self, target, build_id, sanitizer):
                return 1

        # build_id is guaranteed to be set at this point (either found or generated)
        assert build_id is not None

        # SNAP-05: Validate snapshots exist before starting run
        if incremental_build:
            snapshot_error = self._check_snapshots_exist(build_id)
            if snapshot_error:
                print(f"Error: {snapshot_error}")
                return 1

        # Source-only runs use a synthetic ID internally for APIs that still
        # require one, but they have no build output to associate with the run.
        if source_only:
            self.work_dir.get_build_id_file(run_id, sanitizer).unlink(missing_ok=True)
        else:
            self.work_dir.write_build_id_for_run(run_id, sanitizer, build_id)

        result = self.__run(
            target,
            run_id=run_id,
            build_id=build_id,
            sanitizer=sanitizer,
            diff_path=diff,
            artifact_inputs=artifact_inputs,
            forward_sources=forward_sources,
            cgroup_parent=cgroup_parent,
            early_exit=early_exit,
            incremental_build=incremental_build,
            web_ui=web_ui,
            source_only=source_only,
        )
        return result

    def _validate_required_inputs(
        self,
        *,
        diff: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forwarded_artifact_names: set[str] | None = None,
    ) -> TaskResult:
        """Validate that all CRS-declared required_inputs are provided."""
        provided: set[str] = set()
        if diff is not None:
            provided.add("diff")
        for name, artifact_input in (artifact_inputs or {}).items():
            if artifact_input.provided:
                provided.add(name)
        provided.update(forwarded_artifact_names or set())

        errors: list[str] = []
        for crs in self.crs_list:
            if not crs.config.required_inputs:
                continue
            missing = set(crs.config.required_inputs) - provided
            if missing:
                flags = ", ".join("--" + m for m in sorted(missing))
                errors.append(
                    f"CRS '{crs.name}' requires inputs {sorted(missing)} "
                    f"but they were not provided. "
                    f"Please provide: {flags}"
                )
        if errors:
            return TaskResult(success=False, error="\n".join(errors))
        return TaskResult(success=True)

    @staticmethod
    def _validate_artifact_inputs(artifact_inputs: ArtifactInputs) -> str | None:
        for name, artifact_input in artifact_inputs.items():
            spec = RUN_ARTIFACT_INPUT_SPECS_BY_NAME.get(name)
            if spec is None:
                return f"Error: Unknown artifact input type: {name}"
            if artifact_input.file is not None and artifact_input.directory is not None:
                return f"Error: --{spec.flag} and --{spec.dir_flag} are mutually exclusive."
            if artifact_input.file is not None:
                if not spec.allow_file:
                    return (
                        f"Error: --{spec.flag} is not supported. Use --{spec.dir_flag}."
                    )
                if not artifact_input.file.exists():
                    return (
                        f"Error: --{spec.flag} path does not exist: "
                        f"{artifact_input.file}"
                    )
                if not artifact_input.file.is_file():
                    return (
                        f"Error: --{spec.flag} must be a file. "
                        f"Use --{spec.dir_flag} for directories."
                    )
            if artifact_input.directory is not None:
                if not spec.allow_dir:
                    return f"Error: --{spec.dir_flag} is not supported."
                if not artifact_input.directory.exists():
                    return (
                        f"Error: --{spec.dir_flag} path does not exist: "
                        f"{artifact_input.directory}"
                    )
                if not artifact_input.directory.is_dir():
                    return f"Error: --{spec.dir_flag} must be a directory."
        return None

    @staticmethod
    def _artifact_counts_for_forward_source(
        source: ForwardArtifactSource,
    ) -> dict[str, int]:
        return {
            artifact_dir: count_forwardable_files(source.source_dir_for(artifact_dir))
            for artifact_dir in FORWARD_ARTIFACT_DIRS
        }

    @classmethod
    def _has_forwardable_artifacts(cls, source: ForwardArtifactSource) -> bool:
        return any(cls._artifact_counts_for_forward_source(source).values())

    @staticmethod
    def _forward_source_count_text(counts: dict[str, int]) -> str:
        count_text = ", ".join(
            f"{name}={count}" for name, count in counts.items() if count
        )
        if not count_text:
            count_text = "no fetchable artifacts"
        return count_text

    @staticmethod
    def _forward_source_crs_names(source: ForwardArtifactSource) -> list[str]:
        crs_dir = source.run_dir / "crs"
        if not crs_dir.is_dir():
            return []

        all_crs_names = sorted(p.name for p in crs_dir.iterdir() if p.is_dir())
        target_crs_names = [
            crs_name
            for crs_name in all_crs_names
            if (crs_dir / crs_name / source.target_key).is_dir()
        ]
        return target_crs_names or all_crs_names

    def _forward_source_crs_text(self, source: ForwardArtifactSource) -> str:
        crs_names = self._forward_source_crs_names(source)
        if not crs_names:
            return "unknown"
        return ", ".join(crs_names)

    def _forward_source_display(
        self, source: ForwardArtifactSource, compact: bool = False
    ) -> str:
        """One-line description of an artifact source.

        ``compact`` drops the fields that are constant across a single prompt
        (sanitizer, target) — it is the selectable row, with the full form shown
        as that row's detail.
        """
        crs = self._forward_source_crs_text(source)
        counts = self._forward_source_count_text(
            self._artifact_counts_for_forward_source(source)
        )
        if compact:
            return (
                f"{source.run_id} | harness: {source.harness} | crs: {crs} | {counts}"
            )
        return (
            f"{source.run_id} | sanitizer={source.sanitizer} | crs: {crs} | "
            f"target: {source.target_key} | harness: {source.harness} | {counts}"
        )

    def _iter_forward_sources(
        self,
        *,
        run_ids: Sequence[str] | None = None,
        requested_run_id: str | None = None,
    ) -> list[ForwardArtifactSource]:
        """Enumerate artifact sources across every compose-hash workdir.

        Runs of other CRS ensembles live in sibling compose-hash workdirs under
        the same ``--work-dir``, so artifacts can be forwarded even when the
        current compose file differs. ``run_ids`` restricts the walk to those
        run directories; ``requested_run_id`` records what the user actually
        typed (which may be an un-normalized form of the directory name).
        """
        wanted = set(run_ids) if run_ids is not None else None
        sources: list[ForwardArtifactSource] = []
        for compose_hash, work_dir in self.work_dir.iter_sibling_compose_workdirs():
            for entry in sorted(
                work_dir.iter_runs(), key=lambda e: (e.sanitizer, e.run_id)
            ):
                if wanted is not None and entry.run_id not in wanted:
                    continue
                sources.extend(
                    self._iter_forward_sources_for_run_dir(
                        requested_run_id=requested_run_id or entry.run_id,
                        run_id=entry.run_id,
                        sanitizer=entry.sanitizer,
                        compose_hash=compose_hash,
                        run_dir=entry.path,
                    )
                )
        return sources

    def _iter_forward_artifact_candidates(
        self, requested_run_id: str
    ) -> list[ForwardArtifactSource]:
        """Sources matching one user-supplied run id, in any compose hash."""
        return [
            source
            for source in self._iter_forward_sources(
                run_ids=WorkDir.candidate_ids(requested_run_id),
                requested_run_id=requested_run_id,
            )
            if self._has_forwardable_artifacts(source)
        ]

    def _iter_forward_artifact_project_candidates(
        self, target: Target
    ) -> list[ForwardArtifactSource]:
        """Every prior source for this target project, in any compose hash."""
        target_key = WorkDir._get_target_key(target)
        return [
            source
            for source in self._iter_forward_sources()
            if source.target_key == target_key
            and self._has_forwardable_artifacts(source)
        ]

    def _prompt_forward_artifact_sources(
        self, target: Target
    ) -> ForwardArtifactSources | None:
        if not sys.stdin.isatty():
            return []

        candidates = self._iter_forward_artifact_project_candidates(target)
        if not candidates:
            return []

        choices = [
            (
                self._forward_source_display(candidate, compact=True),
                candidate,
                self._forward_source_display(candidate),
            )
            for candidate in candidates
        ]
        selected = multi_select(
            "Select prior runs to forward artifacts from:",
            choices,
            instruction=(
                "Use space to select, enter to continue; move the cursor to "
                "view details."
            ),
        )
        if selected is None:
            return None
        return selected

    def _iter_forward_sources_for_run_dir(
        self,
        *,
        requested_run_id: str,
        run_id: str,
        sanitizer: str,
        compose_hash: str,
        run_dir: Path,
    ) -> list[ForwardArtifactSource]:
        pairs: dict[tuple[str, str], dict[str, Path]] = {}

        def collect(base_name: str, key: str) -> None:
            base = run_dir / base_name
            if not base.is_dir():
                return
            for target_dir in sorted(p for p in base.iterdir() if p.is_dir()):
                harness_dirs = sorted(p for p in target_dir.iterdir() if p.is_dir())
                for harness_dir in harness_dirs:
                    pairs.setdefault((target_dir.name, harness_dir.name), {})[key] = (
                        harness_dir
                    )

        collect("EXCHANGE_DIR", "exchange")
        collect("PROCESSED_EXCHANGE_DIR", "processed")

        return [
            ForwardArtifactSource(
                requested_run_id=requested_run_id,
                run_id=run_id,
                sanitizer=sanitizer,
                compose_hash=compose_hash,
                run_dir=run_dir,
                target_key=target_key,
                harness=harness,
                exchange_dir=paths.get("exchange"),
                processed_exchange_dir=paths.get("processed"),
            )
            for (target_key, harness), paths in sorted(pairs.items())
        ]

    def _resolve_forward_artifact_sources(
        self,
        requested_run_ids: list[str] | None,
        *,
        target: Target | None = None,
        prompt_if_missing: bool = False,
    ) -> ForwardArtifactSources | None:
        if requested_run_ids is None:
            if prompt_if_missing and target is not None:
                return self._prompt_forward_artifact_sources(target)
            return []
        if not requested_run_ids:
            return []

        selected_sources: ForwardArtifactSources = []
        for requested_run_id in requested_run_ids:
            candidates = self._iter_forward_artifact_candidates(requested_run_id)
            if not candidates:
                print(
                    f"Error: No fetchable artifacts found for run id "
                    f"'{requested_run_id}'."
                )
                return None
            if len(candidates) == 1:
                selected_sources.append(candidates[0])
                continue
            choices = [
                (self._forward_source_display(candidate), str(index))
                for index, candidate in enumerate(candidates)
            ]
            if not sys.stdin.isatty():
                print(
                    f"Error: Run id '{requested_run_id}' resolved to multiple "
                    "artifact sources:",
                    file=sys.stderr,
                )
                for candidate in candidates:
                    print(
                        f"  - {self._forward_source_display(candidate)}",
                        file=sys.stderr,
                    )
                return None
            selected_index = select(
                f"Select artifact source for run id '{requested_run_id}':",
                choices,
            )
            if selected_index is None:
                return None
            selected_sources.append(candidates[int(selected_index)])
        return selected_sources

    def _forwarded_artifact_names(
        self, sources: ForwardArtifactSources | None
    ) -> set[str]:
        names: set[str] = set()
        for source in sources or []:
            counts = self._artifact_counts_for_forward_source(source)
            for spec in RUN_ARTIFACT_INPUT_SPECS:
                if counts.get(spec.dest_dir_name, 0) > 0:
                    names.add(spec.name)
        return names

    def _copy_forward_artifact_sources(
        self,
        *,
        sources: ForwardArtifactSources,
        target: Target,
        run_id: str,
        sanitizer: str,
    ) -> list[dict]:
        records: list[dict] = []
        exchange_dir = self.work_dir.get_exchange_dir(target, run_id, sanitizer)
        for source in sources:
            copied_counts: dict[str, int] = {}
            for artifact_dir in FORWARD_ARTIFACT_DIRS:
                src_dir = source.source_dir_for(artifact_dir)
                count = count_forwardable_files(src_dir)
                if count == 0 or src_dir is None:
                    continue
                dst_dir = exchange_dir / artifact_dir
                shutil.copytree(
                    src_dir,
                    dst_dir,
                    dirs_exist_ok=True,
                    copy_function=shutil.copy2,
                )
                copied_counts[artifact_dir] = count
            records.append(
                {
                    "requested_run_id": source.requested_run_id,
                    "run_id": source.run_id,
                    "sanitizer": source.sanitizer,
                    "compose_hash": source.compose_hash,
                    "target_key": source.target_key,
                    "harness": source.harness,
                    "exchange_dir": str(source.exchange_dir)
                    if source.exchange_dir
                    else None,
                    "processed_exchange_dir": str(source.processed_exchange_dir)
                    if source.processed_exchange_dir
                    else None,
                    "copied": copied_counts,
                }
            )
        return records

    def _validate_required_envs(self) -> TaskResult:
        """Validate that all CRS-declared required_envs are available."""
        errors: list[str] = []
        warnings: list[str] = []
        host_envs = set(os.environ)

        for crs in self.crs_list:
            required_envs = getattr(crs.config, "required_envs", None)
            required_env_set = set(required_envs or [])

            additional_envs: set[str] = set()

            def inspect_additional_env(
                env_map: dict[str, object], *, source: str
            ) -> None:
                for key, value in env_map.items():
                    if additional_env_value_is_resolved(value, host_envs):
                        additional_envs.add(key)
                        continue
                    if key in required_env_set:
                        continue
                    missing_refs = ", ".join(
                        sorted(unresolved_env_references(value, host_envs))
                    )
                    warnings.append(
                        f"CRS '{crs.name}' optional {source} additional_env "
                        f"'{key}' references unset host environment variable(s): "
                        f"{missing_refs}. Set them to enable this optional env, "
                        f"or add '{key}' to required_envs if it is mandatory."
                    )

            resource = getattr(crs, "resource", None)
            if resource is not None and getattr(resource, "additional_env", None):
                inspect_additional_env(
                    resource.additional_env,
                    source="CRS entry",
                )
            target_build_phase = getattr(crs.config, "target_build_phase", None)
            if target_build_phase is not None:
                for build in target_build_phase.builds:
                    inspect_additional_env(
                        build.additional_env,
                        source="build",
                    )
            crs_run_phase = getattr(crs.config, "crs_run_phase", None)
            if crs_run_phase is not None:
                for module in crs_run_phase.modules.values():
                    inspect_additional_env(
                        module.additional_env,
                        source="run module",
                    )

            available = host_envs | additional_envs
            missing = required_env_set - available
            if missing:
                env_list = ", ".join(sorted(missing))
                errors.append(
                    f"CRS '{crs.name}' requires environment variables "
                    f"{env_list} but they were not provided. "
                    f"Please set them in the host environment or provide them "
                    "through additional_env."
                )

        for warning in warnings:
            log_warning(warning)

        if errors:
            return TaskResult(success=False, error="\n".join(errors))
        return TaskResult(success=True)

    def __validate_before_run(
        self,
        target: Target,
        *,
        diff: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forwarded_artifact_names: set[str] | None = None,
    ) -> bool:
        tasks = [
            (
                "Validate required inputs for CRS targets",
                lambda _: self._validate_required_inputs(
                    diff=diff,
                    artifact_inputs=artifact_inputs,
                    forwarded_artifact_names=forwarded_artifact_names,
                ),
            ),
            (
                "Validate required environment variables for CRS targets",
                lambda _: self._validate_required_envs(),
            ),
        ]

        if self.extra_ca_certs is not None:
            tasks.append(
                (
                    "Validate extra CA bundle",
                    lambda _, path=self.extra_ca_certs: validate_extra_ca_certs(path),
                )
            )

        if self.llm.exists():
            tasks.extend(
                [
                    (
                        "Validate required LLMs for CRS targets",
                        lambda _: self.llm.validate_required_llms(self.crs_list),
                    ),
                    (
                        "Validate required environment variables for LiteLLM",
                        lambda _: self.llm.validate_required_envs(),
                    ),
                ]
            )

        with MultiTaskProgress(
            tasks=tasks,
            title="Validate Configuration for Running",
        ) as progress:
            return progress.run_added_tasks().success

    def __check_target_built(
        self,
        target: Target,
        build_id: str,
        sanitizer: str,
    ) -> bool:
        target_base_image = target.get_docker_image_name()
        tasks = []
        for crs in self.crs_list:
            tasks.append(
                (
                    crs.name,
                    lambda progress, crs=crs: crs.is_target_built(
                        target, target_base_image, progress, build_id, sanitizer
                    ),
                )
            )
        with MultiTaskProgress(
            tasks=tasks,
            title="CRS Compose Check Target Built",
        ) as progress:
            return progress.run_added_tasks().success

        return True

    def __run(
        self,
        target: Target,
        run_id: str,
        build_id: str,
        sanitizer: str,
        diff_path: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forward_sources: ForwardArtifactSources | None = None,
        cgroup_parent: bool = False,
        early_exit: bool = False,
        incremental_build: bool = False,
        web_ui: bool = False,
        source_only: bool = False,
    ) -> int:
        if self.crs_compose_env.run_env == RunEnv.LOCAL:
            return self.__run_local(
                target,
                run_id=run_id,
                build_id=build_id,
                sanitizer=sanitizer,
                diff_path=diff_path,
                artifact_inputs=artifact_inputs or {},
                forward_sources=forward_sources or [],
                cgroup_parent=cgroup_parent,
                early_exit=early_exit,
                incremental_build=incremental_build,
                web_ui=web_ui,
                source_only=source_only,
            )
        else:
            print(f"TODO: Support run env {self.crs_compose_env.run_env}")
            return 1

    # Note: campaigns running multiple types of CRS will exit on the first artifact
    # (e.g. bug-finding + bug-fixing will exit when a single PoV is found)
    def _early_exit_artifact_subdirs(self) -> set[str]:
        artifact_subdirs: set[str] = set()
        for crs in self.crs_list:
            if crs.config.is_triage or crs.config.is_seed_filter:
                continue
            if crs.config.is_bug_fixing:
                artifact_subdirs.add("patches")
            if crs.config.is_auditing:
                artifact_subdirs.add("bug-candidates")
            if CRSType.BUG_FINDING in crs.config.type:
                artifact_subdirs.add("povs")
        return artifact_subdirs

    def __run_local(
        self,
        target: Target,
        run_id: str,
        build_id: str,
        sanitizer: str,
        diff_path: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forward_sources: ForwardArtifactSources | None = None,
        cgroup_parent: bool = False,
        early_exit: bool = False,
        incremental_build: bool = False,
        web_ui: bool = False,
        source_only: bool = False,
    ) -> int:
        # Create cgroups if cgroup_parent mode is enabled
        worker_cgroup_path: Optional[Path] = None
        cgroup_parents: Optional[dict[str, str]] = None

        if cgroup_parent:
            try:
                worker_cgroup_path, cgroup_parents = create_run_cgroups(
                    run_id, "run", self.crs_list
                )
                log_success(f"Created cgroups at: {worker_cgroup_path}")
            except OSError as e:
                log_warning(f"Failed to create cgroups: {e}")
                log_warning("Falling back to per-container resource limits.")
                cgroup_parents = None

        # Build early exit configuration if enabled
        early_exit_config: Optional[EarlyExitConfig] = None
        if early_exit:
            # Collect SUBMIT_DIR paths for all CRSs
            watch_dirs: list[Path] = [
                self.work_dir.get_submit_dir(
                    crs.name, target, run_id, sanitizer, create=False
                )
                for crs in self.crs_list
                if not crs.config.is_triage
                and not crs.config.is_seed_filter  # post-processors run until timeout
            ]
            # Also watch exchange dir when multiple CRSs (shared artifact location)
            if watch_dirs and len(self.crs_list) > 1:
                exchange_dir = self.work_dir.get_exchange_dir(
                    target, run_id, sanitizer, create=False
                )
                watch_dirs.append(exchange_dir)
            early_exit_config = EarlyExitConfig(
                watch_dirs=watch_dirs,
                artifact_subdirs=self._early_exit_artifact_subdirs(),
            )

        run_window = RunWindow()
        with MultiTaskProgress(
            tasks=[],
            title="CRS Compose Run",
            deadline=self.deadline,
            early_exit_config=early_exit_config,
        ) as progress:
            # Start early exit monitor thread if configured
            if early_exit_config:
                progress._start_early_exit_monitor()
            with TmpDockerCompose(
                progress, "crs_compose", run_id=run_id, auto_cleanup=False
            ) as tmp_docker_compose:
                project_name = tmp_docker_compose.project_name
                actual_run_id = tmp_docker_compose.run_id
                docker_compose_path = tmp_docker_compose.docker_compose
                assert project_name is not None
                assert actual_run_id is not None
                run_window.sentinel = (
                    self.work_dir.get_run_dir(actual_run_id, sanitizer)
                    / RUN_START_SENTINEL
                )
                assert docker_compose_path is not None
                progress.full_logs_hint = str(
                    self.work_dir.get_run_logs_dir(
                        target, actual_run_id, sanitizer, create=False
                    )
                )
                progress.add_cleanup_task(
                    "Capture Docker Compose Logs",
                    lambda p: self.__capture_compose_logs(
                        project_name=project_name,
                        docker_compose_path=docker_compose_path,
                        target=target,
                        run_id=actual_run_id,
                        sanitizer=sanitizer,
                    ),
                )
                progress.add_cleanup_task(
                    "Cleanup Docker Compose",
                    lambda p: p.docker_compose_down(project_name, docker_compose_path),
                )
                tasks = [
                    (
                        "Prepare Running Environment",
                        lambda progress: self.__prepare_local_running_env(
                            project_name,
                            target,
                            tmp_docker_compose,
                            actual_run_id,
                            build_id,
                            sanitizer,
                            progress,
                            diff_path=diff_path,
                            artifact_inputs=artifact_inputs or {},
                            forward_sources=forward_sources or [],
                            cgroup_parents=cgroup_parents,
                            incremental_build=incremental_build,
                            web_ui=web_ui,
                            source_only=source_only,
                        ),
                    ),
                    (
                        "Run CRSs!",
                        lambda progress: self.__run_local_running_env(
                            project_name, tmp_docker_compose, progress, run_window
                        ),
                    ),
                ]
                progress.add_tasks(tasks)
                ret = progress.run_added_tasks()

                # Cleanup cgroups after run
                if worker_cgroup_path is not None:
                    success, msg = cleanup_cgroup(worker_cgroup_path)
                    if not success:
                        log_dim(f"Note: Cgroup cleanup deferred: {msg}")

                outcome = run_outcome(ret)
                metadata = self._write_run_meta(
                    target,
                    actual_run_id,
                    sanitizer,
                    run_window=run_window,
                    outcome=outcome,
                )
                if web_ui:
                    # The dashboard has no early-exit state; it shows an
                    # early exit as a success, as it always has.
                    webui.publish_final_snapshot(
                        self,
                        target,
                        actual_run_id,
                        sanitizer,
                        outcome="success" if outcome == "early_exit" else outcome,
                    )

                if ret.success or ret.interrupted:
                    self.__show_result_local(
                        target, actual_run_id, sanitizer, progress, metadata
                    )
                    if ret.success:
                        return 0
                    return 124  # timed out or early-exited
                return 1

        return 1

    def __capture_compose_logs(
        self,
        *,
        project_name: str,
        docker_compose_path: Path,
        target: Target,
        run_id: str,
        sanitizer: str,
    ) -> TaskResult:
        """Persist docker-compose and per-service logs under run-scoped logs dir.

        This step is best-effort: failures are recorded to files but do not fail
        the run. Teardown failures are handled separately by compose cleanup.
        """
        logs_dir = self.work_dir.get_run_logs_dir(target, run_id, sanitizer)
        services_dir = logs_dir / "services"
        crs_logs_root = logs_dir / "crs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        services_dir.mkdir(parents=True, exist_ok=True)
        crs_logs_root.mkdir(parents=True, exist_ok=True)

        cmd_base = [
            "docker",
            "compose",
            "-p",
            project_name,
            "-f",
            str(docker_compose_path),
        ]

        try:

            def _run_capture(cmd: list[str]) -> tuple[str, str, int]:
                try:
                    result = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=30
                    )
                except subprocess.TimeoutExpired:
                    return "", "Command timed out while capturing logs.", 124
                return result.stdout or "", result.stderr or "", result.returncode

            def _run_to_files(
                cmd: list[str], stdout_path: Path, stderr_path: Path
            ) -> int:
                with stdout_path.open("w") as stdout_f:
                    with stderr_path.open("w") as stderr_f:
                        try:
                            result = subprocess.run(
                                cmd,
                                stdout=stdout_f,
                                stderr=stderr_f,
                                text=True,
                                timeout=30,
                            )
                            return result.returncode
                        except subprocess.TimeoutExpired:
                            stderr_f.write("Command timed out while capturing logs.\n")
                            return 124

            compose_logs_rc = _run_to_files(
                [*cmd_base, "logs", "--no-color", "--timestamps"],
                logs_dir / "docker-compose.stdout.log",
                logs_dir / "docker-compose.stderr.log",
            )

            services_stdout, services_stderr, services_rc = _run_capture(
                [*cmd_base, "config", "--services"]
            )
            if services_stderr:
                (logs_dir / "services-config.stderr.log").write_text(services_stderr)

            service_names = [
                line.strip() for line in services_stdout.splitlines() if line.strip()
            ]
            (logs_dir / "services.json").write_text(
                json.dumps(service_names, indent=2, sort_keys=True)
            )

            failed_services: dict[str, int] = {}
            failed_links: dict[str, str] = {}
            for service in service_names:
                safe_name = self._safe_service_name(service)
                service_stdout_log = services_dir / f"{safe_name}.stdout.log"
                service_stderr_log = services_dir / f"{safe_name}.stderr.log"
                rc = _run_to_files(
                    [*cmd_base, "logs", "--no-color", "--timestamps", service],
                    service_stdout_log,
                    service_stderr_log,
                )
                if rc != 0:
                    failed_services[service] = rc

                owner_crs = self._service_owner_crs(service)
                if owner_crs is not None:
                    crs_dir = crs_logs_root / owner_crs
                    crs_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        self._link_or_copy(
                            service_stdout_log, crs_dir / service_stdout_log.name
                        )
                        self._link_or_copy(
                            service_stderr_log, crs_dir / service_stderr_log.name
                        )
                    except Exception as exc:
                        failed_links[service] = f"{type(exc).__name__}: {exc}"

            metadata = {
                "compose_logs_rc": compose_logs_rc,
                "services_command_rc": services_rc,
                "failed_service_logs": failed_services,
                "failed_log_links": failed_links,
            }
            (logs_dir / "capture-metadata.json").write_text(
                json.dumps(metadata, indent=2, sort_keys=True)
            )

            warnings: list[str] = []
            if compose_logs_rc != 0:
                warnings.append(
                    "Failed to capture docker compose aggregate logs; "
                    "see docker-compose.stderr.log."
                )
            if services_rc != 0:
                warnings.append(
                    "Failed to list docker compose services; "
                    "see services-config.stderr.log."
                )
            if failed_services:
                warnings.append(
                    "Some service logs failed to capture; see capture-metadata.json."
                )
            if failed_links:
                warnings.append(
                    "Some per-CRS log links failed; see capture-metadata.json."
                )
            if warnings:
                (logs_dir / "capture-warning.txt").write_text(
                    "\n".join(warnings) + "\n"
                )
        except Exception as exc:
            (logs_dir / "capture-warning.txt").write_text(
                "Unexpected failure during compose log capture.\n"
                f"{type(exc).__name__}: {exc}\n"
            )

        # Log capture is always best-effort; never fail the run on this task.
        return TaskResult(success=True)

    @staticmethod
    def _safe_service_name(service: str) -> str:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", service).strip("-")
        return safe_name or "unknown-service"

    def _service_owner_crs(self, service: str) -> Optional[str]:
        for crs in self.crs_list:
            if service.startswith(f"{crs.name}_"):
                return crs.name
        return None

    @staticmethod
    def _link_or_copy(src: Path, dst: Path) -> None:
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            try:
                rel_src = os.path.relpath(src, start=dst.parent)
                dst.symlink_to(rel_src)
            except OSError:
                shutil.copy2(src, dst)

    @staticmethod
    def _read_json_file(path: Path) -> dict:
        try:
            raw = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _read_litellm_spend_summary(self, run_id: str, sanitizer: str) -> dict:
        path = self.work_dir.get_litellm_spend_report_file(
            run_id, sanitizer, create_parent=False
        )
        raw = self._read_json_file(path)
        totals_raw = raw.get("totals")
        totals = totals_raw if isinstance(totals_raw, dict) else {}
        crs_raw = raw.get("crs")
        crs = crs_raw if isinstance(crs_raw, dict) else {}
        return {
            "totals": {
                "credits_used": totals.get("credits_used", 0.0),
                "prompt_tokens": totals.get("prompt_tokens", 0),
                "completion_tokens": totals.get("completion_tokens", 0),
            },
            "crs": {
                name: {
                    "credits_used": entry.get("credits_used", 0.0),
                    "prompt_tokens": entry.get("prompt_tokens", 0),
                    "completion_tokens": entry.get("completion_tokens", 0),
                }
                for name, entry in crs.items()
                if isinstance(name, str) and isinstance(entry, dict)
            },
        }

    def _read_sidecar_counts_for_crs(
        self, crs_name: str, target: Target, run_id: str, sanitizer: str
    ) -> dict[str, int]:
        path = self.work_dir.get_sidecar_metrics_file(
            crs_name, target, run_id, sanitizer
        )
        counts = {
            "patch_builds": 0,
            "patch_tests": 0,
            "pov_runs": 0,
        }
        if not path.exists() or not path.is_file():
            return counts

        event_to_field = {
            "apply-patch-build": "patch_builds",
            "apply-patch-test": "patch_tests",
            "run-pov": "pov_runs",
        }
        try:
            for line in path.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event = row.get("event")
                field = event_to_field.get(event)
                if field:
                    counts[field] += 1
        except OSError:
            return counts
        return counts

    def _first_artifact_seconds(
        self,
        crs_name: str,
        target: Target,
        run_id: str,
        sanitizer: str,
        start: Optional[float],
    ) -> dict[str, Optional[float]]:
        """Seconds from the run start to the first file of each artifact kind.

        ``start`` is the window's start as a timestamp on the clock that
        stamps SUBMIT_DIR files (see ``RunWindow.reference_timestamp``).
        Keys match ``get_submit_artifact_counts``. A kind with no files from
        this run, or a run that never started, reads None.

        The time is when the file landed in SUBMIT_DIR, which for seeds can
        trail the moment the fuzzer produced them by the exchange delay.
        """
        submit_dir = self.work_dir.get_submit_dir(
            crs_name, target, run_id, sanitizer, create=False
        )
        result: dict[str, Optional[float]] = {}
        for name in SUBMITTED_ARTIFACT_DIR_NAMES:
            key = name.replace("-", "_")
            if start is None:
                result[key] = None
                continue
            # Allow for filesystem timestamp granularity at the very start.
            # start and ctime share a clock, so the clamp below only absorbs
            # that sub-second grace, not clock skew.
            ctime = WorkDir.earliest_data_file_ctime(
                submit_dir / name, not_before=start - 1.0
            )
            result[key] = None if ctime is None else round(max(0.0, ctime - start), 1)
        return result

    def _collect_run_meta(
        self,
        target: Target,
        run_id: str,
        sanitizer: str,
        run_window: Optional[RunWindow] = None,
        outcome: Optional[str] = None,
    ) -> dict:
        llm_summary = self._read_litellm_spend_summary(run_id, sanitizer)
        start = run_window.reference_timestamp() if run_window else None

        totals = {
            # Keys match WorkDir.get_submit_artifact_counts().
            "artifacts": {
                name.replace("-", "_"): 0 for name in SUBMITTED_ARTIFACT_DIR_NAMES
            },
            "llm": {
                "credits_used": 0.0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            },
            "sidecar": {
                "patch_builds": 0,
                "patch_tests": 0,
                "pov_runs": 0,
            },
            "first_artifact_seconds": {
                name.replace("-", "_"): None for name in SUBMITTED_ARTIFACT_DIR_NAMES
            },
        }
        crs_meta: dict[str, dict] = {}

        for crs in self.crs_list:
            artifacts = self.work_dir.get_submit_artifact_counts(
                crs.name, target, run_id, sanitizer
            )
            sidecar = self._read_sidecar_counts_for_crs(
                crs.name, target, run_id, sanitizer
            )
            crs_llm = llm_summary.get("crs", {}).get(crs.name, {})
            llm = {
                "credits_used": crs_llm.get("credits_used", 0.0),
                "prompt_tokens": crs_llm.get("prompt_tokens", 0),
                "completion_tokens": crs_llm.get("completion_tokens", 0),
            }

            first_seconds = self._first_artifact_seconds(
                crs.name, target, run_id, sanitizer, start
            )

            crs_meta[crs.name] = {
                "artifacts": artifacts,
                "llm": llm,
                "sidecar": sidecar,
                "first_artifact_seconds": first_seconds,
            }

            for key in totals["artifacts"]:
                totals["artifacts"][key] += artifacts.get(key, 0)
            for key in totals["sidecar"]:
                totals["sidecar"][key] += sidecar.get(key, 0)
            for key in ("prompt_tokens", "completion_tokens"):
                totals["llm"][key] += llm.get(key, 0)
            # The run as a whole found its first artifact when any CRS did.
            first_totals = totals["first_artifact_seconds"]
            for key, seconds in first_seconds.items():
                if seconds is not None and (
                    first_totals[key] is None or seconds < first_totals[key]
                ):
                    first_totals[key] = seconds

        llm_total = float(llm_summary.get("totals", {}).get("credits_used", 0.0))
        if llm_total == 0.0:
            llm_total = round(
                sum(crs_meta[name]["llm"]["credits_used"] for name in crs_meta), 6
            )
        totals["llm"]["credits_used"] = llm_total
        # Prefer the report's totals when present (old reports lack tokens and
        # read as 0); fall back to the per-CRS sum.
        file_tokens = llm_summary.get("totals", {})
        for key in ("prompt_tokens", "completion_tokens"):
            if file_tokens.get(key):
                totals["llm"][key] = file_tokens[key]

        return {
            "run": _run_info(run_window, outcome),
            "totals": totals,
            "crs": crs_meta,
        }

    def _write_run_meta(
        self,
        target: Target,
        run_id: str,
        sanitizer: str,
        run_window: Optional[RunWindow] = None,
        outcome: Optional[str] = None,
    ) -> Optional[dict]:
        """Write meta.json and return what was written, or None on failure."""
        try:
            metadata = self._collect_run_meta(
                target, run_id, sanitizer, run_window=run_window, outcome=outcome
            )
            self.work_dir.write_run_meta_for_run(run_id, sanitizer, metadata)
            return metadata
        except Exception as exc:
            log_dim(
                "Note: Failed to write run metadata "
                f"for run '{run_id}': {type(exc).__name__}: {exc}"
            )
            return None

    def __show_result_local(
        self,
        target: Target,
        run_id: str,
        sanitizer: str,
        progress: MultiTaskProgress,
        metadata: Optional[dict] = None,
    ) -> None:
        crs_meta = (metadata or {}).get("crs", {})
        crs_results = [
            {
                "name": crs.name,
                "submit_dir": self.work_dir.get_submit_dir(
                    crs.name, target, run_id, sanitizer
                ),
                "first_artifact_seconds": crs_meta.get(crs.name, {}).get(
                    "first_artifact_seconds", {}
                ),
            }
            for crs in self.crs_list
        ]
        return progress.show_run_result(
            crs_results, run_info=(metadata or {}).get("run")
        )

    def __prepare_local_running_env(
        self,
        project_name: str,
        target: Target,
        tmp_docker_compose: TmpDockerCompose,
        run_id: str,
        build_id: str,
        sanitizer: str,
        progress: MultiTaskProgress,
        diff_path: Optional[Path] = None,
        artifact_inputs: ArtifactInputs | None = None,
        forward_sources: ForwardArtifactSources | None = None,
        cgroup_parents: Optional[dict[str, str]] = None,
        incremental_build: bool = False,
        web_ui: bool = False,
        source_only: bool = False,
    ) -> TaskResult:
        docker_compose_path = tmp_docker_compose.docker_compose
        assert docker_compose_path is not None
        artifact_inputs = artifact_inputs or {}
        forward_sources = forward_sources or []

        def prepare_docker_compose(progress: MultiTaskProgress) -> TaskResult:
            # Build sidecar_env from target's extra keys (e.g. RTS_ON, RTS_TOOL)
            # so the builder-sidecar container receives them and can forward
            # them to ephemeral build/test containers.
            target_env = target.get_target_env()
            _STANDARD_TARGET_KEYS = set(OSS_FUZZ_TARGET_ENV.values()) | {
                "sanitizer",
                "harness",
                "name",
                "repo_path",
            }
            extra_env = {
                key.upper(): val
                for key, val in target_env.items()
                if key not in _STANDARD_TARGET_KEYS and val
            }
            # Merge CRS additional_env (e.g. RTS_ON, RTS_TOOL injected by
            # crsbench) so the sidecar can forward them to ephemeral containers.
            for crs in self.crs_list:
                if crs.resource and crs.resource.additional_env:
                    for key, val in crs.resource.additional_env.items():
                        upper_key = key.upper()
                        if upper_key not in _STANDARD_TARGET_KEYS and val:
                            extra_env[upper_key] = str(val)
            sidecar_env: dict[str, str] | None = None
            if extra_env:
                # Tell the sidecar which extra keys to forward into ephemeral containers
                extra_env["SIDECAR_PASSTHROUGH_KEYS"] = ",".join(
                    k for k in extra_env if k != "SIDECAR_PASSTHROUGH_KEYS"
                )
                sidecar_env = extra_env

            content, warnings = renderer.render_run_crs_compose_docker_compose(
                self,
                tmp_docker_compose,
                project_name,
                target,
                run_id,
                build_id=build_id,
                sanitizer=sanitizer,
                cgroup_parents=cgroup_parents,
                incremental_build=incremental_build,
                sidecar_env=sidecar_env,
                web_ui=web_ui,
                source_only=source_only,
            )
            for warning in warnings:
                progress.add_note(warning)
            docker_compose_path.write_text(content)
            return TaskResult(success=True)

        def cleanup_exchange_dir(progress: MultiTaskProgress) -> TaskResult:
            exchange_dir = self.work_dir.get_exchange_dir(target, run_id, sanitizer)
            rm_with_docker(exchange_dir)
            # Pre-create all exchange type subdirs so Docker doesn't create them as
            # root when CRS containers bind-mount per-type subdirs at container start.
            from oss_crs.src.templates.renderer import (
                _ALL_EXCHANGE_TYPES,
                _DATA_TYPE_PROCESSOR,
                _has_post_processor,
            )

            for dtype in _ALL_EXCHANGE_TYPES:
                (exchange_dir / dtype).mkdir(parents=True, exist_ok=True)
            if _has_post_processor(self.crs_list):
                processed_exchange_dir = self.work_dir.get_processed_exchange_dir(
                    target, run_id, sanitizer
                )
                for dtype, attr in _DATA_TYPE_PROCESSOR.items():
                    if any(getattr(crs.config, attr, False) for crs in self.crs_list):
                        (processed_exchange_dir / dtype).mkdir(
                            parents=True, exist_ok=True
                        )
            return TaskResult(success=True)

        def cleanup_shared_dir(
            progress: MultiTaskProgress, crs_name: str
        ) -> TaskResult:
            rm_with_docker(
                self.work_dir.get_shared_dir(crs_name, target, run_id, sanitizer)
            )
            return TaskResult(success=True)

        def cleanup_shared_dirs(progress: MultiTaskProgress) -> TaskResult:
            for crs in self.crs_list:
                progress.add_task(
                    f"Clean up shared directory for {crs.name}",
                    lambda p, name=crs.name: cleanup_shared_dir(p, name),
                )
            return progress.run_added_tasks()

        def _get_exchange_dir() -> Path:
            return self.work_dir.get_exchange_dir(target, run_id, sanitizer)

        def _copy_artifact_input(
            spec: ArtifactInputSpec, artifact_input: ArtifactInput
        ) -> None:
            dst_dir = _get_exchange_dir() / spec.dest_dir_name
            dst_dir.mkdir(parents=True, exist_ok=True)
            if artifact_input.file is not None:
                shutil.copy2(artifact_input.file, dst_dir / artifact_input.file.name)
            if artifact_input.directory is None:
                return
            if spec.recursive_dir:
                shutil.copytree(
                    artifact_input.directory,
                    dst_dir,
                    dirs_exist_ok=True,
                    copy_function=shutil.copy2,
                )
            else:
                # Flat types (povs, seeds) are hash-named files; subdirectories
                # would break the consumers' flat-listing assumption.
                for f in artifact_input.directory.iterdir():
                    if f.is_file():
                        shutil.copy2(f, dst_dir / f.name)

        def copy_artifact_inputs(progress: MultiTaskProgress) -> TaskResult:
            for name, artifact_input in artifact_inputs.items():
                if not artifact_input.provided:
                    continue
                spec = RUN_ARTIFACT_INPUT_SPECS_BY_NAME[name]
                _copy_artifact_input(spec, artifact_input)
            return TaskResult(success=True)

        def forward_artifacts(progress: MultiTaskProgress) -> TaskResult:
            records = self._copy_forward_artifact_sources(
                sources=forward_sources,
                target=target,
                run_id=run_id,
                sanitizer=sanitizer,
            )
            provenance_path = (
                self.work_dir.get_run_dir(run_id, sanitizer)
                / "FORWARDED_ARTIFACTS.json"
            )
            provenance_path.parent.mkdir(parents=True, exist_ok=True)
            provenance_path.write_text(json.dumps(records, indent=2, sort_keys=True))
            return TaskResult(success=True)

        def copy_diff(progress: MultiTaskProgress) -> TaskResult:
            assert diff_path is not None
            diff_subdir = _get_exchange_dir() / "diffs"
            diff_subdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(diff_path, diff_subdir / "ref.diff")
            return TaskResult(success=True)

        progress.add_task("Clean up exchange directory", cleanup_exchange_dir)
        progress.add_task("Clean up shared directories", cleanup_shared_dirs)

        if web_ui:
            webui_log_dir = self.work_dir.get_run_dir(run_id, sanitizer) / "webui_logs"
            webui_log_dir.mkdir(parents=True, exist_ok=True)
            log_success("Publishing metrics to WebUI service")

        if forward_sources:
            progress.add_task("Forward artifacts into exchange dir", forward_artifacts)

        if any(artifact_input.provided for artifact_input in artifact_inputs.values()):
            progress.add_task(
                "Copy artifact inputs to exchange dir", copy_artifact_inputs
            )

        if diff_path:
            progress.add_task("Copy diff file to exchange dir", copy_diff)

        progress.add_task(
            "Prepare combined docker compose file", prepare_docker_compose
        )

        if not self.offline:
            progress.add_task(
                "Build docker images in the combined docker compose file",
                lambda progress: progress.docker_compose_build(
                    project_name, docker_compose_path
                ),
            )
        else:
            progress.add_note(
                "Skipping docker image build (--offline); "
                "relying on pre-existing local images."
            )

        return progress.run_added_tasks()

    def __run_local_running_env(
        self,
        project_name: str,
        tmp_docker_compose: TmpDockerCompose,
        progress: MultiTaskProgress,
        run_window: Optional[RunWindow] = None,
    ) -> TaskResult:
        docker_compose_path = tmp_docker_compose.docker_compose
        assert docker_compose_path is not None
        window = run_window if run_window is not None else RunWindow()
        window.open()
        ret = None
        try:
            ret = progress.docker_compose_up(project_name, docker_compose_path)
        finally:
            window.close(getattr(ret, "stop_requested_at", None))
        if ret.success:
            return ret
        ret.error = (ret.error or "") + (
            "\n\n📝 Depending on your Dockerfile, You might need to run "
            "`uv run oss-crs prepare` to apply your changes."
        )
        return ret
