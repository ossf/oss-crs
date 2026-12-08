# SPDX-License-Identifier: MIT
"""``oss-crs doctor``: check that this host can run OSS-CRS.

Read-only: it runs ``docker info``/``version``/``inspect`` style commands and
reads a few kernel settings, but never changes configuration, pulls images,
starts containers, or creates the work directory.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

OK = "ok"
INFO = "info"
WARNING = "warning"
FAIL = "fail"

GIB = 1024**3
# docs/faq-macos.md recommends giving Docker at least this much.
MIN_DOCKER_CPUS = 8
MIN_DOCKER_MEMORY = 16 * GIB
DISK_WARN_BYTES = 50 * GIB
DISK_FAIL_BYTES = 10 * GIB
# Each libCRS register-submit-dir watcher holds an inotify instance; the
# kernel default of 128 is exhausted by parallel runs (issue #130).
MIN_INOTIFY_INSTANCES = 1024
INOTIFY_INSTANCES_PATH = "/proc/sys/fs/inotify/max_user_instances"
COMMAND_TIMEOUT = 20


@dataclass
class DoctorCheck:
    name: str
    status: str
    detail: str
    hint: Optional[str] = None


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def first_error_line(self) -> str:
        text = (self.stderr or self.stdout).strip()
        return text.splitlines()[0] if text else f"exit code {self.returncode}"


class HostProbe:
    """Everything doctor reads from the host, so tests can substitute it."""

    def which(self, name: str) -> Optional[str]:
        return shutil.which(name)

    def run(self, cmd: list[str]) -> Optional[CommandResult]:
        """Run *cmd*; ``None`` if it cannot be started or times out."""
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=COMMAND_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return CommandResult(result.returncode, result.stdout, result.stderr)

    def system(self) -> str:
        return platform.system()

    def machine(self) -> str:
        return platform.machine()

    def disk_free(self, path: Path) -> Optional[int]:
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None

    def exists(self, path: Path) -> bool:
        return path.exists()

    def writable(self, path: Path) -> bool:
        return os.access(path, os.W_OK)

    def read_text(self, path: str) -> Optional[str]:
        try:
            return Path(path).read_text()
        except OSError:
            return None

    def cgroup_parent(self) -> tuple[bool, str]:
        from ..cgroup import check_cgroup_parent_available

        return check_cgroup_parent_available()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gib(num: int) -> str:
    return f"{num / GIB:.1f} GiB"


def _is_arm(arch: str) -> bool:
    return arch.lower() in ("arm64", "aarch64")


def _parse_version(text: str) -> Optional[tuple[int, ...]]:
    match = re.search(r"v?(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def _nearest_existing(path: Path) -> Path:
    path = path.expanduser().absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_docker(probe: HostProbe) -> tuple[list[DoctorCheck], Optional[dict]]:
    """Docker CLI and daemon. Returns the parsed ``docker info`` on success."""
    if probe.which("docker") is None:
        return [
            DoctorCheck(
                "docker",
                FAIL,
                "docker not found on PATH",
                "Install Docker Engine (Linux) or Docker Desktop (macOS).",
            )
        ], None

    result = probe.run(["docker", "info", "--format", "{{json .}}"])
    if result is None:
        return [
            DoctorCheck(
                "docker",
                FAIL,
                "`docker info` did not respond",
                "Check that the Docker daemon is running and not hung.",
            )
        ], None

    info: dict[str, Any] = {}
    try:
        parsed = json.loads(result.stdout or "{}")
        if isinstance(parsed, dict):
            info = parsed
    except json.JSONDecodeError:
        pass
    server_errors = info.get("ServerErrors") or []
    if result.returncode != 0 or server_errors or not info.get("ServerVersion"):
        reason = server_errors[0] if server_errors else result.first_error_line
        return [
            DoctorCheck(
                "docker",
                FAIL,
                f"cannot reach the Docker daemon: {reason}",
                "Start Docker (Docker Desktop, Colima, or `sudo systemctl start "
                "docker`); `docker context ls` shows which daemon is selected.",
            )
        ], None

    where = info.get("OperatingSystem") or info.get("Name") or "unknown host"
    return [
        DoctorCheck("docker", OK, f"Docker {info['ServerVersion']} on {where}")
    ], info


def check_compose(probe: HostProbe) -> DoctorCheck:
    result = probe.run(["docker", "compose", "version", "--short"])
    if result is None or result.returncode != 0:
        return DoctorCheck(
            "compose",
            FAIL,
            "the Docker Compose v2 plugin (`docker compose`) is not available",
            "Install the docker-compose-plugin package, or use Docker Desktop.",
        )
    version = _parse_version(result.stdout)
    shown = result.stdout.strip()
    if version is None:
        return DoctorCheck("compose", WARNING, f"unrecognized version: {shown!r}")
    if version[0] < 2:
        return DoctorCheck(
            "compose",
            FAIL,
            f"Docker Compose {shown} is too old; OSS-CRS needs v2",
            "Upgrade to the Docker Compose v2 plugin.",
        )
    return DoctorCheck("compose", OK, f"Docker Compose {shown}")


def check_buildx(probe: HostProbe) -> DoctorCheck:
    result = probe.run(["docker", "buildx", "version"])
    if result is None or result.returncode != 0:
        return DoctorCheck(
            "buildx",
            FAIL,
            "docker buildx is not available (needed by `oss-crs prepare`)",
            "Install the docker-buildx-plugin package, or use Docker Desktop.",
        )
    version_text = result.stdout.strip().split()
    version = version_text[1] if len(version_text) > 1 else result.stdout.strip()

    inspect = probe.run(["docker", "buildx", "inspect"])
    driver = None
    if inspect is not None and inspect.returncode == 0:
        match = re.search(r"^Driver:\s*(\S+)", inspect.stdout, re.MULTILINE)
        driver = match.group(1) if match else None
    if driver is None:
        return DoctorCheck(
            "buildx", WARNING, f"buildx {version}; could not read the active driver"
        )
    if driver != "docker":
        return DoctorCheck(
            "buildx",
            WARNING,
            f"buildx {version} uses the '{driver}' driver; OSS-CRS expects built "
            "images in the local image store, which the 'docker' driver provides "
            "(see issue #142)",
            "`docker buildx ls` lists builders; switch with `docker buildx use "
            "<builder>` to one whose driver is 'docker'.",
        )
    return DoctorCheck("buildx", OK, f"buildx {version} (driver: docker)")


def check_architecture(probe: HostProbe, info: Optional[dict]) -> DoctorCheck:
    host = probe.machine()
    daemon = (info or {}).get("Architecture") or ""
    arch = daemon or host
    shown = f"daemon {daemon}, host {host}" if daemon else f"host {host}"
    if _is_arm(arch):
        hint = "Use Rosetta emulation; QEMU is unstable for sanitizer builds."
        if probe.system() == "Darwin":
            hint += " See docs/faq-macos.md."
        return DoctorCheck(
            "architecture",
            WARNING,
            f"{shown}: targets default to x86_64, so their images run under "
            "amd64 emulation",
            hint,
        )
    return DoctorCheck("architecture", OK, shown)


def check_docker_resources(info: dict) -> DoctorCheck:
    cpus = info.get("NCPU")
    memory = info.get("MemTotal")
    if not isinstance(cpus, int) or not isinstance(memory, int):
        return DoctorCheck(
            "docker-resources", WARNING, "docker info did not report CPUs/memory"
        )
    detail = f"Docker can use {cpus} CPUs and {_gib(memory)} of memory"
    if cpus < MIN_DOCKER_CPUS or memory < MIN_DOCKER_MEMORY:
        return DoctorCheck(
            "docker-resources",
            WARNING,
            f"{detail}; at least {MIN_DOCKER_CPUS} CPUs and "
            f"{_gib(MIN_DOCKER_MEMORY)} are recommended",
            "Raise the limits in Docker Desktop/Colima settings, or lower "
            "cpuset and memory in the compose file (`oss-crs gen-compose "
            "--cpus ... --memory ...`).",
        )
    return DoctorCheck("docker-resources", OK, detail)


def check_cgroups(probe: HostProbe, info: Optional[dict]) -> DoctorCheck:
    if probe.system() != "Linux":
        return DoctorCheck(
            "cgroups",
            INFO,
            "cgroup-parent mode needs a Linux host; each container gets its "
            "own cpuset and mem_limit instead of a shared per-CRS limit",
            "If containers fail with 'Requested CPUs are not available', "
            "remove or shrink the cpuset lines (see docs/faq-macos.md).",
        )
    if info is not None and str(info.get("CgroupVersion", "2")) == "1":
        return DoctorCheck(
            "cgroups",
            WARNING,
            "Docker reports cgroup v1; cgroup-parent mode needs cgroup v2",
            "Boot with the unified cgroup hierarchy (systemd.unified_cgroup_"
            "hierarchy=1).",
        )
    available, message = probe.cgroup_parent()
    if available:
        return DoctorCheck("cgroups", OK, "cgroup-parent mode is configured")
    return DoctorCheck(
        "cgroups",
        INFO,
        f"cgroup-parent mode is not configured (optional): {message}",
        "`oss-crs setup --check` shows the details; `oss-crs setup` configures it.",
    )


def check_tools(probe: HostProbe) -> list[DoctorCheck]:
    checks = []
    git = probe.which("git")
    if git is None:
        checks.append(
            DoctorCheck(
                "git",
                FAIL,
                "git not found on PATH (needed to clone CRS repositories)",
                "Install git.",
            )
        )
    else:
        checks.append(DoctorCheck("git", OK, git))
    zstd = probe.which("zstd")
    if zstd is None:
        checks.append(
            DoctorCheck(
                "zstd",
                WARNING,
                "zstd not found on PATH (needed only by `oss-crs export` and "
                "`oss-crs import`)",
                "Install zstd if you move runs between hosts.",
            )
        )
    else:
        checks.append(DoctorCheck("zstd", OK, zstd))
    return checks


def _disk_check(name: str, label: str, free: Optional[int]) -> DoctorCheck:
    if free is None:
        return DoctorCheck(name, WARNING, f"could not read free space for {label}")
    detail = f"{_gib(free)} free for {label}"
    if free < DISK_FAIL_BYTES:
        return DoctorCheck(
            name,
            FAIL,
            detail,
            "Images and build outputs need tens of GiB; free up space "
            "(`oss-crs clean`, `docker system prune`).",
        )
    if free < DISK_WARN_BYTES:
        return DoctorCheck(
            name,
            WARNING,
            f"{detail}; {_gib(DISK_WARN_BYTES)} or more is recommended",
            "Free up space with `oss-crs clean` or `docker system prune`.",
        )
    return DoctorCheck(name, OK, detail)


def check_disk(
    probe: HostProbe, work_dir: Path, info: Optional[dict]
) -> list[DoctorCheck]:
    checks = []
    existing = _nearest_existing(work_dir)
    if not probe.writable(existing):
        checks.append(
            DoctorCheck(
                "work-dir",
                FAIL,
                f"cannot write to {existing} (for work dir {work_dir})",
                "Pick another location with --work-dir or fix the permissions.",
            )
        )
    else:
        checks.append(
            _disk_check("work-dir", f"work dir {work_dir}", probe.disk_free(existing))
        )

    # The daemon's data root is only visible from the host on Linux; under
    # Docker Desktop/Colima it lives inside a VM.
    root = (info or {}).get("DockerRootDir")
    if probe.system() == "Linux" and root and probe.exists(Path(root)):
        checks.append(
            _disk_check(
                "docker-disk", f"Docker data {root}", probe.disk_free(Path(root))
            )
        )
    return checks


def check_inotify(probe: HostProbe) -> Optional[DoctorCheck]:
    if probe.system() != "Linux":
        return None
    text = probe.read_text(INOTIFY_INSTANCES_PATH)
    try:
        limit = int((text or "").strip())
    except ValueError:
        return DoctorCheck(
            "inotify", WARNING, f"could not read {INOTIFY_INSTANCES_PATH}"
        )
    if limit < MIN_INOTIFY_INSTANCES:
        return DoctorCheck(
            "inotify",
            WARNING,
            f"fs.inotify.max_user_instances is {limit}; parallel runs can hit "
            "'inotify instance limit reached' below "
            f"{MIN_INOTIFY_INSTANCES} (issue #130)",
            f"sudo sysctl fs.inotify.max_user_instances={MIN_INOTIFY_INSTANCES} "
            "(add it to /etc/sysctl.d/ to keep it after a reboot)",
        )
    return DoctorCheck("inotify", OK, f"fs.inotify.max_user_instances is {limit}")


def run_doctor(work_dir: Path, probe: Optional[HostProbe] = None) -> list[DoctorCheck]:
    probe = probe or HostProbe()
    checks, info = check_docker(probe)
    if info is not None:
        checks.append(check_compose(probe))
        checks.append(check_buildx(probe))
        checks.append(check_docker_resources(info))
    checks.append(check_architecture(probe, info))
    checks.append(check_cgroups(probe, info))
    checks.extend(check_tools(probe))
    checks.extend(check_disk(probe, work_dir, info))
    inotify = check_inotify(probe)
    if inotify is not None:
        checks.append(inotify)
    return checks


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_doctor_command(subparsers, default_work_dir: Path) -> None:
    parser = subparsers.add_parser(
        "doctor",
        help="Check that this host has what OSS-CRS needs (Docker, tools, disk, limits)",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=default_work_dir,
        help="Work directory whose free space and permissions are checked",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print the results as JSON",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Exit non-zero on warnings as well as failures",
    )


_LABELS = {OK: "ok", INFO: "info", WARNING: "warning", FAIL: "FAIL"}


def _print_text(checks: list[DoctorCheck]) -> None:
    width = max((len(c.name) for c in checks), default=0)
    for c in checks:
        print(f"  {_LABELS[c.status]:<7} {c.name:<{width}}  {c.detail}")
        if c.hint and c.status != OK:
            print(f"  {'':<7} {'':<{width}}  hint: {c.hint}")
    fails = sum(c.status == FAIL for c in checks)
    warns = sum(c.status == WARNING for c in checks)
    print(
        f"{fails} failure{'s' if fails != 1 else ''}, "
        f"{warns} warning{'s' if warns != 1 else ''}"
    )


def handle_doctor(args, probe: Optional[HostProbe] = None) -> bool:
    checks = run_doctor(args.work_dir, probe)
    fails = [c for c in checks if c.status == FAIL]
    warns = [c for c in checks if c.status == WARNING]
    if args.json:
        json.dump(
            {
                "ok": not fails,
                "failures": len(fails),
                "warnings": len(warns),
                "checks": [asdict(c) for c in checks],
            },
            sys.stdout,
            indent=2,
        )
        print()
    else:
        _print_text(checks)
    if fails:
        return False
    return not (args.strict and warns)
