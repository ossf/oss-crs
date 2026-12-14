# SPDX-License-Identifier: MIT
import os
import subprocess
import sys
import time
import signal
import argparse
from pathlib import Path
from dotenv import load_dotenv
import shtab
from ..crs_compose import ArtifactInput, CRSCompose, RUN_ARTIFACT_INPUT_SPECS
from ..config.crs_compose import CRSComposeConfig
from ..target import Target
from ..constants import WEBUI_CONTAINER_NAME, WEBUI_DEFAULT_PORT
from ..utils import get_console, log_success, log_error, log_warning, log_dim
from .artifacts import handle_artifacts
from .archive import handle_archive
from .clean import add_clean_command, handle_clean
from .setup import add_setup_command, handle_setup
from .export import handle_export
from .import_cmd import handle_import
from .list_harnesses import add_list_harnesses_command, handle_list_harnesses


DEFAULT_WORK_DIR = (Path(__file__) / "../../../../.oss-crs-workdir").resolve()
DEPRECATED_FLAGS = {
    "--target-proj-path": "--fuzz-proj-path",
    "--target-path": "--fuzz-proj-path",
}


def _available_examples() -> list[str]:
    """Return sorted list of example directories that contain a compose.yaml."""
    example_dir = Path(__file__).resolve().parents[3] / "example"
    if not example_dir.is_dir():
        return []
    return sorted(
        d.name
        for d in example_dir.iterdir()
        if d.is_dir() and (d / "compose.yaml").exists()
    )


def add_common_arguments(parser):
    parser.add_argument(
        "--compose-file",
        type=Path,
        required=True,
        help="Path to the CRS Compose file",
    ).complete = shtab.FILE
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help="Working directory for CRS Compose operations",
    ).complete = shtab.DIRECTORY
    parser.add_argument(
        "--offline",
        required=False,
        help="Disables network access for CRS Compose operations",
        action="store_true",
    )
    parser.add_argument(
        "--extra-ca-certs",
        type=Path,
        required=False,
        default=None,
        help=(
            "Path to a PEM bundle of additional trusted CAs, for LLM endpoints "
            "whose certificate chains to an internal CA. Overrides "
            "extra_ca_certs in the compose file and $OSS_CRS_EXTRA_CA_CERTS"
        ),
    ).complete = shtab.FILE


def add_target_arguments(parser, *, require_fuzz_proj: bool = True):
    parser.add_argument(
        "--fuzz-proj-path",
        "--target-path",
        "--target-proj-path",
        dest="target_proj_path",
        type=Path,
        required=require_fuzz_proj,
        help=(
            "Path to target project directory "
            "(contains Dockerfile/build.sh; project.yaml optional). "
            "--target-path and --target-proj-path are kept as compatibility aliases."
        ),
    ).complete = shtab.DIRECTORY
    parser.add_argument(
        "--target-source-path",
        dest="target_repo_path",
        type=Path,
        required=False,
        help=(
            "Optional local source override path. "
            "When set, oss-crs overlays this source into the effective target "
            "source path resolved from Dockerfile WORKDIR."
        ),
    ).complete = shtab.DIRECTORY


def _dest_for_flag(flag: str) -> str:
    return flag.replace("-", "_")


def add_artifact_input_arguments(parser, specs) -> None:
    for spec in specs:
        if spec.allow_file:
            parser.add_argument(
                f"--{spec.flag}",
                dest=_dest_for_flag(spec.flag),
                type=Path,
                required=False,
                default=None,
                help=(
                    f"Single {spec.name} file to pre-populate into "
                    f"FETCH_DIR/{spec.dest_dir_name} before containers start"
                ),
            ).complete = shtab.FILE
        if spec.allow_dir and spec.dir_flag:
            parser.add_argument(
                f"--{spec.dir_flag}",
                dest=_dest_for_flag(spec.dir_flag),
                type=Path,
                required=False,
                default=None,
                help=(
                    f"Directory containing {spec.name} files to pre-populate "
                    f"into FETCH_DIR/{spec.dest_dir_name} before containers start"
                ),
            ).complete = shtab.DIRECTORY


