# SPDX-License-Identifier: MIT
"""``oss-crs check``: validate a compose file without building or running.

Everything here is read-only: no repositories are cloned or fetched, no Docker
command runs, and the work directory is not created. CRS entries whose source
has not been cloned yet are reported and their CRS-level checks are skipped.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

import yaml
from pydantic import ValidationError

from ..ca_certs import resolve_extra_ca_certs, validate_extra_ca_certs
from ..config.crs import CRSConfig
from ..config.crs_compose import CRSComposeConfig, CRSEntry
from ..cpuset import cpuset_to_str, parse_cpuset
from ..crs import CRS_YAML_PATH
from ..crs_compose import collect_required_env_issues
from ..llm import DEFAULT_LITELLM_CONFIG_PATH, LLM
from ..memory import memory_to_str, parse_memory
from ..templates.renderer import _resolve_module_dockerfile

if TYPE_CHECKING:
    from ..crs import CRS

ERROR = "error"
WARNING = "warning"
INFRA_ENTRY = "oss_crs_infra"


@dataclass
class Finding:
    level: str
    check: str
    message: str
    subject: Optional[str] = None


@dataclass
class CheckReport:
    compose_file: str
    findings: list[Finding] = field(default_factory=list)

    def error(self, check: str, message: str, subject: Optional[str] = None):
        self.findings.append(Finding(ERROR, check, message, subject))

    def warning(self, check: str, message: str, subject: Optional[str] = None):
        self.findings.append(Finding(WARNING, check, message, subject))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level == WARNING]

    def to_dict(self) -> dict[str, Any]:
        return {
            "compose_file": self.compose_file,
            "ok": not self.errors,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "findings": [asdict(f) for f in self.findings],
        }


@dataclass
class CheckedCRS:
    """The parts of a CRS that the checks need, without initializing a CRS."""

    name: str
    crs_path: Path
    config: CRSConfig
    resource: CRSEntry


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _format_validation_error(exc: ValidationError) -> list[str]:
    """One readable line per pydantic error, with CRS entry names unwrapped."""
    lines = []
    for err in exc.errors():
        loc = [str(part) for part in err.get("loc", ())]
        if loc and loc[0] == "crs_entries":
            loc = loc[1:]
        where = ".".join(loc) or "(root)"
        msg = err.get("msg", "invalid value")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        lines.append(f"{where}: {msg}")
    return lines


def _crs_checkout_path(work_dir: Path, name: str) -> Path:
    """Where ``CRS.from_crs_compose_entry`` clones a ``source.url`` entry."""
    return work_dir / "crs_compose" / "crs_src" / name


def _origin_url(repo: Path) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _same_repo_url(a: str, b: str) -> bool:
    def norm(url: str) -> str:
        url = url.strip().rstrip("/")
        return url[: -len(".git")] if url.endswith(".git") else url

    return norm(a) == norm(b)


def host_cpus() -> set[int]:
    getaffinity = getattr(os, "sched_getaffinity", None)
    if getaffinity is not None:
        return set(getaffinity(0))
    return set(range(os.cpu_count() or 0))


def host_memory_bytes() -> Optional[int]:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, ValueError, OSError):
        return None


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _load_compose(report: CheckReport, compose_file: Path):
    try:
        return CRSComposeConfig.from_yaml_file(compose_file)
    except OSError as e:
        report.error("compose", f"cannot read compose file: {e}")
    except yaml.YAMLError as e:
        report.error("compose", f"invalid YAML: {e}")
    except ValidationError as e:
        for line in _format_validation_error(e):
            report.error("compose", line)
    except (ValueError, TypeError, AttributeError) as e:
        report.error("compose", str(e))
    return None


def _resolve_crs_path(
    report: CheckReport, name: str, entry: CRSEntry, work_dir: Path
) -> Optional[Path]:
    source = entry.source
    assert source is not None  # from_dict resolves missing sources
    if source.local_path:
        path = Path(source.local_path).expanduser().resolve()
        if not path.is_dir():
            report.error("source", f"local_path does not exist: {path}", name)
            return None
        if not (path / CRS_YAML_PATH).is_file():
            report.error("source", f"local_path has no {CRS_YAML_PATH}: {path}", name)
            return None
        return path

    checkout = _crs_checkout_path(work_dir, name)
    if not checkout.is_dir():
        report.warning(
            "source",
            f"{source.url}@{source.ref} is not cloned yet, so CRS-level checks "
            "were skipped; `oss-crs prepare` will clone it",
            name,
        )
        return None
    origin = _origin_url(checkout)
    if origin and source.url and not _same_repo_url(origin, source.url):
        report.warning(
            "source",
            f"checkout at {checkout} points at {origin}, but source.url is "
            f"{source.url}; CRS-level checks used the existing checkout",
            name,
        )
    if not (checkout / CRS_YAML_PATH).is_file():
        report.error("source", f"checkout has no {CRS_YAML_PATH}: {checkout}", name)
        return None
    return checkout


def _load_crs_config(
    report: CheckReport, name: str, crs_path: Path
) -> Optional[CRSConfig]:
    crs_yaml = crs_path / CRS_YAML_PATH
    try:
        return CRSConfig.from_yaml_file(crs_yaml)
    except ValidationError as e:
        for line in _format_validation_error(e):
            report.error("crs-config", f"{crs_yaml}: {line}", name)
    except yaml.YAMLError as e:
        report.error("crs-config", f"{crs_yaml}: invalid YAML: {e}", name)
    except (OSError, ValueError, TypeError, AttributeError) as e:
        report.error("crs-config", f"{crs_yaml}: {e}", name)
    return None


def _check_crs_files(report: CheckReport, crs: CheckedCRS) -> None:
    config = crs.config
    if config.prepare_phase is not None:
        hcl = crs.crs_path / config.prepare_phase.hcl
        if not hcl.is_file():
            report.error("crs-files", f"prepare_phase.hcl not found: {hcl}", crs.name)

    dockerfiles: list[tuple[str, str]] = []
    if config.target_build_phase is not None:
        for build in config.target_build_phase.builds:
            dockerfiles.append((f"build '{build.name}'", build.dockerfile))
    if config.crs_run_phase is not None:
        for module_name, module in config.crs_run_phase.modules.items():
            dockerfiles.append((f"run module '{module_name}'", module.dockerfile))
    for label, dockerfile in dockerfiles:
        resolved = Path(_resolve_module_dockerfile(crs.crs_path, dockerfile))
        if not resolved.is_file():
            report.error(
                "crs-files",
                f"{label} dockerfile not found: {dockerfile} ({resolved})",
                crs.name,
            )


def _check_envs(report: CheckReport, crs_list: list[CheckedCRS]) -> None:
    errors, warnings = collect_required_env_issues(crs_list)
    for message in errors:
        report.error("env", message)
    for message in warnings:
        report.warning("env", message)


def _check_llm(
    report: CheckReport,
    config: CRSComposeConfig,
    crs_list: list[CheckedCRS],
    extra_ca_certs: Optional[Path],
    offline: bool,
) -> None:
    for name, entry in config.crs_entries.items():
        if entry.llm_budget is not None and config.llm_config is None:
            report.warning(
                "llm",
                "llm_budget is set but llm_config is missing, so it has no effect",
                name,
            )
    needs_llm = sorted(c.name for c in crs_list if c.config.required_llms)
    if config.llm_config is None:
        # Omitting llm_config is supported (the CRS brings its own LLM
        # access), but it also turns off required_llms validation.
        if needs_llm:
            report.warning(
                "llm",
                "required_llms are declared but the compose file has no "
                "llm_config, so model availability is not checked "
                f"(required by: {', '.join(needs_llm)})",
            )
        return

    llm = LLM(config.llm_config, extra_ca_certs)
    litellm = config.llm_config.litellm
    if (
        llm.mode == "internal"
        and (litellm.internal is None or litellm.internal.config_path is None)
        and not DEFAULT_LITELLM_CONFIG_PATH.is_file()
    ):
        report.error(
            "llm",
            f"default LiteLLM config not found: {DEFAULT_LITELLM_CONFIG_PATH}",
        )
        return

    result = llm.validate_required_envs()
    if not result.success:
        report.error("llm", result.error or "LiteLLM environment check failed")
        return

    if llm.mode == "external" and offline:
        if needs_llm and llm.model_check_enabled:
            report.warning(
                "llm",
                "skipped required_llms check against the external LiteLLM "
                "endpoint because --offline is set",
            )
        return
    # validate_required_llms only reads crs.config.required_llms.
    result = llm.validate_required_llms(cast("list[CRS]", crs_list))
    if not result.success:
        report.error("llm", result.error or "required_llms check failed")


def _check_ca(
    report: CheckReport, config: CRSComposeConfig, cli_value: Optional[Path]
) -> Optional[Path]:
    path = resolve_extra_ca_certs(cli_value, config.extra_ca_certs)
    if path is not None:
        result = validate_extra_ca_certs(path)
        if not result.success:
            report.error("ca-certs", result.error or f"invalid CA bundle: {path}")
    return path


def _check_resources(
    report: CheckReport,
    config: CRSComposeConfig,
    cpus: set[int],
    memory: Optional[int],
) -> None:
    entries = {INFRA_ENTRY: config.oss_crs_infra, **config.crs_entries}
    cpusets = {name: parse_cpuset(e.cpuset) for name, e in entries.items()}

    if cpus:
        for name, used in cpusets.items():
            missing = used - cpus
            if missing:
                report.warning(
                    "resources",
                    f"cpuset {entries[name].cpuset} uses CPUs "
                    f"{cpuset_to_str(missing)} that this host does not have "
                    f"(available: {cpuset_to_str(cpus)}); remap with "
                    "`oss-crs gen-compose --cpus`",
                    name,
                )

    # Sharing CPUs with oss_crs_infra is a supported layout; two CRSs pinned
    # to the same CPUs usually is not.
    crs_names = list(config.crs_entries)
    for i, a in enumerate(crs_names):
        for b in crs_names[i + 1 :]:
            shared = cpusets[a] & cpusets[b]
            if shared:
                report.warning(
                    "resources",
                    f"CRS '{a}' and '{b}' share CPUs {cpuset_to_str(shared)}",
                )

    if memory:
        total = sum(parse_memory(e.memory) for e in entries.values())
        if total > memory:
            report.warning(
                "resources",
                f"memory limits add up to {memory_to_str(total)}, more than "
                f"this host's {_human_bytes(memory)}",
            )


def _human_bytes(num: int) -> str:
    gib = num / 1024**3
    return f"{gib:.1f}G" if gib >= 1 else f"{num // 1024**2}M"


def run_checks(
    compose_file: Path,
    work_dir: Path,
    *,
    extra_ca_certs: Optional[Path] = None,
    offline: bool = False,
    host_checks: bool = True,
) -> CheckReport:
    report = CheckReport(compose_file=str(compose_file))
    config = _load_compose(report, compose_file)
    if config is None:
        return report

    crs_list: list[CheckedCRS] = []
    for name, entry in config.crs_entries.items():
        crs_path = _resolve_crs_path(report, name, entry, work_dir)
        if crs_path is None:
            continue
        crs_config = _load_crs_config(report, name, crs_path)
        if crs_config is None:
            continue
        crs = CheckedCRS(name, crs_path, crs_config, entry)
        _check_crs_files(report, crs)
        crs_list.append(crs)

    _check_envs(report, crs_list)
    ca_path = _check_ca(report, config, extra_ca_certs)
    _check_llm(report, config, crs_list, ca_path, offline)
    if host_checks:
        _check_resources(report, config, host_cpus(), host_memory_bytes())
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_check_arguments(parser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print the findings as JSON",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Exit non-zero on warnings as well as errors",
    )
    parser.add_argument(
        "--skip-host-checks",
        action="store_true",
        default=False,
        help=(
            "Skip comparing cpusets and memory with this host "
            "(for compose files meant for another machine)"
        ),
    )


def _print_text(report: CheckReport) -> None:
    print(f"Checking {report.compose_file}")
    for f in report.findings:
        tag = "error  " if f.level == ERROR else "warning"
        subject = f"{f.subject}: " if f.subject else ""
        message = f.message.replace("\n", "\n" + " " * 12)
        print(f"  {tag} [{f.check}] {subject}{message}")
    n_err, n_warn = len(report.errors), len(report.warnings)
    if not report.findings:
        print("OK: no problems found")
    else:
        print(
            f"{n_err} error{'s' if n_err != 1 else ''}, "
            f"{n_warn} warning{'s' if n_warn != 1 else ''}"
        )


def handle_check(args) -> bool:
    report = run_checks(
        args.compose_file,
        args.work_dir,
        extra_ca_certs=args.extra_ca_certs,
        offline=args.offline,
        host_checks=not args.skip_host_checks,
    )
    if args.json:
        json.dump(report.to_dict(), sys.stdout, indent=2)
        print()
    else:
        _print_text(report)
    if report.errors:
        return False
    if args.strict and report.warnings:
        return False
    return True
