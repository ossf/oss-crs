# SPDX-License-Identifier: MIT
"""Docker SDK container lifecycle module for the builder sidecar.

Provides public functions:
    get_build_image   - Resolve base image or build snapshot (gated on INCREMENTAL_BUILD)
    get_test_image    - Resolve base image or test snapshot (gated on INCREMENTAL_BUILD)
    next_rebuild_id   - Determine next rebuild ID by scanning {crs_name}/ dirs
    run_ephemeral_build - Full ephemeral container lifecycle: create/start/wait/commit/remove
    run_ephemeral_test  - Test container lifecycle: create/start/wait/commit/remove (no artifacts)
"""

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import docker
import docker.errors
import requests.exceptions
import urllib3.exceptions


def get_image_cmd(client: "docker.DockerClient", image: str) -> list[str]:
    """Extract CMD from a Docker image via inspect.

    Returns the image's Cmd as a list of strings, or ["compile"] as fallback.
    """
    try:
        img = client.images.get(image)
        cmd = img.attrs.get("Config", {}).get("Cmd")
        if cmd:
            return cmd
    except docker.errors.ImageNotFound:
        pass
    return ["compile"]


def _resource_kwargs(cpuset: "str | None", mem_limit: "str | None") -> dict:
    """Build Docker SDK resource limit kwargs from CRS resource config."""
    kwargs = {}
    if cpuset:
        kwargs["cpuset_cpus"] = cpuset
    if mem_limit:
        kwargs["mem_limit"] = mem_limit
    return kwargs


_OSS_FUZZ_ENV_KEYS = ("FUZZING_ENGINE", "SANITIZER", "ARCHITECTURE", "FUZZING_LANGUAGE")


def _oss_fuzz_env() -> dict[str, str]:
    """Forward OSS-Fuzz env vars and additional passthrough keys to ephemeral containers."""
    result = {k: v for k in _OSS_FUZZ_ENV_KEYS if (v := os.environ.get(k)) is not None}
    # Forward additional keys specified by SIDECAR_PASSTHROUGH_KEYS (comma-separated)
    passthrough = os.environ.get("SIDECAR_PASSTHROUGH_KEYS", "")
    if passthrough:
        for key in passthrough.split(","):
            key = key.strip()
            if key and (val := os.environ.get(key)) is not None:
                result[key] = val
    return result


def _incremental_build_enabled() -> bool:
    """Check if --incremental-build flag is active via INCREMENTAL_BUILD env var."""
    return os.environ.get("INCREMENTAL_BUILD", "").lower() in ("1", "true")


def _stream_and_capture_logs(
    container, prefix: str, follow: bool = True
) -> tuple[str, str]:
    """Stream container logs to sidecar stdout with a prefix, and return captured stdout/stderr.

    Streams combined output in real-time so it appears in docker compose logs,
    then captures stdout and stderr separately for the response.
    """
    for chunk in container.logs(stream=True, follow=follow):
        for line in chunk.decode("utf-8", errors="replace").splitlines():
            print(f"[{prefix}] {line}", flush=True)

    stdout = container.logs(stdout=True, stderr=False).decode("utf-8", errors="replace")
    stderr = container.logs(stdout=False, stderr=True).decode("utf-8", errors="replace")
    return stdout, stderr


def _is_read_timeout(exc: requests.exceptions.RequestException) -> bool:
    """Whether a Docker API request failed because its timeout ran out.

    Docker sends the response headers of ``/wait`` at once and the body when the
    container exits. Requests raises ``ConnectionError``, not ``ReadTimeout``,
    when reading the body times out.
    """
    return isinstance(exc, requests.exceptions.ReadTimeout) or (
        isinstance(exc, requests.exceptions.ConnectionError)
        and bool(exc.args)
        and isinstance(exc.args[0], urllib3.exceptions.ReadTimeoutError)
    )