def collect_artifact_inputs_from_args(args, specs) -> dict[str, ArtifactInput]:
    artifact_inputs: dict[str, ArtifactInput] = {}
    for spec in specs:
        file_path = getattr(args, _dest_for_flag(spec.flag), None)
        dir_path = (
            getattr(args, _dest_for_flag(spec.dir_flag), None)
            if spec.dir_flag
            else None
        )
        if file_path is not None or dir_path is not None:
            artifact_inputs[spec.name] = ArtifactInput(
                file=file_path,
                directory=dir_path,
            )
    return artifact_inputs


def add_target_resolution_arguments(parser, *, require_fuzz_proj: bool = True):
    parser.add_argument(
        "--fuzz-proj-path",
        "--target-path",
        "--target-proj-path",
        dest="target_proj_path",
        type=Path,
        required=require_fuzz_proj,
        help=(
            "Path to target project directory "
            "(contains Dockerfile/build.sh; project.yaml optional). "
            "--target-path and --target-proj-path are kept as compatibility aliases."
        ),
    ).complete = shtab.DIRECTORY
    parser.add_argument(
        "--target-source-path",
        dest="target_repo_path",
        type=Path,
        required=False,
        help=(
            "Optional local source override path. "
            "When set, oss-crs overlays this source into the effective target "
            "source path resolved from Dockerfile WORKDIR."
        ),
    ).complete = shtab.DIRECTORY


def add_prepare_command(subparsers):
    prepare = subparsers.add_parser(
        "prepare", help="Prepare CRSs defined in CRS Compose file"
    )
    add_common_arguments(prepare)
    prepare.add_argument(
        "--publish",
        action="store_true",
        default=False,
        help="Publish prepared CRS docker images to the specified docker registry",
    )
    prepare.add_argument(
        "--no-pull",
        action="store_true",
        default=False,
        help="Skip pulling prebuilt images and always build locally",
    )


def add_build_target_command(subparsers):
    build_target = subparsers.add_parser(
        "build-target", help="Build target repository defined in CRS Compose file"
    )
    add_common_arguments(build_target)
    add_target_arguments(build_target)
    build_target.add_argument(
        "--build-id",
        type=str,
        default=None,
        help="Build identifier used to isolate parallel builds (default: generates timestamp-based ID).",
    )
    build_target.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer to use for the build (overrides compose/project.yaml; default: resolved from additional_env or 'address').",
    )
    build_target.add_argument(
        "--diff",
        type=Path,
        default=None,
        help="Diff file for directed build analysis, mounted into build-target containers.",
    ).complete = shtab.FILE
    add_artifact_input_arguments(
        build_target,
        [spec for spec in RUN_ARTIFACT_INPUT_SPECS if spec.name == "bug-candidate"],
    )
    build_target.add_argument(
        "--incremental-build",
        action="store_true",
        default=False,
        help="Snapshot all builder images and the project image after build for fast incremental runs.",
    )
    build_target.add_argument(
        "--coverage",
        action="store_true",
        default=False,
        help="Build an additional coverage-instrumented binary (used by --web-ui at run time).",
    )


def add_run_command(subparsers):
    run = subparsers.add_parser(
        "run", help="Run CRSs against a target using CRS Compose file"
    )
    add_common_arguments(run)
    add_target_arguments(run, require_fuzz_proj=False)
    run.add_argument(
        "--target-harness",
        type=str,
        default=None,
        help=(
            "Specify the target harness to use for the run. "
            "Omit for harness generation or source-level analysis."
        ),
    )
    run.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Maximum run duration in seconds. Gracefully stops all containers when exceeded.",
    )
    run.add_argument(
        "--build-id",
        type=str,
        default=None,
        help="Build identifier to use (default: uses latest build, or generates new if none exists).",
    )
    run.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer to use for the run (overrides compose/project.yaml; default: resolved from additional_env or 'address').",
    )
    run.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Run identifier for this run's artifacts. If not provided, generates timestamp-based id.",
    )
    add_artifact_input_arguments(run, RUN_ARTIFACT_INPUT_SPECS)
    run.add_argument(
        "--diff",
        type=Path,
        default=None,
        help="Diff file for delta-mode analysis, pre-populated into FETCH_DIR before containers start. Accessible via: libCRS fetch diff <local_path>",
    ).complete = shtab.FILE
    run.add_argument(
        "--forward-artifacts",
        type=str,
        nargs="?",
        const="",
        default=None,
        help=(
            "Comma-separated run IDs whose exchange artifacts should be "
            "forwarded into this run before containers start. Pass the flag "
            "with no argument to choose from prior artifact-producing runs "
            "for the same target project."
        ),
    )
    run.add_argument(
        "--early-exit",
        action="store_true",
        default=False,
        help=(
            "Stop run when the first artifact is discovered "
            "(POV, patch, or bug candidate)"
        ),
    )
    run.add_argument(
        "--incremental-build",
        action="store_true",
        default=False,
        help="Snapshot all builder images and the project image after build for fast incremental runs.",
    )
    run.add_argument(
        "--web-ui",
        action="store_true",
        default=False,
        help=(
            "Launch a WebUI dashboard to monitor CRS run status "
            f"(served on port {WEBUI_DEFAULT_PORT})."
        ),
    )


