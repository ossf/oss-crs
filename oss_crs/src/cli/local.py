# SPDX-License-Identifier: MIT
"""Manage host-local CRS sessions without containerizing the CRS itself."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from ..constants import OSS_CRS_INFRA_SIDECAR_IMAGES
from ..env_policy import OSS_FUZZ_TARGET_ENV
from ..target import Target

_OSS_CRS_ROOT_PATH = Path(__file__).resolve().parents[3]

_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_LOCAL_SIDECARS = ("builder-sidecar", "runner-sidecar")


def _error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)


def _info(message: str) -> None:
    print(message, file=sys.stderr)


def add_local_command(subparsers, default_work_dir: Path, add_target_arguments) -> None:
    """Register `oss-crs local <start|stop|status|env>` subcommands."""
    local_parser = subparsers.add_parser(
        "local",
        help="Manage host-local CRS sessions (sidecars + env vars without CRS container)",
    )
    local_sub = local_parser.add_subparsers(
        dest="local_action", required=True, help="Local session action"
    )

    start_p = local_sub.add_parser(
        "start",
        help="Start local builder/runner sidecars and print libCRS environment variables",
    )
    add_target_arguments(start_p, require_fuzz_proj=True)
    start_p.add_argument(
        "--target-harness",
        type=str,
        default=None,
        help="Target harness name (sets OSS_CRS_TARGET_HARNESS)",
    )
    start_p.add_argument(
        "--crs-name",
        type=str,
        default="local-crs",
        help="CRS name exported as OSS_CRS_NAME (default: local-crs)",
    )
    start_p.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer override (default: from project.yaml or 'address')",
    )
    start_p.add_argument(
        "--session",
        type=str,
        default="default",
        help="Session identifier (default: default)",
    )
    start_p.add_argument(
        "--build-id",
        type=str,
        default="local",
        help="Build identifier (default: local)",
    )
    start_p.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Run identifier (default: UTC timestamp)",
    )
    start_p.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Working directory for local session artifacts and state",
    )
    start_p.add_argument(
        "--skip-build",
        action="store_true",
        default=False,
        help="Skip building the target Docker image and initial compile",
    )
    start_p.add_argument(
        "--format",
        choices=("shell", "json"),
        default="shell",
        help="Output format for environment variables (default: shell)",
    )

    stop_p = local_sub.add_parser(
        "stop",
        help="Stop running local CRS session sidecars",
    )
    stop_p.add_argument(
        "--session",
        type=str,
        default="default",
        help="Session identifier to stop (default: default)",
    )
    stop_p.add_argument(
        "--all",
        action="store_true",
        default=False,
        help="Stop all active local sessions",
    )
    stop_p.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Working directory for local session state",
    )

    status_p = local_sub.add_parser(
        "status",
        help="Show active local CRS sessions and container health",
    )
    status_p.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Working directory for local session state",
    )
    status_p.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text)",
    )

    env_p = local_sub.add_parser(
        "env",
        help="Print environment variables for an active local session",
    )
    env_p.add_argument(
        "--session",
        type=str,
        default="default",
        help="Session identifier (default: default)",
    )
    env_p.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Working directory for local session state",
    )
    env_p.add_argument(
        "--format",
        choices=("shell", "json"),
        default="shell",
        help="Output format (default: shell)",
    )


def _validate_session_name(name: str) -> bool:
    return bool(_SAFE_SESSION_RE.fullmatch(name)) and name not in (".", "..")


def _sessions_root(work_dir: Path) -> Path:
    return work_dir / "local" / "sessions"


def _session_dir(work_dir: Path, session: str) -> Path:
    return _sessions_root(work_dir) / session


def _session_file(work_dir: Path, session: str) -> Path:
    return _session_dir(work_dir, session) / "session.json"


def _read_session(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_session(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _container_running(container_name: str) -> bool:
    res = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0 and res.stdout.strip().lower() == "true"


def _rm_container(container_name: str) -> None:
    subprocess.run(
        ["docker", "rm", "-f", container_name],
        capture_output=True,
        text=True,
    )


def _ensure_sidecar_images() -> bool:
    infra_root = _OSS_CRS_ROOT_PATH / "oss-crs-infra"
    for name in _LOCAL_SIDECARS:
        tag = OSS_CRS_INFRA_SIDECAR_IMAGES[name]
        inspect = subprocess.run(
            ["docker", "image", "inspect", tag],
            capture_output=True,
            text=True,
        )
        if inspect.returncode == 0:
            continue
        context = infra_root / name
        _info(f"Building missing sidecar image '{tag}' from {context}...")
        build = subprocess.run(
            ["docker", "build", "-t", tag, str(context)],
            capture_output=True,
            text=True,
        )
        if build.returncode != 0:
            _error(f"Failed to build {tag}:\n{build.stderr}")
            return False
    return True


def _get_published_port(container_name: str, container_port: int = 8080) -> int | None:
    res = subprocess.run(
        ["docker", "port", container_name, f"{container_port}/tcp"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        line = line.strip()
        if ":" in line:
            port_str = line.rsplit(":", 1)[-1]
            if port_str.isdigit():
                return int(port_str)
    return None


def _wait_health(url: str, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = requests.get(f"{url}/health", timeout=2)
            if resp.status_code == 200:
                return True
        except requests.RequestException:
            pass
        time.sleep(0.5)
    return False


def _compile_initial_build_out(
    target: Target,
    target_env: dict[str, Any],
    build_out_dir: Path,
    target_source_dir: Path | None,
) -> bool:
    out_build = build_out_dir / "build"
    out_build.mkdir(parents=True, exist_ok=True)
    if any(out_build.iterdir()):
        return True

    image_tag = target.get_docker_image_name()
    platform = (
        "linux/arm64" if target_env["architecture"] == "aarch64" else "linux/amd64"
    )
    cmd = [
        "docker",
        "run",
        "--rm",
        "--privileged",
        "--shm-size=2g",
        "--platform",
        platform,
        "-v",
        f"{out_build}:/out:rw",
        "-e",
        "HELPER=True",
        "-e",
        "RUN_FUZZER_MODE=interactive",
        "-e",
        f"PROJECT_NAME={target_env['name']}",
    ]
    for env_key, target_key in OSS_FUZZ_TARGET_ENV.items():
        cmd.extend(["-e", f"{env_key}={target_env[target_key]}"])
    if target_source_dir is not None and target_source_dir.is_dir():
        repo_path = target_env.get("repo_path")
        if repo_path:
            cmd.extend(["-v", f"{target_source_dir}:{repo_path}:rw"])
    cmd.extend([image_tag, "compile"])

    _info(f"Compiling target '{target_env['name']}' into {out_build}...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        _error(f"Initial target compile failed:\n{res.stderr or res.stdout}")
        return False
    return True


def _format_env_output(env_vars: dict[str, str], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(env_vars, indent=2, sort_keys=True)
    lines = [f"export {k}={shlex.quote(v)}" for k, v in sorted(env_vars.items())]
    return "\n".join(lines)


def _handle_start(args) -> bool:
    session = args.session
    if not _validate_session_name(session):
        _error(
            f"Invalid session name '{session}'. Use 1-64 characters of [A-Za-z0-9_.-]."
        )
        return False
    if not _validate_session_name(args.crs_name):
        _error(
            f"Invalid --crs-name '{args.crs_name}'. Use 1-64 characters of [A-Za-z0-9_.-]."
        )
        return False

    work_dir: Path = args.work_dir
    sess_file = _session_file(work_dir, session)
    existing = _read_session(sess_file)
    if existing:
        containers = existing.get("containers", {})
        if any(
            _container_running(c) for c in containers.values() if isinstance(c, str)
        ):
            _error(
                f"Local session '{session}' is already running. "
                f"Run 'oss-crs local stop --session {session}' first or "
                f"'oss-crs local env --session {session}'."
            )
            return False

    try:
        with contextlib.redirect_stdout(sys.stderr):
            target = Target(
                work_dir,
                args.target_proj_path,
                args.target_repo_path,
                args.target_harness,
            )
    except ValueError as exc:
        _error(str(exc))
        return False

    target_env = dict(target.get_target_env())
    if args.sanitizer:
        target_env["sanitizer"] = args.sanitizer
    sanitizer = str(target_env["sanitizer"])

    sess_dir = _session_dir(work_dir, session)
    submit_dir = sess_dir / "submit"
    fetch_dir = sess_dir / "fetch"
    shared_dir = sess_dir / "shared"
    logs_dir = sess_dir / "logs"
    build_out_dir = sess_dir / "build-out"
    rebuild_out_dir = sess_dir / "rebuild-out"
    for d in (
        submit_dir,
        fetch_dir,
        shared_dir,
        logs_dir,
        build_out_dir,
        rebuild_out_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    target_image = target.get_docker_image_name()
    if not args.skip_build:
        _info(f"Building target Docker image '{target_image}'...")
        with contextlib.redirect_stdout(sys.stderr):
            if not target.init_repo():
                _error("Failed to initialize target repository")
                return False
            if not target.build_docker_image():
                _error(f"Failed to build target Docker image '{target_image}'")
                return False

    effective_source = args.target_repo_path
    if effective_source is None:
        extracted_source = sess_dir / "target-source"
        if not extracted_source.exists() or not any(extracted_source.iterdir()):
            if not args.skip_build:
                with contextlib.redirect_stdout(sys.stderr):
                    ok = target.extract_workdir_to_host(extracted_source, target_image)
                if not ok:
                    extracted_source.mkdir(parents=True, exist_ok=True)
            else:
                extracted_source.mkdir(parents=True, exist_ok=True)
        effective_source = extracted_source

    if not args.skip_build:
        if not _compile_initial_build_out(
            target, target_env, build_out_dir, args.target_repo_path
        ):
            return False

    if not _ensure_sidecar_images():
        return False

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    crs_name = args.crs_name
    builder_container = f"oss-crs-local-{session}-builder"
    runner_container = f"oss-crs-local-{session}-runner"

    _rm_container(builder_container)
    _rm_container(runner_container)

    libcrs_path = _OSS_CRS_ROOT_PATH / "libCRS"
    infra_root = _OSS_CRS_ROOT_PATH / "oss-crs-infra"

    builder_cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        builder_container,
        "-p",
        "127.0.0.1:0:8080",
        "-v",
        "/var/run/docker.sock:/var/run/docker.sock",
        "-v",
        f"{rebuild_out_dir}:/rebuild_out:rw",
        "-v",
        f"{target.proj_path}:/OSS_CRS_FUZZ_PROJ:ro",
        "-v",
        f"{libcrs_path}:{libcrs_path}:ro",
        "-v",
        f"{infra_root}:{infra_root}:ro",
        "-v",
        f"{logs_dir}:/sidecar-logs/{crs_name}:rw",
        "-e",
        "REBUILD_OUT_DIR=/rebuild_out",
        "-e",
        f"HOST_REBUILD_OUT_DIR={rebuild_out_dir}",
        "-e",
        "SIDECAR_LOG_DIR=/sidecar-logs",
        "-e",
        f"LIBCRS_PATH={libcrs_path}",
        "-e",
        f"BASE_IMAGE={target_image}",
        "-e",
        f"PROJECT_BASE_IMAGE={target_image}",
        "-e",
        f"HANDLER_SCRIPT_PATH={infra_root}/builder-sidecar/oss_crs_handler.sh",
        "-e",
        f"RUN_TESTS_SCRIPT_PATH={infra_root}/builder-sidecar/run_tests.sh",
        "-e",
        "INCREMENTAL_BUILD=false",
        "-e",
        f"OSS_CRS_BUILD_ID={args.build_id}",
        "-e",
        f"FUZZING_ENGINE={target_env['engine']}",
        "-e",
        f"SANITIZER={sanitizer}",
        "-e",
        f"ARCHITECTURE={target_env['architecture']}",
        "-e",
        f"FUZZING_LANGUAGE={target_env['language']}",
        OSS_CRS_INFRA_SIDECAR_IMAGES["builder-sidecar"],
    ]

    runner_cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        runner_container,
        "-p",
        "127.0.0.1:0:8080",
        "-v",
        f"{rebuild_out_dir}:/out:rw",
        "-v",
        f"{build_out_dir}:/build_out/{crs_name}:ro",
        "-v",
        f"{logs_dir}:/sidecar-logs/{crs_name}:rw",
        "-e",
        "BUILD_OUT_DIR=/build_out",
        "-e",
        "SIDECAR_LOG_DIR=/sidecar-logs",
        OSS_CRS_INFRA_SIDECAR_IMAGES["runner-sidecar"],
    ]

    b_res = subprocess.run(builder_cmd, capture_output=True, text=True)
    if b_res.returncode != 0:
        _error(f"Failed to start builder sidecar: {b_res.stderr}")
        return False

    r_res = subprocess.run(runner_cmd, capture_output=True, text=True)
    if r_res.returncode != 0:
        _rm_container(builder_container)
        _error(f"Failed to start runner sidecar: {r_res.stderr}")
        return False

    builder_port = _get_published_port(builder_container)
    runner_port = _get_published_port(runner_container)
    if builder_port is None or runner_port is None:
        _rm_container(builder_container)
        _rm_container(runner_container)
        _error("Failed to read published ports for local sidecar containers")
        return False

    builder_url = f"http://127.0.0.1:{builder_port}"
    runner_url = f"http://127.0.0.1:{runner_port}"

    if not _wait_health(builder_url) or not _wait_health(runner_url):
        _rm_container(builder_container)
        _rm_container(runner_container)
        _error("Local sidecar containers failed health check")
        return False

    env_vars: dict[str, str] = {
        "OSS_CRS_RUN_ENV_TYPE": "local",
        "OSS_CRS_CURRENT_PHASE": "run",
        "OSS_CRS_NAME": crs_name,
        "OSS_CRS_TARGET": str(target_env["name"]),
        "OSS_CRS_RUN_ID": run_id,
        "OSS_CRS_BUILD_ID": args.build_id,
        "OSS_CRS_FUZZ_PROJ": str(target.proj_path),
        "OSS_CRS_TARGET_SOURCE": str(effective_source),
        "OSS_CRS_REPO_PATH": str(target_env["repo_path"]),
        "OSS_CRS_SUBMIT_DIR": str(submit_dir),
        "OSS_CRS_FETCH_DIR": str(fetch_dir),
        "OSS_CRS_SHARED_DIR": str(shared_dir),
        "OSS_CRS_LOG_DIR": str(logs_dir),
        "OSS_CRS_BUILD_OUT_DIR": str(build_out_dir),
        "OSS_CRS_REBUILD_OUT_DIR": str(rebuild_out_dir),
        "BUILDER_MODULE": "builder-sidecar",
        "RUNNER_MODULE": "runner-sidecar",
        "OSS_CRS_BUILDER_SIDECAR_URL": builder_url,
        "OSS_CRS_RUNNER_SIDECAR_URL": runner_url,
        "FUZZING_ENGINE": str(target_env["engine"]),
        "SANITIZER": sanitizer,
        "ARCHITECTURE": str(target_env["architecture"]),
        "FUZZING_LANGUAGE": str(target_env["language"]),
        "PROJECT_NAME": str(target_env["name"]),
    }
    if args.target_harness:
        env_vars["OSS_CRS_TARGET_HARNESS"] = args.target_harness

    session_data = {
        "session": session,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "crs_name": crs_name,
        "target_name": str(target_env["name"]),
        "target_harness": args.target_harness,
        "sanitizer": sanitizer,
        "containers": {
            "builder": builder_container,
            "runner": runner_container,
        },
        "urls": {
            "builder": builder_url,
            "runner": runner_url,
        },
        "env": env_vars,
    }
    _write_session(sess_file, session_data)
    _info(
        f"Started local session '{session}' (builder={builder_url}, runner={runner_url})."
    )
    print(_format_env_output(env_vars, args.format))
    return True


def _stop_single_session(work_dir: Path, session: str) -> bool:
    sess_file = _session_file(work_dir, session)
    data = _read_session(sess_file)
    if data is None:
        _error(f"No local session found for '{session}'")
        return False
    containers = data.get("containers", {})
    for cname in containers.values():
        if isinstance(cname, str) and cname:
            _rm_container(cname)
    try:
        sess_file.unlink()
    except OSError:
        pass
    _info(f"Stopped local session '{session}'.")
    return True


def _handle_stop(args) -> bool:
    work_dir: Path = args.work_dir
    if args.all:
        root = _sessions_root(work_dir)
        if not root.is_dir():
            _info("No local sessions found.")
            return True
        stopped = 0
        for entry in sorted(root.iterdir()):
            if (entry / "session.json").is_file():
                if _stop_single_session(work_dir, entry.name):
                    stopped += 1
        if stopped == 0:
            _info("No active local sessions found.")
        return True

    if not _validate_session_name(args.session):
        _error(f"Invalid session name '{args.session}'.")
        return False
    return _stop_single_session(work_dir, args.session)


def _handle_status(args) -> bool:
    root = _sessions_root(args.work_dir)
    sessions: list[dict[str, Any]] = []
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            data = _read_session(entry / "session.json")
            if not data:
                continue
            containers = data.get("containers", {})
            builder_up = _container_running(str(containers.get("builder", "")))
            runner_up = _container_running(str(containers.get("runner", "")))
            sessions.append(
                {
                    "session": data.get("session", entry.name),
                    "target": data.get("target_name"),
                    "harness": data.get("target_harness"),
                    "crs_name": data.get("crs_name"),
                    "builder_running": builder_up,
                    "runner_running": runner_up,
                    "urls": data.get("urls", {}),
                }
            )

    if args.format == "json":
        print(json.dumps(sessions, indent=2))
        return True

    if not sessions:
        print("No local sessions found.")
        return True

    for s in sessions:
        state = (
            "running"
            if s["builder_running"] and s["runner_running"]
            else "degraded"
            if s["builder_running"] or s["runner_running"]
            else "stopped"
        )
        harness = s["harness"] or "-"
        print(
            f"{s['session']}: state={state} target={s['target']} "
            f"harness={harness} crs={s['crs_name']}"
        )
    return True


def _handle_env(args) -> bool:
    if not _validate_session_name(args.session):
        _error(f"Invalid session name '{args.session}'.")
        return False
    data = _read_session(_session_file(args.work_dir, args.session))
    if not data or not isinstance(data.get("env"), dict):
        _error(f"No local session found for '{args.session}'")
        return False
    env_vars = {str(k): str(v) for k, v in data["env"].items()}
    print(_format_env_output(env_vars, args.format))
    return True


def handle_local(args) -> bool:
    """Dispatch `oss-crs local` subcommands."""
    action = args.local_action
    if action == "start":
        return _handle_start(args)
    if action == "stop":
        return _handle_stop(args)
    if action == "status":
        return _handle_status(args)
    if action == "env":
        return _handle_env(args)
    _error(f"Unknown local action: {action}")
    return False