def _get_build_id() -> str:
    """Get the CLI build_id from the sidecar's environment (set by compose template)."""
    return os.environ.get("OSS_CRS_BUILD_ID", "")


def _build_snapshot_tag(crs_name: str, builder_name: str, build_id: str) -> str:
    """Full image tag for a builder snapshot.

    Must match the format in oss_crs/src/utils.py:build_snapshot_tag().
    """
    return f"oss-crs-snapshot:build-{crs_name}-{builder_name}-{build_id}"


def get_build_image(
    client: "docker.DockerClient", base_image: str, builder_name: str, crs_name: str
) -> str:
    """Return snapshot image if incremental build enabled and snapshot exists, otherwise base_image.

    Snapshot tag uses the CLI build_id (from build-target --incremental-build),
    not the rebuild_id (which versions rebuild artifacts).
    """
    if not _incremental_build_enabled():
        return base_image
    build_id = _get_build_id()
    if not build_id:
        return base_image
    snapshot_tag = _build_snapshot_tag(crs_name, builder_name, build_id)
    try:
        client.images.get(snapshot_tag)
        return snapshot_tag
    except docker.errors.ImageNotFound:
        return base_image


def get_test_image(client: "docker.DockerClient", base_image: str) -> str:
    """Return test snapshot if incremental build enabled and snapshot exists, otherwise base_image."""
    if not _incremental_build_enabled():
        return base_image
    build_id = _get_build_id()
    if not build_id:
        return base_image
    snapshot_tag = f"oss-crs-snapshot:test-{build_id}"
    try:
        client.images.get(snapshot_tag)
        return snapshot_tag
    except docker.errors.ImageNotFound:
        return base_image


def rebuild_output_dir(rebuild_out_dir: Path, crs_name: str, rebuild_id: int) -> Path:
    """Resolve the output directory for a specific CRS rebuild."""
    return rebuild_out_dir / crs_name / str(rebuild_id)


def next_rebuild_id(rebuild_out_dir: Path, crs_name: str) -> int:
    """Determine next rebuild ID by scanning existing {N} directories under {crs_name}/.

    Returns:
        Next rebuild ID integer (1 if no directories exist).
    """
    crs_dir = rebuild_out_dir / crs_name
    if not crs_dir.exists():
        return 1

    id_re = re.compile(r"^(\d+)$")
    existing = [
        int(m.group(1))
        for d in crs_dir.iterdir()
        if d.is_dir() and (m := id_re.match(d.name))
    ]
    return max(existing, default=0) + 1


def stage_cached_rebuild(
    rebuild_out_dir: Path, crs_name: str, src_rid: int, dst_rid: int
) -> None:
    """Materialize a cached rebuild tree into a caller-requested rebuild_id slot.

    Files are hardlinked so the cached directory and the staged copy share
    underlying inodes (near-zero disk cost), but remain independent: removing
    one directory does not affect the other. Staging goes through a sibling
    ``.{dst_rid}.staging`` directory and is committed via an atomic rename so
    concurrent readers never observe a partial tree.

    Raises RuntimeError if the source rebuild directory does not exist.
    """
    src_dir = rebuild_output_dir(rebuild_out_dir, crs_name, src_rid)
    dst_dir = rebuild_output_dir(rebuild_out_dir, crs_name, dst_rid)
    if not src_dir.is_dir():
        raise RuntimeError(f"Cached rebuild artifacts missing: {src_dir}")

    staging = dst_dir.parent / f".{dst_rid}.staging"
    if staging.exists():
        shutil.rmtree(staging)

    def _hardlink(src: str, dst: str, *, follow_symlinks: bool = True) -> None:
        os.link(src, dst, follow_symlinks=follow_symlinks)

    shutil.copytree(src_dir, staging, copy_function=_hardlink)

    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    staging.rename(dst_dir)


