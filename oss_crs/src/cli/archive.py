# SPDX-License-Identifier: MIT
"""Archive command: package submitted artifacts from a run into a tarball."""

import sys
import tarfile
from pathlib import Path, PurePosixPath

from .artifacts import resolve_run_context
from ..constants import SUBMITTED_ARTIFACT_DIR_NAMES
from ..target import Target


def _dedupe_arcname(base_arcname: str, idx: int) -> str:
    """Append an numeric collision suffix before the file extension.

    Preserves compound ``.tar.<ext>`` extensions (such as ``reports/foo.tar.gz``
    produced by ``libCRS submit report``) and always returns a POSIX path.
    """
    path = PurePosixPath(base_arcname)
    if len(path.suffixes) >= 2 and path.suffixes[-2].lower() == ".tar":
        ext = "".join(path.suffixes[-2:])
        stem = path.name[: -len(ext)]
    else:
        ext = path.suffix
        stem = path.stem
    deduped_name = f"{stem}.{idx}{ext}"
    if str(path.parent) == ".":
        return deduped_name
    return (path.parent / deduped_name).as_posix()


def handle_archive(
    args, crs_compose, target: Target, *, unharnessed: bool = False
) -> bool:
    """Handle the archive command."""
    ctx = resolve_run_context(args, crs_compose, target, unharnessed=unharnessed)
    if ctx is None:
        return False
    sanitizer, run_id, scope_known = ctx
    if not scope_known:
        print("No run artifact scope found for the selected run.", file=sys.stderr)
        return False
    work_dir = crs_compose.work_dir

    out_path = Path(args.out)

    # Identify post-processor CRS(s): triage handles POVs, seed-filter handles seeds.
    triage_crs = [
        crs for crs in crs_compose.crs_list if getattr(crs.config, "is_triage", False)
    ]
    seed_filter_crs = [
        crs
        for crs in crs_compose.crs_list
        if getattr(crs.config, "is_seed_filter", False)
    ]
    producer_crs = [
        crs
        for crs in crs_compose.crs_list
        if not getattr(crs.config, "is_triage", False)
        and not getattr(crs.config, "is_seed_filter", False)
    ]

    # Collect (src_path, arcname) pairs for each artifact subdir.
    # Include "harnesses" locally (harness-gen output is not exchanged).
    artifact_subdirs = list(SUBMITTED_ARTIFACT_DIR_NAMES) + ["harnesses"]

    def _add_dir(collected: list, src_dir: Path, arcname_prefix: str) -> None:
        """Recursively add non-hidden files from src_dir under arcname_prefix."""
        if not src_dir.exists():
            return

        resolved_src_dir = src_dir.resolve()
        for f in src_dir.rglob("*"):
            if f.is_symlink() or not f.is_file():
                continue
            try:
                f.resolve().relative_to(resolved_src_dir)
            except ValueError:
                continue
            rel = f.relative_to(src_dir)
            if any(part.startswith(".") for part in rel.parts):
                continue
            collected.append((f, f"{arcname_prefix}/{rel.as_posix()}"))

    collected: list[tuple[Path, str]] = []

    def _owners_for_subdir(subdir: str) -> list:
        if subdir == "povs" and triage_crs:
            return triage_crs
        if subdir == "seeds" and seed_filter_crs:
            return seed_filter_crs
        if subdir == "reports":
            # Reports are generic analysis artifacts; include them from every CRS,
            # including triage/audit-style CRSs that may emit root-cause reports.
            return list(crs_compose.crs_list)
        return producer_crs

    for crs in crs_compose.crs_list:
        submit_dir = work_dir.get_submit_dir(
            crs.name, target, run_id, sanitizer, create=False
        )
        for subdir in artifact_subdirs:
            if crs in _owners_for_subdir(subdir):
                _add_dir(collected, submit_dir / subdir, subdir)

    if args.include_all:
        # Also include exchange dir, logs, and shared dirs
        exchange_dir = work_dir.get_exchange_dir(
            target, run_id, sanitizer, create=False
        )
        _add_dir(collected, exchange_dir, "exchange")

        run_logs_dir = work_dir.get_run_logs_dir(
            target, run_id, sanitizer, create=False
        )
        _add_dir(collected, run_logs_dir, "logs")

        for crs in crs_compose.crs_list:
            shared_dir = work_dir.get_shared_dir(
                crs.name, target, run_id, sanitizer, create=False
            )
            _add_dir(collected, shared_dir, f"shared/{crs.name}")

            log_dir = work_dir.get_log_dir(
                crs.name, target, run_id, sanitizer, create=False
            )
            _add_dir(collected, log_dir, f"logs/crs/{crs.name}")

    if not collected:
        print("No artifacts found for the selected run.", file=sys.stderr)
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_path, "w:gz") as tar:
        seen_arcnames: set[str] = set()
        for src, arcname in collected:
            # Deduplicate: if multiple CRSs produced the same filename, suffix with index
            base_arcname = arcname
            idx = 1
            while arcname in seen_arcnames:
                arcname = _dedupe_arcname(base_arcname, idx)
                idx += 1
            seen_arcnames.add(arcname)
            tar.add(src, arcname=arcname)

    total = len(seen_arcnames)
    print(f"Archived {total} file(s) to {out_path}")
    return True