def add_artifacts_command(subparsers):
    artifacts = subparsers.add_parser(
        "artifacts", help="Show directories for run artifacts (JSON output)"
    )
    add_common_arguments(artifacts)
    add_target_resolution_arguments(artifacts, require_fuzz_proj=False)
    artifacts.add_argument(
        "--target-harness",
        type=str,
        required=False,
        default=None,
        help=("Specify the target harness."),
    )
    artifacts.add_argument(
        "--build-id",
        type=str,
        default=None,
        help="Build identifier (default: uses latest build).",
    )
    artifacts.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer used for artifact paths (default: resolved from compose/project.yaml, else 'address').",
    )
    artifacts.add_argument(
        "--run-id",
        type=str,
        required=False,
        default=None,
        help=(
            "Run identifier to resolve artifacts for. If omitted, interactive "
            "selection is used. If provided but not found yet, paths are still "
            "computed deterministically for pre-run resolution."
        ),
    )
    artifacts.add_argument(
        "--latest",
        action="store_true",
        default=False,
        help="Automatically select the most recent run instead of prompting interactively.",
    )


def add_archive_command(subparsers):
    archive = subparsers.add_parser(
        "archive",
        help="Package submitted artifacts from a run into a tarball",
    )
    add_common_arguments(archive)
    add_target_resolution_arguments(archive, require_fuzz_proj=False)
    archive.add_argument(
        "--target-harness",
        type=str,
        required=False,
        default=None,
        help="Target harness name (omit for source-only runs)",
    )
    archive.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer used (default: resolved from compose/project.yaml, else 'address').",
    )
    archive.add_argument(
        "--run-id",
        type=str,
        required=False,
        default=None,
        help="Run identifier to archive artifacts for. If omitted, interactive selection is used.",
    )
    archive.add_argument(
        "--latest",
        action="store_true",
        default=False,
        help="Automatically select the most recent run instead of prompting interactively.",
    )
    archive.add_argument(
        "--out",
        type=str,
        required=True,
        help="Output path for the tarball (e.g. results.tar.gz).",
    ).complete = shtab.FILE
    archive.add_argument(
        "--all",
        dest="include_all",
        action="store_true",
        default=False,
        help="Include all artifacts (exchange dir, logs, shared dirs) in addition to submitted artifacts.",
    )


def add_check_command(subparsers):
    pass


def add_web_ui_command(subparsers):
    web_ui = subparsers.add_parser(
        "web-ui", help="Manage the standalone WebUI monitoring service"
    )
    web_ui_sub = web_ui.add_subparsers(dest="web_ui_action", required=True)
    start = web_ui_sub.add_parser("start", help="Start the WebUI service")
    start.add_argument(
        "--port",
        type=int,
        default=WEBUI_DEFAULT_PORT,
        help=f"Port to expose the WebUI on (default: {WEBUI_DEFAULT_PORT})",
    )
    web_ui_sub.add_parser("stop", help="Stop the WebUI service")
    web_ui_sub.add_parser("status", help="Check if the WebUI service is running")