def _run_ephemeral(
    base_image: str,
    rebuild_id: int,
    crs_name: str,
    patch_bytes: bytes,
    rebuild_out_dir: Path,
    build_cmd: str,
    log_prefix: str,
    extra_volumes: dict[str, dict] | None = None,
    clean_output: bool = False,
    timeout: int = 1800,
    cpuset: "str | None" = None,
    mem_limit: "str | None" = None,
) -> dict:
    """Run patch-apply + command inside an ephemeral Docker container.

    Shared lifecycle for both build and test:
      create -> start -> wait -> remove.

    The patch file is written to the shared rebuild_out_dir volume
    (host-visible) since the sidecar's tmpdir is not accessible to the
    Docker daemon in Docker-in-Docker via socket mount.

    Returns:
        Dict with keys: exit_code, stdout, stderr, rebuild_id.
    """
    client = docker.from_env()
    container = None

    output_dir = rebuild_output_dir(rebuild_out_dir, crs_name, rebuild_id)

    # Resolve the host path for bind-mounting into ephemeral containers.
    # The sidecar sees rebuild_out_dir as /rebuild_out (container path),
    # but Docker volume mounts need the actual host path.
    host_rebuild_out_dir = Path(
        os.environ.get("HOST_REBUILD_OUT_DIR", str(rebuild_out_dir))
    )
    host_output_dir = host_rebuild_out_dir / crs_name / str(rebuild_id)

    # Prepare output dir on host.
    if clean_output and output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Write patch to shared volume.
    (output_dir / "patch.diff").write_bytes(patch_bytes)

    handler_path = os.environ.get("HANDLER_SCRIPT_PATH", "/oss_crs_handler.sh")
    volumes = {
        handler_path: {"bind": "/usr/local/bin/oss_crs_handler.sh", "mode": "ro"},
        str(host_output_dir): {"bind": "/OSS_CRS_BUILD_OUT_DIR", "mode": "rw"},
    }
    if extra_volumes:
        volumes.update(extra_volumes)

    try:
        container = client.containers.create(
            base_image,
            command=[
                "bash",
                "/usr/local/bin/oss_crs_handler.sh",
                "/OSS_CRS_BUILD_OUT_DIR/patch.diff",
                "/out",
            ],
            volumes=volumes,
            environment={
                "OSS_CRS_BUILD_ID": str(rebuild_id),
                "OSS_CRS_REBUILD_ID": str(rebuild_id),
                "OSS_CRS_BUILD_CMD": build_cmd,
                "OSS_CRS_BUILD_OUT_DIR": "/OSS_CRS_BUILD_OUT_DIR",
                "OSS_CRS_PROJ_PATH": "/OSS_CRS_PROJ_PATH",
                "OSS_CRS_NAME": crs_name,
                "OSS_CRS_RUN_ENV_TYPE": "local",
                "REPLAY_ENABLED": "",
                **_oss_fuzz_env(),
            },
            detach=True,
            **_resource_kwargs(cpuset, mem_limit),
        )

        container.start()

        timed_out = False
        exit_code = 1
        try:
            exit_code = container.wait(timeout=timeout)["StatusCode"]
        except requests.exceptions.RequestException as e:
            if not _is_read_timeout(e):
                raise
            timed_out = True
            try:
                container.kill()
            except Exception:
                pass

        # Don't follow after a timeout: the container may still run if kill failed.
        stdout, stderr = _stream_and_capture_logs(
            container, log_prefix, follow=not timed_out
        )
        if timed_out:
            stderr += f"\nTimed out after {timeout} seconds\n"

        # Persist logs to the shared output dir for postmortem analysis.
        try:
            (output_dir / "stdout.log").write_text(stdout)
            (output_dir / "stderr.log").write_text(stderr)
            (output_dir / "exit_code").write_text(str(exit_code))
        except Exception:
            pass

        return {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "rebuild_id": rebuild_id,
        }

    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except docker.errors.NotFound:
                pass


