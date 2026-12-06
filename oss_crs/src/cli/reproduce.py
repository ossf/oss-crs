# SPDX-License-Identifier: MIT
"""Reproduce a PoV against an OSS-Fuzz target from the host."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from git.exc import GitError
from rich.console import Console

from ..config.target import TargetSanitizer
from ..env_policy import OSS_FUZZ_TARGET_ENV
from ..target import Target, file_lock
from ..utils import rm_with_docker
from .list_harnesses import find_harnesses

CACHE_SCHEMA_VERSION = 1
DEFAULT_FUZZER_ARGS = "-rss_limit_mb=2560 -timeout=25"
VALID_SANITIZERS = frozenset(s.value for s in TargetSanitizer)
_SAFE_HARNESS_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

# Symlink all files from the read-only host build mount into a writable /out
# directory inside the runner container so OSS-Fuzz's `reproduce` / `run_fuzzer`
# can create scratch output without mutating or polluting the host build dir.
_CONTAINER_REPRODUCE_SCRIPT = (
    "mkdir -p /out && "
    "for entry in /oss-crs-out/* /oss-crs-out/.[!.]* /oss-crs-out/..?*; do "
    '[ -e "$entry" ] || [ -L "$entry" ] || continue; '
    'ln -sfn "$entry" "/out/$(basename "$entry")"; '
    "done && "
    "cd /out && "
    'exec /usr/local/bin/reproduce "$@"'
)


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)


def _warning(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def add_reproduce_command(
    subparsers, default_work_dir: Path, add_target_arguments
) -> None:
    parser = subparsers.add_parser(
        "reproduce",
        help="Reproduce a PoV against an OSS-Fuzz target harness using base-runner",
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--target-harness",
        type=str,
        required=True,
        help="Name of the fuzz target harness binary in /out",
    )
    parser.add_argument(
        "--pov",
        type=Path,
        required=True,
        help="Path to the PoV / crashing input file on the host",
    )
    parser.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help=(
            "Sanitizer to use when building the target "
            "(defaults to project.yaml or 'address')"
        ),
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=(
            "Existing compiled /out directory containing the harness binary. "
            "Skips building and compiling the target."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=(
            "Maximum duration in seconds for PoV reproduction. "
            "Stops the runner container and exits with code 124 on timeout."
        ),
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Working directory used to cache compiled targets",
    )
    parser.add_argument(
        "--force-rebuild",
        action="store_true",
        default=False,
        help="Ignore cached target build and force a fresh Docker build and compile",
    )
    parser.add_argument(
        "fuzzer_args",
        nargs="*",
        help=(
            "Optional extra arguments forwarded to OSS-Fuzz reproduce "
            "(pass after '--', e.g. '-- -runs=100')"
        ),
    )


def _is_safe_harness_name(name: str) -> bool:
    return bool(_SAFE_HARNESS_RE.fullmatch(name)) and name not in (".", "..")


def _read_metadata(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_metadata(path: Path, metadata: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _effective_sanitizer(target: Target, sanitizer_override: str | None) -> str:
    if sanitizer_override is not None:
        return sanitizer_override
    # OSS-Fuzz defaults JavaScript projects to an uninstrumented build.
    return "none" if target.language == "javascript" else target.sanitizer


def _cache_dir(
    work_dir: Path,
    project_dir: Path,
    sanitizer: str,
    source_dir: Path | None = None,
) -> Path:
    source_key = str(source_dir.resolve()) if source_dir is not None else ""
    key_input = f"{project_dir.resolve()}\0{source_key}\0{sanitizer}"
    path_key = hashlib.sha256(key_input.encode()).hexdigest()[:12]
    return work_dir / "reproduce" / f"{project_dir.name}-{sanitizer}-{path_key}"


def _build_key(
    *,
    project_hash: str,
    project_repository_head: str | None,
    source_repository_head: str | None,
    target: Target,
    sanitizer: str,
) -> str:
    state = {
        "schema": CACHE_SCHEMA_VERSION,
        "project_hash": project_hash,
        "project_repository_head": project_repository_head,
        "source_repository_head": source_repository_head,
        "language": target.language,
        "engine": target.engine,
        "sanitizer": sanitizer,
        "architecture": target.architecture,
    }
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _docker_platform(architecture: str) -> str:
    return "linux/arm64" if architecture == "aarch64" else "linux/amd64"


def _clear_build_artifacts(cache_dir: Path, image_tag: str) -> None:
    for path in (cache_dir / "out", cache_dir / "work"):
        if path.exists():
            rm_with_docker(path, image_tag=image_tag)


def _compile_project(
    target: Target, image_tag: str, out_dir: Path, sanitizer: str
) -> bool:
    target_env = target.get_target_env()
    target_env["sanitizer"] = sanitizer
    environment = {
        name: str(target_env[key]) for name, key in OSS_FUZZ_TARGET_ENV.items()
    }
    environment.update(
        {
            "PROJECT_NAME": str(target_env["name"]),
            "HELPER": "True",
        }
    )
    work_dir = out_dir.parent / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    command = [
        "docker",
        "run",
        "--privileged",
        "--shm-size=2g",
        "--platform",
        _docker_platform(target.architecture),
        "--rm",
    ]
    for name, value in environment.items():
        command.extend(["-e", f"{name}={value}"])
    command.extend(
        [
            "-v",
            f"{out_dir.resolve()}:/out",
            "-v",
            f"{work_dir.resolve()}:/work",
            image_tag,
            "compile",
        ]
    )
    try:
        return (
            subprocess.run(
                command,
                stdout=sys.stderr,
                stderr=subprocess.STDOUT,
            ).returncode
            == 0
        )
    except OSError as exc:
        _error(f"Failed to run Docker: {exc}")
        return False


def _ensure_cached_build(
    target: Target,
    cache_dir: Path,
    sanitizer: str,
    *,
    force_rebuild: bool = False,
) -> Path | None:
    out_dir = cache_dir / "out"
    metadata_file = cache_dir / "metadata.json"
    previous = _read_metadata(metadata_file)

    try:
        project_hash = target.get_repo_hash()
    except (GitError, OSError, ValueError) as exc:
        _error(f"Failed to hash target source: {exc}")
        return None

    project_repository_head = target.get_project_repository_head()
    source_repository_head = target.get_source_repository_head()
    if source_repository_head is None and target.main_repo:
        can_reuse_previous_head = (
            previous.get("project_hash") == project_hash
            and previous.get("project_repository_head") == project_repository_head
        )
        if can_reuse_previous_head:
            source_repository_head = previous.get("source_repository_head")
        _warning(
            f"Could not resolve HEAD for {target.main_repo}; "
            "using the last cached revision when available."
        )

    build_key = _build_key(
        project_hash=project_hash,
        project_repository_head=project_repository_head,
        source_repository_head=source_repository_head,
        target=target,
        sanitizer=sanitizer,
    )
    cache_hit = (
        not force_rebuild
        and previous.get("build_key") == build_key
        and out_dir.is_dir()
    )

    if not cache_hit:
        image_tag = target.build_docker_image(
            force_rebuild=True, console=Console(stderr=True)
        )
        if image_tag is None:
            _error(f"Failed to build OSS-Fuzz project image: {target.name}")
            return None
        _clear_build_artifacts(cache_dir, image_tag)
        out_dir.mkdir(parents=True, exist_ok=True)
        if not _compile_project(target, image_tag, out_dir, sanitizer):
            _error(f"Failed to compile OSS-Fuzz project: {target.name}")
            return None
        _write_metadata(
            metadata_file,
            {
                "schema": CACHE_SCHEMA_VERSION,
                "build_key": build_key,
                "project_hash": project_hash,
                "project_repository_head": project_repository_head,
                "source_repository_head": source_repository_head,
                "image_tag": image_tag,
                "language": target.language,
                "sanitizer": sanitizer,
            },
        )

    return out_dir


def _force_remove_container(container_name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_reproduce_in_runner(
    target: Target,
    out_dir: Path,
    harness_name: str,
    pov_path: Path,
    sanitizer: str,
    *,
    timeout: int | None = None,
    fuzzer_args: list[str] | None = None,
) -> int:
    container_name = f"oss-crs-reproduce-{uuid.uuid4().hex[:12]}"
    environment = {
        "OUT": "/out",
        "TESTCASE": "/testcase",
        "FUZZING_ENGINE": target.engine,
        "SANITIZER": sanitizer,
        "ARCHITECTURE": target.architecture,
        "FUZZING_LANGUAGE": target.language,
        "FUZZER_ARGS": DEFAULT_FUZZER_ARGS,
    }
    command = [
        "docker",
        "run",
        "--rm",
        "--privileged",
        "--shm-size=2g",
        "--platform",
        _docker_platform(target.architecture),
        "--name",
        container_name,
    ]
    for name, value in environment.items():
        command.extend(["-e", f"{name}={value}"])
    command.extend(
        [
            "-v",
            f"{out_dir.resolve()}:/oss-crs-out:ro",
            "-v",
            f"{pov_path.resolve()}:/testcase:ro",
            target.base_runner_image,
            "sh",
            "-c",
            _CONTAINER_REPRODUCE_SCRIPT,
            "_",
            harness_name,
            *(fuzzer_args or []),
        ]
    )

    try:
        result = subprocess.run(command, timeout=timeout)
        return result.returncode
    except subprocess.TimeoutExpired:
        _force_remove_container(container_name)
        _error(f"PoV reproduction timed out after {timeout}s.")
        return 124
    except KeyboardInterrupt:
        _force_remove_container(container_name)
        return 130
    except OSError as exc:
        _error(f"Failed to run Docker: {exc}")
        return 1


def handle_reproduce(args) -> int:
    project_dir: Path = args.target_proj_path
    source_dir: Path | None = getattr(args, "target_repo_path", None)
    harness_name: str = args.target_harness
    pov_path: Path = args.pov
    out_dir_override: Path | None = getattr(args, "out_dir", None)
    sanitizer_override: str | None = getattr(args, "sanitizer", None)
    timeout: int | None = getattr(args, "timeout", None)
    force_rebuild: bool = getattr(args, "force_rebuild", False)
    fuzzer_args: list[str] = list(getattr(args, "fuzzer_args", None) or [])

    if not project_dir.is_dir():
        _error(f"OSS-Fuzz project directory does not exist: {project_dir}")
        return 1
    if out_dir_override is None and not (project_dir / "Dockerfile").is_file():
        _error(f"OSS-Fuzz project is missing Dockerfile: {project_dir}")
        return 1
    if not _is_safe_harness_name(harness_name):
        _error(f"Invalid harness name: {harness_name!r}")
        return 1
    if not pov_path.is_file():
        _error(f"PoV file does not exist: {pov_path}")
        return 1
    if timeout is not None and timeout <= 0:
        _error(f"--timeout must be a positive integer, got {timeout}")
        return 1
    if sanitizer_override is not None and sanitizer_override not in VALID_SANITIZERS:
        valid = ", ".join(sorted(VALID_SANITIZERS))
        _error(f"Unsupported sanitizer '{sanitizer_override}'. Valid options: {valid}")
        return 1
    if source_dir is not None and not source_dir.is_dir():
        _error(f"Target source directory does not exist: {source_dir}")
        return 1

    if out_dir_override is not None:
        if not out_dir_override.is_dir():
            _error(f"Build output directory does not exist: {out_dir_override}")
            return 1
        ignored_flags: list[str] = []
        if source_dir is not None:
            ignored_flags.append("--target-source-path")
        if force_rebuild:
            ignored_flags.append("--force-rebuild")
        if ignored_flags:
            _warning(f"{', '.join(ignored_flags)} ignored when --out-dir is provided.")

    target = Target(
        args.work_dir,
        project_dir,
        None if out_dir_override is not None else source_dir,
        target_harness=harness_name,
    )
    sanitizer = _effective_sanitizer(target, sanitizer_override)

    if out_dir_override is not None:
        out_dir = out_dir_override
    else:
        cache_dir = _cache_dir(args.work_dir, project_dir, sanitizer, source_dir)
        lock_path = cache_dir.parent / f"{cache_dir.name}.lock"
        with file_lock(lock_path):
            built_out = _ensure_cached_build(
                target, cache_dir, sanitizer, force_rebuild=force_rebuild
            )
        if built_out is None:
            return 1
        out_dir = built_out

    harness_path = out_dir / harness_name
    if not harness_path.is_file():
        nested = out_dir / "build" / harness_name
        if nested.is_file():
            _error(
                f"Harness '{harness_name}' not found in {out_dir}. "
                f"Found it under {out_dir / 'build'} — try passing "
                f"--out-dir {out_dir / 'build'}."
            )
            return 1
        available = find_harnesses(out_dir, target.language)
        hint = f" Available harnesses: {', '.join(available)}." if available else ""
        _error(f"Harness '{harness_name}' not found in {out_dir}.{hint}")
        return 1

    return _run_reproduce_in_runner(
        target,
        out_dir,
        harness_name,
        pov_path,
        sanitizer,
        timeout=timeout,
        fuzzer_args=fuzzer_args,
    )