def _is_webui_running() -> bool:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", WEBUI_CONTAINER_NAME],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def _get_webui_port() -> str | None:
    result = subprocess.run(
        ["docker", "port", WEBUI_CONTAINER_NAME],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def ensure_web_ui_running(port: int = WEBUI_DEFAULT_PORT) -> bool:
    """Build (if needed) and start the standalone WebUI container.

    Idempotent: if the container is already running it is left untouched.
    Shared by the ``web-ui start`` command and the ``run --web-ui`` path so a
    dashboard is reachable as soon as a CRS run begins. Returns True on success.
    """
    console = get_console()
    oss_crs_root = (Path(__file__).parent / "../../../").resolve()
    webui_context = oss_crs_root / "oss-crs-infra" / "webui"
    image_name = f"{WEBUI_CONTAINER_NAME}:latest"

    if _is_webui_running():
        log_success(f"WebUI is already running at http://localhost:{port}")
        return True

    # Remove stopped container if exists
    subprocess.run(
        ["docker", "rm", "-f", WEBUI_CONTAINER_NAME],
        capture_output=True,
    )

    # Build image with spinner
    with console.status("[bold blue]Building WebUI image...", spinner="dots"):
        build_result = subprocess.run(
            ["docker", "build", "-t", image_name, str(webui_context)],
            capture_output=True,
            text=True,
        )
    if build_result.returncode != 0:
        log_error(f"Failed to build WebUI image:\n{build_result.stderr}")
        return False
    log_dim("Image built")

    # Persist run logs on the host so the dashboard survives container
    # restart/recreation. The webui rehydrates its in-memory runs from this
    # directory on startup (see oss-crs-infra/webui/main.py:_rehydrate).
    webui_log_dir = DEFAULT_WORK_DIR / "webui_logs"
    webui_log_dir.mkdir(parents=True, exist_ok=True)

    # Start container with spinner
    with console.status("[bold blue]Starting WebUI container...", spinner="dots"):
        run_result = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                WEBUI_CONTAINER_NAME,
                # Run as the host user (the image defaults to a non-root user)
                # so the container can write to the host-owned /webui_logs bind
                # mount regardless of the image's default UID.
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "--network",
                "host",
                "-e",
                f"WEBUI_PORT={port}",
                "-e",
                "WEBUI_WORKDIR=/workdir",
                "-v",
                f"{webui_log_dir}:/webui_logs",
                # Workdir mounted read-only so the dashboard can list and serve
                # a run's artifact files for download.
                "-v",
                f"{DEFAULT_WORK_DIR}:/workdir:ro",
                "--restart",
                "unless-stopped",
                image_name,
            ],
            capture_output=True,
            text=True,
        )
    if run_result.returncode != 0:
        log_error(f"Failed to start WebUI:\n{run_result.stderr}")
        return False

    log_success(f"WebUI started at [bold]http://localhost:{port}[/bold]")
    return True


def handle_web_ui(args) -> bool:
    console = get_console()

    if args.web_ui_action == "start":
        return ensure_web_ui_running(args.port)

    elif args.web_ui_action == "stop":
        if not _is_webui_running():
            log_warning("WebUI is not running")
            return True

        with console.status("[bold blue]Stopping WebUI...", spinner="dots"):
            subprocess.run(
                ["docker", "rm", "-f", WEBUI_CONTAINER_NAME],
                capture_output=True,
            )
        log_success("WebUI stopped")
        return True

    elif args.web_ui_action == "status":
        if _is_webui_running():
            port_info = _get_webui_port()
            console.print(
                "[green]\u2713[/green] WebUI is [bold green]running[/bold green]"
                + (f"  [dim]{port_info}[/dim]" if port_info else "")
            )
        else:
            console.print("[dim]\u25cb[/dim] WebUI is [dim]not running[/dim]")
        return True

    return False


def add_export_command(subparsers):
    export = subparsers.add_parser(
        "export",
        help="Bundle prepared images and CRS source into a tarball",
    )
    add_common_arguments(export)
    export.add_argument(
        "--out",
        type=str,
        required=True,
        help="Output path for the bundle (e.g. prepared.tar).",
    ).complete = shtab.FILE


def add_import_command(subparsers):
    import_parser = subparsers.add_parser(
        "import",
        help="Restore prepared images and CRS source from a bundle",
    )
    import_parser.add_argument(
        "--in",
        dest="in_path",
        type=str,
        required=True,
        help="Path to the bundle produced by 'export' (e.g. prepared.tar).",
    ).complete = shtab.FILE
    import_parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help="Working directory for CRS Compose operations",
    ).complete = shtab.DIRECTORY