def _builder_env(prefix: str, builder_name: str) -> "str | None":
    """Look up a per-builder env var, e.g. BUILD_CONTEXT_DEFAULT_BUILD.

    Mirrors the BASE_IMAGE_{NAME} convention used by _resolve_builder_name in
    server.py: the builder name is upper-cased and '-' replaced with '_'.
    """
    key = f"{prefix}_{builder_name.upper().replace('-', '_')}"
    return os.environ.get(key)


def _build_patched_crs_builder_image(
    builder_name: str, target_base_image: str, job_prefix: str
) -> "str | None":
    """Rebuild the CRS builder image on top of a (patched) project image.

    The CRS builder image is built FROM the project image — the same recipe the
    normal build path runs via docker compose (see build-target.docker-compose.yaml.j2).
    We replay it here with target_base_image pointed at the freshly patched project
    image, so callers receive a builder image that incorporates the fuzz-proj diff.

    Requires the compose template to mount the build context + libCRS into the
    sidecar and to export BUILD_CONTEXT_{NAME}/BUILDER_DOCKERFILE_{NAME}/
    CRS_VERSION_{NAME}/LIBCRS_PATH. Returns the new builder image tag, or None when
    the wiring is absent (caller then falls back to the project image).
    """
    if not builder_name:
        # No builder context (e.g. the test path builds against the project image).
        return None

    build_context = _builder_env("BUILD_CONTEXT", builder_name)
    dockerfile = _builder_env("BUILDER_DOCKERFILE", builder_name)
    libcrs_path = os.environ.get("LIBCRS_PATH")
    if not (build_context and dockerfile and libcrs_path):
        print(
            f"[build:{builder_name}] CRS builder rebuild wiring missing "
            f"(BUILD_CONTEXT/BUILDER_DOCKERFILE/LIBCRS_PATH); "
            f"returning patched project image instead",
            flush=True,
        )
        return None

    crs_version = _builder_env("CRS_VERSION", builder_name) or ""
    builder_tag = f"oss-crs-builder-patched:{builder_name}-{job_prefix}"

    # docker-py's images.build() cannot supply BuildKit additional contexts
    # (--build-context libcrs=...), which the builder Dockerfile relies on, so we
    # shell out to the standalone buildx binary (talks to the host daemon over the
    # mounted socket; no docker CLI needed). --load makes the result available in
    # the local image store for the subsequent ephemeral build container.
    buildx_bin = os.environ.get("BUILDX_BIN", "docker-buildx")
    cmd = [
        buildx_bin,
        "build",
        "--load",
        "-f",
        dockerfile,
        "--build-context",
        f"libcrs={libcrs_path}",
        "--build-arg",
        f"target_base_image={target_base_image}",
        "--build-arg",
        f"crs_version={crs_version}",
        "-t",
        builder_tag,
        build_context,
    ]
    print(
        f"[build:{builder_name}] rebuilding CRS builder image: {' '.join(cmd)}",
        flush=True,
    )
    subprocess.run(cmd, check=True)
    return builder_tag


