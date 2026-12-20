# SPDX-License-Identifier: MIT
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field
from rich.table import Table
from rich.text import Text

from ..crash_report import CrashReport, parse_crash_report
from ..target import Target
from ..utils import get_console
from .artifacts import resolve_run_context

DEFAULT_FRAMES = 3
DEFAULT_TIMEOUT = 25
TIMEOUT_GRACE = 10
TIMEOUT_EXIT_CODES = (124, 137)
ELF_PLATFORMS = {0x3E: "linux/amd64", 0xB7: "linux/arm64"}

REPLAY_SCRIPT = r"""
replay() {
  scratch=$(mktemp -d)
  mkdir "$scratch/out" "$scratch/corpus"
  ln -s /build/* "$scratch/out/"
  OUT="$scratch/out" CORPUS_DIR="$scratch/corpus" TESTCASE="/povs/$1" \
    timeout -k 5 "$REPLAY_TIMEOUT" reproduce "$REPLAY_HARNESS" 2>&1 |
    tail -c 1048576 > "/results/$1.log"
  echo "${PIPESTATUS[0]}" > "/results/$1.exit"
  rm -rf "$scratch" || true
}
export -f replay
find /povs -type f -printf '%f\0' |
  xargs -0 -P "$REPLAY_JOBS" -I{} bash -c 'replay {}'
"""


class PovEntry(BaseModel):
    sha256: str
    size: int
    paths: dict[str, list[str]]

    @property
    def first_path(self) -> str:
        return next(iter(self.paths.values()))[0]


class FailedPov(PovEntry):
    reason: str


class Bug(BaseModel):
    id: str
    type: str
    frames: list[str]
    crs: list[str]
    representative: str
    log: str
    povs: list[PovEntry]


class CRSBugStats(BaseModel):
    submitted: int = 0
    reproduced: int = 0
    bugs: int = 0
    exclusive_bugs: int = 0


class DedupReport(BaseModel):
    run_id: str
    build_id: str
    sanitizer: str
    harness: str
    reference_crs: str
    frames: int
    bugs: list[Bug] = Field(default_factory=list)
    not_reproduced: list[PovEntry] = Field(default_factory=list)
    unclassified: list[FailedPov] = Field(default_factory=list)
    crs: dict[str, CRSBugStats] = Field(default_factory=dict)


@dataclass
class _Cluster:
    crash: CrashReport
    povs: list[PovEntry] = field(default_factory=list)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def add_dedup_povs_command(
    subparsers, add_common_arguments, add_target_resolution_arguments
) -> None:
    parser = subparsers.add_parser(
        "dedup-povs",
        help="Replay the PoVs of a run and group them into unique bugs",
    )
    add_common_arguments(parser)
    add_target_resolution_arguments(parser, require_fuzz_proj=True)
    parser.add_argument(
        "--target-harness",
        type=str,
        default=None,
        help="Target harness name (default: the harness used by the selected run).",
    )
    parser.add_argument(
        "--sanitizer",
        type=str,
        default=None,
        help="Sanitizer used (default: resolved from compose/project.yaml, else 'address').",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help="Run identifier. If omitted, interactive selection is used.",
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        default=False,
        help="Automatically select the most recent run instead of prompting interactively.",
    )
    parser.add_argument(
        "--reference-crs",
        type=str,
        default=None,
        help=(
            "CRS whose build output is used to replay every PoV "
            "(default: the first CRS in the compose file that built the harness)."
        ),
    )
    parser.add_argument(
        "--frames",
        type=_positive_int,
        default=DEFAULT_FRAMES,
        help=f"Stack frames compared when grouping crashes (default: {DEFAULT_FRAMES}).",
    )
    parser.add_argument(
        "--jobs",
        type=_positive_int,
        default=min(4, os.cpu_count() or 1),
        help="PoVs replayed in parallel (default: up to 4).",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_int,
        default=DEFAULT_TIMEOUT,
        help=f"Seconds allowed per PoV (default: {DEFAULT_TIMEOUT}).",
    )


def collect_povs(
    crs_compose, target: Target, run_id: str, sanitizer: str
) -> dict[str, PovEntry]:
    povs: dict[str, PovEntry] = {}
    for crs in crs_compose.crs_list:
        if crs.config.is_triage:
            continue
        pov_dir = (
            crs_compose.work_dir.get_submit_dir(
                crs.name, target, run_id, sanitizer, create=False
            )
            / "povs"
        )
        if not pov_dir.is_dir():
            continue
        for path in sorted(pov_dir.iterdir()):
            if path.name.startswith(".") or path.is_symlink() or not path.is_file():
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entry = povs.setdefault(
                digest, PovEntry(sha256=digest, size=path.stat().st_size, paths={})
            )
            entry.paths.setdefault(crs.name, []).append(str(path))
    return povs


