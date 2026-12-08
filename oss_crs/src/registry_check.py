# SPDX-License-Identifier: MIT
"""Validate the CRS registry (``registry/*.yaml``).

Offline checks look only at the registry files and any ``local_path`` CRS
directories they point to. ``--online`` additionally checks every ``url``
entry against its repository: the ref exists as a branch or tag, and the
``oss-crs/crs.yaml`` at that ref is valid and declares the same types.

Usage::

    uv run python -m oss_crs.src.registry_check            # offline
    uv run python -m oss_crs.src.registry_check --online   # also fetch
    uv run python -m oss_crs.src.registry_check --online registry/foo.yaml
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import ValidationError

from .config.crs import CRSConfig, CRSType
from .config.crs_compose import (
    CRS_ENTRY_NAME_RE,
    REGISTRY_DIR,
    REPO_ROOT,
    CRSSource,
    resolve_registry_local_path,
)

CRS_YAML_PATH = Path("oss-crs") / "crs.yaml"
ALLOWED_KEYS = {"name", "description", "type", "source"}
VALID_TYPES = {t.value for t in CRSType}
GIT_TIMEOUT = 120


@dataclass(frozen=True)
class Problem:
    file: str
    message: str

    def __str__(self) -> str:
        return f"{self.file}: {self.message}"


def _rel(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _validation_lines(exc: ValidationError) -> list[str]:
    lines = []
    for err in exc.errors():
        where = ".".join(str(p) for p in err.get("loc", ()))
        msg = err.get("msg", "invalid value")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        lines.append(f"{where}: {msg}" if where else msg)
    return lines


def _declared_types(data: dict) -> list[str]:
    value = data.get("type")
    return value if isinstance(value, list) else []


def check_crs_yaml(crs_yaml: Path, registry_types: list[str]) -> list[str]:
    """Problems with a CRS's own ``oss-crs/crs.yaml`` (messages only)."""
    if not crs_yaml.is_file():
        return [f"{CRS_YAML_PATH} not found"]
    try:
        config = CRSConfig.from_yaml_file(crs_yaml)
    except ValidationError as e:
        return [f"{CRS_YAML_PATH} is invalid: {line}" for line in _validation_lines(e)]
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as e:
        return [f"{CRS_YAML_PATH} could not be loaded: {e}"]
    crs_types = sorted(t.value for t in config.type)
    if registry_types and sorted(registry_types) != crs_types:
        return [
            f"type {sorted(registry_types)} does not match {CRS_YAML_PATH} "
            f"type {crs_types}"
        ]
    return []


def check_entry(path: Path, data: Any, repo_root: Path = REPO_ROOT) -> list[str]:
    """Offline problems with one registry file (messages only)."""
    if not isinstance(data, dict):
        return ["must be a YAML mapping"]
    problems: list[str] = []

    unknown = sorted(set(data) - ALLOWED_KEYS)
    if unknown:
        problems.append(
            f"unknown key(s) {', '.join(unknown)}; allowed: "
            f"{', '.join(sorted(ALLOWED_KEYS))}"
        )

    name = data.get("name")
    if not isinstance(name, str) or not name:
        problems.append("'name' is required")
    elif name != path.stem:
        problems.append(
            f"'name' is {name!r} but the file is {path.name}; they must match "
            "because compose files look entries up by file name"
        )
    if not CRS_ENTRY_NAME_RE.fullmatch(path.stem):
        problems.append(
            "file name is not a valid CRS entry name (letters, digits, '-' and "
            "'_', starting with a letter or digit)"
        )

    description = data.get("description")
    if description is not None and not isinstance(description, str):
        problems.append("'description' must be a string")

    types = data.get("type")
    if not isinstance(types, list) or not types:
        problems.append("'type' must be a non-empty list")
    else:
        bad = [t for t in types if t not in VALID_TYPES]
        if bad:
            problems.append(
                f"unknown type(s) {bad}; valid: {', '.join(sorted(VALID_TYPES))}"
            )
        if len(set(map(str, types))) != len(types):
            problems.append("'type' lists a type more than once")

    source_data = data.get("source")
    if not isinstance(source_data, dict):
        problems.append("'source' is required and must be a mapping")
        return problems
    try:
        source = CRSSource(**source_data)
    except ValidationError as e:
        problems.extend(f"source: {line}" for line in _validation_lines(e))
        return problems
    except TypeError as e:
        problems.append(f"source: {e}")
        return problems

    if source.local_path is not None:
        if Path(source.local_path).expanduser().is_absolute():
            problems.append(
                "source.local_path must be relative to the repository root, "
                "not an absolute path"
            )
            return problems
        crs_dir = resolve_registry_local_path(source.local_path, repo_root)
        if not crs_dir.is_dir():
            problems.append(f"source.local_path does not exist: {crs_dir}")
            return problems
        problems.extend(check_crs_yaml(crs_dir / CRS_YAML_PATH, _declared_types(data)))
    return problems


def load_registry(registry_dir: Path) -> list[tuple[Path, Any, Optional[str]]]:
    """Return ``(path, data, load_error)`` for every registry file."""
    entries = []
    for path in sorted(registry_dir.glob("*.yaml")) + sorted(
        registry_dir.glob("*.yml")
    ):
        try:
            entries.append((path, yaml.safe_load(path.read_text()), None))
        except (OSError, yaml.YAMLError) as e:
            entries.append((path, None, f"could not be parsed: {e}"))
    return entries