def _build_patched_fuzz_proj_image(
    fuzz_proj_patch_bytes: bytes,
    builder_name: str = "",
) -> str:
    """Apply the fuzz-proj patch, rebuild the project image, then the CRS builder image.

    Copies OSS_CRS_FUZZ_PROJ to a temp dir, applies the patch, and builds a fresh
    project image (bypassing cached snapshots). It then rebuilds the CRS builder
    image on top of that patched project image and returns the *builder* image tag
    so the ephemeral build runs with the CRS's build tooling installed. Falls back
    to the patched project image tag when the builder-rebuild wiring is absent.
    """
    job_prefix = hashlib.sha256(fuzz_proj_patch_bytes).hexdigest()[:12]
    fuzz_proj_src = os.environ.get("OSS_CRS_FUZZ_PROJ", "/OSS_CRS_FUZZ_PROJ")
    tmp_dir = Path(f"/tmp/oss-crs-fuzz-proj-patch-{job_prefix}")

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    shutil.copytree(fuzz_proj_src, tmp_dir)

    # Write patch outside the copied tree to avoid polluting it.
    patch_file = Path(f"/tmp/oss-crs-fuzz-proj-patch-{job_prefix}.diff")
    try:
        patch_file.write_bytes(fuzz_proj_patch_bytes)
        subprocess.run(
            ["git", "apply", str(patch_file)],
            cwd=str(tmp_dir),
            check=True,
            capture_output=True,
        )
    finally:
        if patch_file.exists():
            patch_file.unlink()

    proj_image_tag = f"oss-crs-fuzz-proj-patched:{job_prefix}"
    client = docker.from_env()
    # build() sends the context as a tar to the daemon — no host-path issues.
    client.images.build(path=str(tmp_dir), tag=proj_image_tag, rm=True)

    builder_tag = _build_patched_crs_builder_image(
        builder_name, proj_image_tag, job_prefix
    )
    return builder_tag or proj_image_tag


def run_ephemeral_build(
    base_image: str,
    rebuild_id: int,
    builder_name: str,
    crs_name: str,
    patch_bytes: bytes,
    rebuild_out_dir: Path,
    timeout: int = 1800,
    cpuset: "str | None" = None,
    mem_limit: "str | None" = None,
    fuzz_proj_patch_bytes: "bytes | None" = None,
) -> dict:
    """Run a patch + build inside an ephemeral Docker container.

    When fuzz_proj_patch_bytes is provided, a fresh builder image is built from
    the patched fuzz project directory instead of using the cached snapshot.
    """
    client = docker.from_env()

    if fuzz_proj_patch_bytes:
        image = _build_patched_fuzz_proj_image(fuzz_proj_patch_bytes, builder_name)
    else:
        image = get_build_image(client, base_image, builder_name, crs_name)

    build_cmd = " ".join(get_image_cmd(client, image))

    return _run_ephemeral(
        base_image=image,
        rebuild_id=rebuild_id,
        crs_name=crs_name,
        patch_bytes=patch_bytes,
        rebuild_out_dir=rebuild_out_dir,
        build_cmd=build_cmd,
        log_prefix=f"build:{builder_name}",
        clean_output=True,
        timeout=timeout,
        cpuset=cpuset,
        mem_limit=mem_limit,
    )


def run_ephemeral_test(
    base_image: str,
    rebuild_id: int,
    crs_name: str,
    patch_bytes: bytes,
    rebuild_out_dir: Path,
    timeout: int = 1800,
    cpuset: "str | None" = None,
    mem_limit: "str | None" = None,
    fuzz_proj_patch_bytes: "bytes | None" = None,
) -> dict:
    """Run a patch + test inside an ephemeral Docker container.

    When fuzz_proj_patch_bytes is provided, a fresh builder image is built from
    the patched fuzz project directory instead of using the cached snapshot.
    """
    client = docker.from_env()

    if fuzz_proj_patch_bytes:
        image = _build_patched_fuzz_proj_image(fuzz_proj_patch_bytes)
    else:
        image = get_test_image(client, base_image)

    run_tests_path = os.environ.get("RUN_TESTS_SCRIPT_PATH", "/run_tests.sh")

    return _run_ephemeral(
        base_image=image,
        rebuild_id=rebuild_id,
        crs_name=crs_name,
        patch_bytes=patch_bytes,
        rebuild_out_dir=rebuild_out_dir,
        build_cmd="bash /usr/local/bin/run_tests.sh",
        log_prefix=f"test:{rebuild_id}",
        extra_volumes={
            run_tests_path: {"bind": "/usr/local/bin/run_tests.sh", "mode": "ro"}
        },
        timeout=timeout,
        cpuset=cpuset,
        mem_limit=mem_limit,
    )