def add_gen_compose_command(subparsers):
    gen_compose = subparsers.add_parser(
        "gen-compose",
        help="Generate a compose file from an example with optional resource overrides",
    )
    gen_compose.add_argument(
        "--example",
        type=str,
        required=True,
        choices=_available_examples(),
        help="Example name (resolves to example/<name>/compose.yaml)",
    )
    gen_compose.add_argument(
        "--cpus",
        type=str,
        default=None,
        help="CPU pool to allocate (e.g., '0-15' or '1-4,10-13'). "
        "Scales existing template allocations proportionally.",
    )
    gen_compose.add_argument(
        "--memory",
        type=str,
        default=None,
        help="Total memory to distribute (e.g., '64G'). "
        "Scales existing template allocations proportionally.",
    )
    gen_compose.add_argument(
        "--litellm-external",
        nargs=2,
        metavar=("URL_ENV", "KEY_ENV"),
        default=None,
        help="Set litellm to external mode with env var names for URL and API key "
        "(e.g., --litellm-external AIXCC_LITELLM_HOSTNAME LITELLM_KEY)",
    )
    gen_compose.add_argument(
        "--litellm-proxy",
        nargs="+",
        metavar="ARG",
        default=None,
        help="Override litellm config env vars to route through a proxy. "
        "Format: KEY_ENV PROVIDERS [BASE_URL_ENV]. "
        "PROVIDERS is a comma-separated list (e.g., openai,anthropic,gemini). "
        "Example: --litellm-proxy MY_KEY openai,anthropic MY_BASE",
    )
    gen_compose.add_argument(
        "--compose-output",
        type=Path,
        required=True,
        help="Path to write the generated compose file",
    ).complete = shtab.FILE


def _resolve_source_only(args, crs_compose) -> bool:
    """Source-only iff no --target-harness, no --fuzz-proj-path, and the
    composition contains no harness-generation CRSs."""
    if args.target_harness is not None or args.target_proj_path is not None:
        return False
    return not any(crs.config.is_harness_gen for crs in crs_compose.crs_list)


def init_target_from_args(
    args, *, source_only: bool = False, require_source_dir: bool = False
) -> Target:
    target_harness = args.target_harness if hasattr(args, "target_harness") else None
    target_proj_path = getattr(args, "target_proj_path", None)
    target_repo_path = getattr(args, "target_repo_path", None)
    if source_only:
        if target_repo_path is None:
            raise ValueError(
                "--target-source-path is required when --target-harness is omitted"
            )
        if require_source_dir and not target_repo_path.is_dir():
            raise ValueError(
                f"--target-source-path must be an existing directory: {target_repo_path}"
            )
        if target_proj_path is None:
            target_proj_path = target_repo_path
    elif target_proj_path is None:
        raise ValueError("--fuzz-proj-path or --target-source-path is required")
    return Target(
        args.work_dir,
        target_proj_path,
        target_repo_path,
        target_harness,
        source_only=source_only,
    )