def check_registry(
    registry_dir: Path = REGISTRY_DIR, repo_root: Path = REPO_ROOT
) -> list[Problem]:
    """Offline checks for every registry file, plus cross-file checks."""
    problems: list[Problem] = []
    names: dict[str, list[str]] = defaultdict(list)
    for path, data, error in load_registry(registry_dir):
        label = _rel(path, repo_root)
        if path.suffix == ".yml":
            problems.append(
                Problem(label, "use the .yaml extension; .yml files are not looked up")
            )
        if error:
            problems.append(Problem(label, error))
            continue
        problems.extend(Problem(label, m) for m in check_entry(path, data, repo_root))
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            names[data["name"]].append(path.name)
    for name, files in sorted(names.items()):
        if len(files) > 1:
            problems.append(
                Problem(
                    "registry",
                    f"name {name!r} is used by more than one entry: {', '.join(files)}",
                )
            )
    return problems


# ---------------------------------------------------------------------------
# Online checks
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
        env=env,
        check=False,
    )


def _last_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return lines[-1] if lines else "no output"


def remote_ref_exists(url: str, ref: str) -> tuple[bool, Optional[str]]:
    """Whether *ref* is a branch or tag of *url*; ``(False, error)`` if unreachable.

    ``oss-crs prepare`` clones with ``git clone --branch <ref>``, which accepts
    only branch and tag names, so commit SHAs are not accepted here either.
    """
    result = _git(["ls-remote", "--heads", "--tags", url])
    if result.returncode != 0:
        return False, _last_line(result.stderr)
    wanted = {f"refs/heads/{ref}", f"refs/tags/{ref}"}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1] in wanted:
            return True, None
    return False, None


def fetch_crs_yaml(url: str, ref: str, dest: Path) -> tuple[Optional[Path], str]:
    """Fetch only ``oss-crs/crs.yaml`` at *ref*; returns ``(path, error)``."""
    clone = _git(
        [
            "clone",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "--sparse",
            "--branch",
            ref,
            url,
            str(dest),
        ]
    )
    if clone.returncode != 0:
        return None, f"clone failed: {_last_line(clone.stderr)}"
    sparse = _git(["sparse-checkout", "set", "--no-cone", f"/{CRS_YAML_PATH}"], dest)
    if sparse.returncode != 0:
        return None, f"sparse checkout failed: {_last_line(sparse.stderr)}"
    return dest / CRS_YAML_PATH, ""


def check_entry_online(path: Path, data: Any, work_dir: Path) -> list[str]:
    """Remote problems for a ``url`` entry; no-op for ``local_path`` entries."""
    if not isinstance(data, dict) or not isinstance(data.get("source"), dict):
        return []
    url = data["source"].get("url")
    ref = data["source"].get("ref")
    if not isinstance(url, str) or not isinstance(ref, str):
        return []
    exists, error = remote_ref_exists(url, ref)
    if error:
        return [f"cannot reach {url}: {error}"]
    if not exists:
        return [f"ref {ref!r} is not a branch or tag of {url}"]
    crs_yaml, error = fetch_crs_yaml(url, ref, work_dir / path.stem)
    if crs_yaml is None:
        return [f"{url}@{ref}: {error}"]
    return [
        f"{url}@{ref}: {message}"
        for message in check_crs_yaml(crs_yaml, _declared_types(data))
    ]


def check_registry_online(
    registry_dir: Path = REGISTRY_DIR,
    only: Optional[list[Path]] = None,
    repo_root: Path = REPO_ROOT,
) -> list[Problem]:
    selected = {p.resolve() for p in only} if only else None
    problems: list[Problem] = []
    with tempfile.TemporaryDirectory(prefix="oss-crs-registry-") as tmp:
        for path, data, error in load_registry(registry_dir):
            if error or (selected is not None and path.resolve() not in selected):
                continue
            label = _rel(path, repo_root)
            try:
                messages = check_entry_online(path, data, Path(tmp))
            except subprocess.TimeoutExpired:
                messages = [f"git timed out after {GIT_TIMEOUT}s"]
            problems.extend(Problem(label, m) for m in messages)
    return problems


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m oss_crs.src.registry_check",
        description="Validate CRS registry entries (registry/*.yaml).",
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Limit the online checks to these registry files",
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="Also check each url entry's ref and oss-crs/crs.yaml remotely",
    )
    parser.add_argument(
        "--registry-dir",
        type=Path,
        default=REGISTRY_DIR,
        help="Registry directory (default: the repository's registry/)",
    )
    args = parser.parse_args(argv)
    registry_dir = args.registry_dir.resolve()
    repo_root = registry_dir.parent

    problems = check_registry(registry_dir, repo_root)
    if args.online:
        files = [f for f in args.files if f.suffix in (".yaml", ".yml")]
        if args.files and not files:
            print("No registry files to check online.")
        else:
            problems += check_registry_online(registry_dir, files or None, repo_root)

    count = len(load_registry(registry_dir))
    for problem in problems:
        print(f"error: {problem}")
    mode = "offline and online" if args.online else "offline"
    if problems:
        print(f"{len(problems)} problem(s) in {count} registry entries ({mode})")
        return 1
    print(f"All {count} registry entries passed ({mode} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
