# SPDX-License-Identifier: MIT
"""``oss-crs config``: validate compose files and print the merged result.

Useful with override files (``--compose-file base.yaml --compose-file
local.yaml``) to see exactly what OSS-CRS will run with, and to check whether
an override changes the work directory (``--hash``).
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import yaml

from ..config.compose_merge import (
    ComposeMergeError,
    describe_sources,
    load_compose_files,
)
from ..config.crs_compose import CRSComposeConfig


def add_config_command(subparsers, compose_file_help: str) -> None:
    parser = subparsers.add_parser(
        "config",
        help="Validate compose file(s) and print the merged configuration",
        description=(
            "Merge the given compose files in order, validate the result and "
            "print it. Nothing is cloned, built or started."
        ),
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        required=True,
        action="append",
        help=compose_file_help,
    )
    parser.add_argument(
        "--format",
        choices=("yaml", "json"),
        default="yaml",
        help="Output format (default: yaml)",
    )
    parser.add_argument(
        "--resolved",
        action="store_true",
        help=(
            "Print the validated configuration, with registry sources filled "
            "in and paths normalized, instead of the merged input"
        ),
    )
    parser.add_argument(
        "--hash",
        action="store_true",
        help=(
            "Print only the compose hash, which names the work directory "
            "(<work-dir>/crs_compose/<hash>)"
        ),
    )


def render(data: dict, fmt: str) -> str:
    if fmt == "json":
        return json.dumps(data, indent=2) + "\n"
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False)


def handle_config(args) -> bool:
    paths: list[Path] = list(args.compose_file)
    try:
        merged = load_compose_files(paths)
    except ComposeMergeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return False

    try:
        config = CRSComposeConfig.from_dict(copy.deepcopy(merged))
    except ValueError as exc:  # pydantic.ValidationError is a ValueError
        print(
            f"Error: invalid compose configuration from {describe_sources(paths)}:\n"
            f"{exc}",
            file=sys.stderr,
        )
        return False

    if args.hash:
        print(config.md5_hash())
        return True

    data = config.to_dict() if args.resolved else merged
    sys.stdout.write(render(data, args.format))
    return True