def _handle_gen_compose(args) -> bool:
    """Handle the gen-compose command."""
    import yaml
    from ..cpuset import parse_cpuset, scale_cpusets, default_cpu_allocation
    from ..memory import parse_memory, scale_memory, default_memory_allocation

    # 1. Resolve template from example name
    example_dir = Path(__file__).resolve().parents[3] / "example" / args.example
    template_path = example_dir / "compose.yaml"
    if not template_path.exists():
        available = sorted(
            d.name
            for d in (Path(__file__).resolve().parents[3] / "example").iterdir()
            if d.is_dir() and (d / "compose.yaml").exists()
        )
        raise ValueError(
            f"Example '{args.example}' not found at {template_path}\n"
            f"Available examples: {', '.join(available)}"
        )

    # 2. Load as raw dict
    with open(template_path) as f:
        data = yaml.safe_load(f)

    reserved_keys = {"run_env", "docker_registry", "oss_crs_infra", "llm_config"}
    crs_names = [k for k in data if k not in reserved_keys]
    infra = data.get("oss_crs_infra", {})

    # 3. CPU handling
    has_cpusets = "cpuset" in infra or any(
        "cpuset" in data.get(n, {}) for n in crs_names
    )

    if args.cpus:
        parse_cpuset(args.cpus)  # validate format
        if has_cpusets:
            # Scale existing allocations proportionally
            allocations = {}
            allocations["oss_crs_infra"] = len(parse_cpuset(infra.get("cpuset", "0")))
            for name in crs_names:
                entry = data.get(name, {})
                allocations[name] = len(parse_cpuset(entry.get("cpuset", "0")))
            scaled = scale_cpusets(allocations, args.cpus)
        else:
            # No cpusets in template — use default allocation
            scaled = default_cpu_allocation(crs_names, args.cpus)

        # Apply scaled cpusets to data
        infra["cpuset"] = scaled["oss_crs_infra"]
        data["oss_crs_infra"] = infra
        for name in crs_names:
            if name in scaled:
                if not isinstance(data.get(name), dict):
                    data[name] = {}
                data[name]["cpuset"] = scaled[name]
    elif not has_cpusets:
        raise ValueError(
            "Template has no cpuset allocations and --cpus was not provided. "
            "Use --cpus to specify a CPU pool."
        )

    # 4. Memory handling
    has_memory = "memory" in infra or any(
        "memory" in data.get(n, {}) for n in crs_names
    )

    if args.memory:
        parse_memory(args.memory)  # validate format
        if has_memory:
            mem_allocations = {}
            mem_allocations["oss_crs_infra"] = infra.get("memory", "1G")
            for name in crs_names:
                entry = data.get(name, {})
                mem_allocations[name] = entry.get("memory", "1G")
            scaled_mem = scale_memory(mem_allocations, args.memory)
        else:
            scaled_mem = default_memory_allocation(crs_names, args.memory)

        infra["memory"] = scaled_mem["oss_crs_infra"]
        data["oss_crs_infra"] = infra
        for name in crs_names:
            if name in scaled_mem:
                if not isinstance(data.get(name), dict):
                    data[name] = {}
                data[name]["memory"] = scaled_mem[name]

    # 5. LiteLLM external override
    if args.litellm_external:
        url_env, key_env = args.litellm_external
        data["llm_config"] = {
            "litellm": {
                "mode": "external",
                "model_check": False,
                "external": {
                    "url_env": url_env,
                    "key_env": key_env,
                },
            }
        }

    # 5b. LiteLLM proxy override (rewrites env vars in litellm config)
    if args.litellm_proxy:
        from ..llm import apply_litellm_proxy_to_file, validate_providers

        proxy_args = args.litellm_proxy
        if len(proxy_args) < 2 or len(proxy_args) > 3:
            raise ValueError(
                "--litellm-proxy requires 2 or 3 arguments: KEY_ENV PROVIDERS [BASE_URL_ENV]"
            )
        proxy_key_env = proxy_args[0]
        providers_str = proxy_args[1]
        proxy_base_url_env = proxy_args[2] if len(proxy_args) == 3 else None

        providers = [p.strip() for p in providers_str.split(",")]
        validate_providers(providers)

        # Resolve the litellm config path from the compose data
        litellm_config_path = _resolve_litellm_config_path(data, example_dir)
        if litellm_config_path is None:
            raise ValueError(
                "--litellm-proxy requires a litellm config. "
                "The example has no llm_config with internal mode config_path."
            )

        if apply_litellm_proxy_to_file(
            litellm_config_path, proxy_key_env, proxy_base_url_env, providers
        ):
            print(f"Updated litellm config: {litellm_config_path}")
        else:
            print(f"No changes needed: {litellm_config_path}")

    # 6. Validate through CRSComposeConfig and write output
    config = CRSComposeConfig.from_dict(data)
    config.to_yaml_file(args.compose_output)
    print(f"Generated compose file: {args.compose_output}")
    return True


