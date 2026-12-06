# SPDX-License-Identifier: MIT
"""Import Docker images and CRS source from an ``oss-crs export`` bundle."""

import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import IO

from ..utils import rm_with_docker


def _drain_pipe(pipe: IO[bytes] | None, out: list[bytes]) -> None:
    """Read *pipe* to EOF into *out* and close it."""
    if pipe is None:
        return
    try:
        out.append(pipe.read())
    finally:
        pipe.close()


def _load_images(staging: Path) -> bool:
    """Load bundled images into the local Docker daemon.

    Streams ``zstd -d`` directly into ``docker load`` with no
    intermediate uncompressed file.
    """
    images_tar_zst = staging / "images.tar.zst"

    if not images_tar_zst.exists():
        print("No images in bundle; skipping 'docker load'.")
        return True

    print("Loading images with 'zstd -d | docker load'...")
    decompress = subprocess.Popen(
        ["zstd", "-d", "-c", str(images_tar_zst)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    if decompress.stdout is None:
        decompress.terminate()
        decompress.wait()
        if decompress.stderr is not None:
            decompress.stderr.close()
        print(
            "Error: 'zstd -d' produced no output pipe.",
            file=sys.stderr,
        )
        return False

    try:
        load = subprocess.Popen(
            ["docker", "load"],
            stdin=decompress.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except BaseException:
        decompress.stdout.close()
        if decompress.stderr is not None:
            decompress.stderr.close()
        decompress.terminate()
        decompress.wait()
        raise

    decompress.stdout.close()

    # Drain decompress.stderr concurrently with load.communicate() so neither
    # child blocks on a full pipe buffer while the other is still running.
    dc_err_chunks: list[bytes] = []
    dc_err_thread = threading.Thread(
        target=_drain_pipe, args=(decompress.stderr, dc_err_chunks), daemon=True
    )
    dc_err_thread.start()

    try:
        load_out_bytes, load_err_bytes = load.communicate()
    except BaseException:
        decompress.terminate()
        raise
    finally:
        dc_err_thread.join()

    dc_rc = decompress.wait()
    ld_rc = load.returncode

    dc_err = b"".join(dc_err_chunks).decode(errors="replace").strip()
    load_out = (load_out_bytes or b"").decode(errors="replace").strip()
    load_err = (load_err_bytes or b"").decode(errors="replace").strip()

    errors: list[str] = []
    if dc_rc != 0:
        errors.append(dc_err or f"'zstd -d' exited with status {dc_rc}")
    if ld_rc != 0:
        errors.append(load_err or f"'docker load' exited with status {ld_rc}")

    if errors:
        print("Error: image import failed.\n", file=sys.stderr)
        for err in errors:
            print(err, file=sys.stderr)
            print(file=sys.stderr)
        return False

    if load_out:
        print(load_out)

    return True


def _restore_dir(src: Path, dest: Path, *, label: str) -> None:
    """Move *src* onto *dest*, replacing an existing directory."""
    if dest.exists():
        print(f"Replacing existing {label} at {dest}.")
        rm_with_docker(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest))


def handle_import(args) -> bool:
    """Import a bundle without cloning its CRS repositories."""
    bundle = Path(args.in_path)
    if not bundle.exists():
        print(f"Error: bundle not found: {bundle}", file=sys.stderr)
        return False

    crs_compose_dir = args.work_dir / "crs_compose"
    crs_src_base = crs_compose_dir / "crs_src"

    staging_parent = crs_compose_dir
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=staging_parent, prefix=".import-"))
    try:
        print(f"Extracting bundle {bundle}...")
        with tarfile.open(bundle, "r") as tar:
            tar.extractall(staging, filter="data")

        manifest_file = staging / "export-manifest.json"
        if not manifest_file.exists():
            print(
                "Error: bundle is missing export-manifest.json "
                "(not produced by 'export'?).",
                file=sys.stderr,
            )
            return False
        manifest = json.loads(manifest_file.read_text())

        images = manifest.get("images") or []
        bundle_platform = manifest.get("platform")
        host_platform = platform.machine()
        if images and bundle_platform and bundle_platform != host_platform:
            print(
                f"Error: bundle was built for '{bundle_platform}' but this host "
                f"is '{host_platform}'. Docker images are architecture-specific "
                "and cannot be imported here.",
                file=sys.stderr,
            )
            return False

        if not _load_images(staging):
            return False

        restored_sources: list[str] = []
        src_crs_root = staging / "crs_src"
        if src_crs_root.is_dir():
            for child in sorted(src_crs_root.iterdir()):
                if not child.is_dir():
                    continue
                dest = crs_src_base / child.name
                _restore_dir(child, dest, label=f"CRS source '{child.name}'")
                restored_sources.append(child.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    summary = []
    if images:
        summary.append(f"{len(images)} image(s)")
    if restored_sources:
        summary.append(f"{len(restored_sources)} CRS source(s)")
    restored = " + ".join(summary) if summary else "nothing"
    print(f"Imported {restored} into {crs_compose_dir}")
    return True