def find_reference_build(
    crs_compose,
    target: Target,
    build_id: str,
    sanitizer: str,
    reference_crs: str | None,
) -> tuple[str, Path] | None:
    for crs in crs_compose.crs_list:
        if reference_crs is not None and crs.name != reference_crs:
            continue
        build_dir = (
            crs_compose.work_dir.get_build_output_dir(
                crs.name, target, build_id, sanitizer, create=False
            )
            / "build"
        )
        if (build_dir / str(target.target_harness)).is_file():
            return crs.name, build_dir
    return None


def _harness_platform(harness: Path, target: Target) -> str:
    with harness.open("rb") as stream:
        header = stream.read(20)
    if header.startswith(b"\x7fELF") and len(header) == 20:
        platform = ELF_PLATFORMS.get(int.from_bytes(header[18:20], "little"))
        if platform is not None:
            return platform
    return "linux/arm64" if target.architecture == "aarch64" else "linux/amd64"


def replay_povs(
    povs: dict[str, PovEntry],
    build_dir: Path,
    target: Target,
    sanitizer: str,
    scratch_dir: Path,
    *,
    jobs: int,
    timeout: int,
    offline: bool,
) -> Path | None:
    harness = str(target.target_harness)
    container = f"oss-crs-dedup-povs-{uuid.uuid4().hex[:12]}"
    pov_dir = scratch_dir / "povs"
    result_dir = scratch_dir / "results"
    pov_dir.mkdir()
    result_dir.mkdir()
    for digest, pov in povs.items():
        staged = shutil.copyfile(pov.first_path, pov_dir / digest)
        staged.chmod(0o644)

    environment = {
        "SANITIZER": sanitizer,
        "FUZZER_ARGS": f"-rss_limit_mb=2560 -timeout={timeout}",
        "REPLAY_HARNESS": harness,
        "REPLAY_JOBS": str(jobs),
        "REPLAY_TIMEOUT": str(timeout + TIMEOUT_GRACE),
    }
    command = ["docker", "run", "--rm", "--init", "--name", container]
    command += ["--network", "none", "--shm-size", "2g"]
    command += ["--platform", _harness_platform(build_dir / harness, target)]
    if offline:
        command += ["--pull", "never"]
    for name, value in environment.items():
        command += ["-e", f"{name}={value}"]
    command += ["-v", f"{build_dir.resolve()}:/build:ro"]
    command += ["-v", f"{pov_dir.resolve()}:/povs:ro"]
    command += ["-v", f"{result_dir.resolve()}:/results"]
    command += [target.base_runner_image, "bash", "-c", REPLAY_SCRIPT]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, errors="replace"
        )
    except OSError as exc:
        print(f"Error: Failed to run Docker: {exc}", file=sys.stderr)
        return None
    except BaseException:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        raise
    if completed.returncode != 0:
        print(
            f"Error: PoV replay container failed:\n{completed.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    return result_dir


def _read_result(result_dir: Path, digest: str) -> tuple[int | None, str]:
    try:
        exit_code = int((result_dir / f"{digest}.exit").read_text())
        output = (result_dir / f"{digest}.log").read_text(errors="replace")
    except (OSError, ValueError):
        return None, ""
    return exit_code, output


def _failure_reason(exit_code: int | None, output: str) -> str:
    if exit_code is None:
        return "replay produced no result"
    if exit_code in TIMEOUT_EXIT_CODES:
        return "replay timed out or was killed"
    lines = output.strip().splitlines()
    detail = f": {lines[-1][:200]}" if lines else ""
    return f"exit code {exit_code} without a crash report{detail}"


def classify_povs(
    report: DedupReport,
    povs: dict[str, PovEntry],
    result_dir: Path,
    report_dir: Path,
) -> None:
    clusters: dict[str, _Cluster] = {}
    for digest, pov in povs.items():
        for name, paths in pov.paths.items():
            report.crs[name].submitted += len(paths)
        exit_code, output = _read_result(result_dir, digest)
        if exit_code == 0:
            report.not_reproduced.append(pov)
            continue
        crash = parse_crash_report(output)
        if crash is None:
            reason = _failure_reason(exit_code, output)
            report.unclassified.append(FailedPov(**pov.model_dump(), reason=reason))
            continue
        for name, paths in pov.paths.items():
            report.crs[name].reproduced += len(paths)
        signature = crash.signature(report.frames, digest)
        clusters.setdefault(signature, _Cluster(crash)).povs.append(pov)

    for signature, cluster in clusters.items():
        cluster.povs.sort(key=lambda pov: (pov.size, pov.sha256))
        smallest = cluster.povs[0]
        finders = {name for pov in cluster.povs for name in pov.paths}
        for name in finders:
            report.crs[name].bugs += 1
            report.crs[name].exclusive_bugs += len(finders) == 1
        log_path = report_dir / f"{signature}.log"
        shutil.copyfile(result_dir / f"{smallest.sha256}.log", log_path)
        report.bugs.append(
            Bug(
                id=signature,
                type=cluster.crash.type,
                frames=list(cluster.crash.top_frames(report.frames)),
                crs=[name for name in report.crs if name in finders],
                representative=smallest.first_path,
                log=str(log_path),
                povs=cluster.povs,
            )
        )
    report.bugs.sort(key=lambda bug: (-len(bug.povs), bug.id))


def _print_report(report: DedupReport, report_path: Path) -> None:
    console = get_console()
    if report.bugs:
        bugs = Table("Bug")
        for title in ("Type", "Top frame", "Found by"):
            bugs.add_column(title, overflow="fold")
        bugs.add_column("PoVs", justify="right")
        for bug in report.bugs:
            bugs.add_row(
                bug.id,
                Text(bug.type),
                Text(bug.frames[0] if bug.frames else "-"),
                Text(", ".join(bug.crs)),
                str(len(bug.povs)),
            )
        console.print(bugs)
    stats = Table("CRS", "Submitted", "Reproduced", "Bugs", "Found only here")
    for name, entry in report.crs.items():
        stats.add_row(
            Text(name),
            str(entry.submitted),
            str(entry.reproduced),
            str(entry.bugs),
            str(entry.exclusive_bugs),
        )
    console.print(stats)
    print(
        f"{len(report.bugs)} unique bug(s), "
        f"{len(report.not_reproduced)} PoV(s) not reproduced, "
        f"{len(report.unclassified)} unclassified"
    )
    print(f"Report: {report_path}")


def handle_dedup_povs(args, crs_compose, target: Target) -> bool:
    context = resolve_run_context(args, crs_compose, target)
    if context is None:
        return False
    sanitizer, run_id, scope_known = context
    work_dir = crs_compose.work_dir
    if not scope_known or target.target_harness is None:
        print("Error: The selected run has no target harness.", file=sys.stderr)
        return False

    build_id = work_dir.read_build_id_for_run(run_id, sanitizer)
    if build_id is None:
        print(f"Error: No build recorded for run '{run_id}'.", file=sys.stderr)
        return False

    povs = collect_povs(crs_compose, target, run_id, sanitizer)
    if not povs:
        print(f"No PoVs were submitted in run '{run_id}'.")
        return True

    reference = find_reference_build(
        crs_compose, target, build_id, sanitizer, args.reference_crs
    )
    if reference is None:
        owner = args.reference_crs or "any CRS"
        print(
            f"Error: Harness '{target.target_harness}' not found in the build "
            f"output of {owner} for build '{build_id}'.",
            file=sys.stderr,
        )
        return False
    reference_crs, build_dir = reference

    report = DedupReport(
        run_id=run_id,
        build_id=build_id,
        sanitizer=sanitizer,
        harness=target.target_harness,
        reference_crs=reference_crs,
        frames=args.frames,
        crs={
            crs.name: CRSBugStats()
            for crs in crs_compose.crs_list
            if not crs.config.is_triage
        },
    )
    report_dir = work_dir.get_run_logs_dir(target, run_id, sanitizer) / "dedup-povs"
    report_path = report_dir / "report.json"
    run_dir = work_dir.get_run_dir(run_id, sanitizer)
    with tempfile.TemporaryDirectory(prefix=".dedup-povs-", dir=run_dir) as scratch:
        with get_console().status(f"Replaying {len(povs)} PoV(s)..."):
            result_dir = replay_povs(
                povs,
                build_dir,
                target,
                sanitizer,
                Path(scratch),
                jobs=args.jobs,
                timeout=args.timeout,
                offline=args.offline,
            )
        if result_dir is None:
            return False
        shutil.rmtree(report_dir, ignore_errors=True)
        report_dir.mkdir(parents=True)
        classify_povs(report, povs, result_dir, report_dir)
    report_path.write_text(report.model_dump_json(indent=2) + "\n")
    _print_report(report, report_path)
    return True