def _resolve_litellm_config_path(data: dict, example_dir: Path) -> "Path | None":
    """Resolve the litellm config file path from compose data.

    Looks at llm_config.litellm.internal.config_path. If it's a relative path,
    resolves it relative to the repo root (parent of example_dir's parent).
    Falls back to the default bundled config if no config_path is specified.
    """
    from ..llm import DEFAULT_LITELLM_CONFIG_PATH

    llm_config = data.get("llm_config")
    if llm_config is None:
        return None

    litellm = llm_config.get("litellm", {})
    if litellm.get("mode") != "internal":
        return None

    internal = litellm.get("internal", {})
    config_path = internal.get("config_path") if internal else None

    if config_path is None:
        return DEFAULT_LITELLM_CONFIG_PATH

    path = Path(config_path)
    if not path.is_absolute():
        # config_path in examples is relative to repo root (e.g. ./example/foo/litellm-config.yaml)
        repo_root = (
            example_dir.parents[0].parent
            if "example" in example_dir.parts
            else example_dir
        )
        # Walk up from example_dir to find repo root (directory containing "example/")
        repo_root = Path(__file__).resolve().parents[3]
        path = (repo_root / config_path).resolve()

    return path


def _warn_deprecated_cli_aliases(argv: list[str]) -> None:
    for legacy, preferred in DEPRECATED_FLAGS.items():
        if legacy in argv:
            print(
                (
                    f"Warning: {legacy} is deprecated and will be removed in a "
                    f"future minor release. Use {preferred} instead."
                ),
                file=sys.stderr,
            )


def _sigterm_handler(signum, frame):
    """Convert SIGTERM into KeyboardInterrupt so cleanup tasks can run."""
    raise KeyboardInterrupt("SIGTERM received")


def add_completion_command(subparsers) -> None:
    """Register the `completion` subcommand for shell completion generation."""
    completion = subparsers.add_parser(
        "completion", help="Generate shell completion scripts"
    )
    completion.add_argument(
        "shell",
        choices=["bash", "zsh", "fish"],
        help="Shell to generate completions for",
    )


def _handle_completion(parser: argparse.ArgumentParser, args) -> bool:
    """Generate and print shell completion script for the given shell."""
    shell = args.shell
    try:
        script = shtab.complete(parser, shell=shell)
    except Exception as exc:  # pragma: no cover - defensive
        print(
            f"Error: failed to generate completions for {shell}: {exc}",
            file=sys.stderr,
        )
        return False
    print(script)
    return True


def cli() -> bool | int:
    signal.signal(signal.SIGTERM, _sigterm_handler)
    parser = argparse.ArgumentParser(
        prog="oss-crs", description="OSS-CRS: Cyber Reasoning System orchestration CLI"
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, help="Command to run"
    )
    add_prepare_command(subparsers)
    add_build_target_command(subparsers)
    add_run_command(subparsers)
    add_artifacts_command(subparsers)
    add_archive_command(subparsers)
    add_check_command(subparsers)
    add_export_command(subparsers)
    add_import_command(subparsers)
    add_gen_compose_command(subparsers)
    add_clean_command(subparsers, add_common_arguments, add_target_arguments)
    add_setup_command(subparsers)
    add_web_ui_command(subparsers)
    add_list_harnesses_command(subparsers, DEFAULT_WORK_DIR)
    add_completion_command(subparsers)

    argv = sys.argv[1:]
    _warn_deprecated_cli_aliases(argv)
    args, unknown_args = parser.parse_known_args(argv)

    # Handle completion before any side effects (load_dotenv, docker, etc.)
    if args.command == "completion":
        return _handle_completion(parser, args)

    load_dotenv()
    # The artifacts and archive commands are designed to be called with
    # extra args (e.g. forwarding all run args). Other commands treat
    # unknowns as errors.
    if unknown_args and args.command not in ("artifacts", "archive"):
        parser.error(f"unrecognized arguments: {' '.join(unknown_args)}")

    # Handle commands that don't need a compose file
    if args.command == "setup":
        return handle_setup(args)
    if args.command == "web-ui":
        return handle_web_ui(args)

    # Resolve all Path arguments to absolute paths so that relative paths
    # (e.g., --fuzz-proj-path ../ghostscript) work regardless of cwd.
    for key, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, key, value.expanduser().resolve())

    if args.command == "list-harnesses":
        return handle_list_harnesses(args)

    # Handle gen-compose early - it doesn't need CRSCompose initialization
    if args.command == "gen-compose":
        try:
            return _handle_gen_compose(args)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            return False
        except Exception as e:
            print(f"Error: Failed to generate compose: {e}", file=sys.stderr)
            return False

    # Handle clean early - it manages its own CRSCompose initialization
    if args.command == "clean":
        return handle_clean(args)

    # Handle import early - it must NOT clone CRS repos (the bundle carries the
    # source), so it derives the work-dir itself instead of building a CRSCompose.
    if args.command == "import":
        return handle_import(args)

    # Skip CRS repo init for commands that don't need it
    skip_crs_init = args.command in ("artifacts", "archive")
    crs_compose = CRSCompose.from_yaml_file(
        args.compose_file,
        args.work_dir,
        skip_crs_init=skip_crs_init,
        offline=args.offline,
        extra_ca_certs=args.extra_ca_certs,
    )

    if args.command == "prepare":
        if not crs_compose.prepare(publish=args.publish, no_pull=args.no_pull):
            return False
    elif args.command == "build-target":
        try:
            target = init_target_from_args(args)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return False
        build_artifact_inputs = collect_artifact_inputs_from_args(
            args,
            [spec for spec in RUN_ARTIFACT_INPUT_SPECS if spec.name == "bug-candidate"],
        )
        bug_candidate_input = build_artifact_inputs.get(
            "bug-candidate", ArtifactInput()
        )
        artifact_error = CRSCompose._validate_artifact_inputs(build_artifact_inputs)
        if artifact_error:
            print(artifact_error)
            return False
        if not crs_compose.build_target(
            target,
            build_id=args.build_id,
            sanitizer=args.sanitizer,
            bug_candidate=bug_candidate_input.file,
            bug_candidate_dir=bug_candidate_input.directory,
            diff=args.diff,
            incremental_build=args.incremental_build,
            coverage=args.coverage,
        ):
            return False
    elif args.command == "run":
        source_only = _resolve_source_only(args, crs_compose)
        try:
            target = init_target_from_args(
                args, source_only=source_only, require_source_dir=source_only
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return False
        if source_only and args.web_ui:
            print("Error: --web-ui requires --target-harness", file=sys.stderr)
            return False
        if args.timeout is not None:
            crs_compose.set_deadline(time.monotonic() + args.timeout)
        artifact_inputs = collect_artifact_inputs_from_args(
            args,
            RUN_ARTIFACT_INPUT_SPECS,
        )
        prompt_forward_artifacts = False
        forward_artifacts = None
        if args.forward_artifacts is not None:
            if args.forward_artifacts == "":
                prompt_forward_artifacts = True
            else:
                forward_artifacts = [
                    item.strip()
                    for item in args.forward_artifacts.split(",")
                    if item.strip()
                ]
        if args.web_ui:
            # Bring up the dashboard server before the run starts so it is
            # reachable as soon as the publisher sidecar begins pushing metrics.
            # A failure here is non-fatal: the publisher falls back to writing
            # JSONL metrics under the run's webui_logs dir, so the run proceeds.
            if not ensure_web_ui_running():
                log_warning(
                    "Could not start WebUI server; run will continue and metrics "
                    "will be logged to the run's webui_logs directory."
                )
        run_rc = crs_compose.run(
            target,
            run_id=args.run_id,
            build_id=args.build_id,
            sanitizer=args.sanitizer,
            diff=args.diff,
            artifact_inputs=artifact_inputs,
            forward_artifacts=forward_artifacts,
            prompt_forward_artifacts=prompt_forward_artifacts,
            early_exit=args.early_exit,
            incremental_build=args.incremental_build,
            web_ui=args.web_ui,
        )
        if run_rc != 0:
            return run_rc
    elif args.command == "artifacts":
        source_only = _resolve_source_only(args, crs_compose)
        try:
            target = init_target_from_args(args, source_only=source_only)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return False
        return handle_artifacts(
            args,
            crs_compose,
            target,
            source_only=source_only,
            unharnessed=args.target_harness is None,
        )
    elif args.command == "archive":
        source_only = _resolve_source_only(args, crs_compose)
        try:
            target = init_target_from_args(args, source_only=source_only)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return False
        return handle_archive(
            args, crs_compose, target, unharnessed=args.target_harness is None
        )
    elif args.command == "export":
        return handle_export(args, crs_compose)
    elif args.command == "check":
        pass
    return True


def main() -> int:
    rc = cli()
    if isinstance(rc, bool):
        return 0 if rc else 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
