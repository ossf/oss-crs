# SPDX-License-Identifier: MIT
import json
from typing import Optional

from pydantic import BaseModel, Field, ValidationError

from ..workdir import WorkDir
from ..target import Target


class ExchangeDir(BaseModel):
    """Exchange directory paths shared across all CRSs."""

    base: Optional[str] = None
    pov: Optional[str] = None
    seed: Optional[str] = None
    bug_candidate: Optional[str] = None
    report: Optional[str] = None
    patch: Optional[str] = None
    diff: Optional[str] = None

    @classmethod
    def from_work_dir(
        cls,
        work_dir: WorkDir,
        target: Target,
        run_id: str,
        sanitizer: str,
    ) -> "ExchangeDir":
        """Create ExchangeDir from work_dir paths."""
        base_path = work_dir.get_exchange_dir(target, run_id, sanitizer, create=False)
        return cls(
            base=str(base_path),
            pov=str(base_path / "povs"),
            seed=str(base_path / "seeds"),
            bug_candidate=str(base_path / "bug-candidates"),
            report=str(base_path / "reports"),
            patch=str(base_path / "patches"),
            diff=str(base_path / "diffs"),
        )


class RunLogs(BaseModel):
    """Run-scoped compose/container logs (outside exchange/submit mounts)."""

    base: Optional[str] = None
    compose_stdout_log: Optional[str] = None
    compose_stderr_log: Optional[str] = None
    service_logs: Optional[str] = None

    @classmethod
    def from_work_dir(
        cls,
        work_dir: WorkDir,
        target: Target,
        run_id: str,
        sanitizer: str,
    ) -> "RunLogs":
        base_path = work_dir.get_run_logs_dir(target, run_id, sanitizer, create=False)
        return cls(
            base=str(base_path),
            compose_stdout_log=str(base_path / "docker-compose.stdout.log"),
            compose_stderr_log=str(base_path / "docker-compose.stderr.log"),
            service_logs=str(base_path / "services"),
        )


class MetaArtifactCounts(BaseModel):
    povs: int = 0
    seeds: int = 0
    patches: int = 0
    bug_candidates: int = 0
    reports: int = 0


class MetaLLMStats(BaseModel):
    credits_used: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class MetaSidecarStats(BaseModel):
    patch_builds: int = 0
    patch_tests: int = 0
    pov_runs: int = 0


class MetaFirstArtifactSeconds(BaseModel):
    """Seconds from the start of the run window to the first artifact of each
    kind, or None when none was produced (or the run never started)."""

    povs: Optional[float] = None
    seeds: Optional[float] = None
    patches: Optional[float] = None
    bug_candidates: Optional[float] = None
    reports: Optional[float] = None


class MetaRunInfo(BaseModel):
    """Timing and outcome of the window in which the CRS containers ran.

    ``outcome`` is one of success, early_exit, timeout, interrupted or error.
    Times are None when the run failed before the CRS containers started.
    """

    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    outcome: Optional[str] = None


class MetaCRSStats(BaseModel):
    artifacts: MetaArtifactCounts = Field(default_factory=MetaArtifactCounts)
    llm: MetaLLMStats = Field(default_factory=MetaLLMStats)
    sidecar: MetaSidecarStats = Field(default_factory=MetaSidecarStats)
    first_artifact_seconds: MetaFirstArtifactSeconds = Field(
        default_factory=MetaFirstArtifactSeconds
    )


class MetaTotals(BaseModel):
    artifacts: MetaArtifactCounts = Field(default_factory=MetaArtifactCounts)
    llm: MetaLLMStats = Field(default_factory=MetaLLMStats)
    sidecar: MetaSidecarStats = Field(default_factory=MetaSidecarStats)
    first_artifact_seconds: MetaFirstArtifactSeconds = Field(
        default_factory=MetaFirstArtifactSeconds
    )


class RunMeta(BaseModel):
    """Run-level statistics from run metadata."""

    path: Optional[str] = None
    run: Optional[MetaRunInfo] = None
    totals: MetaTotals = Field(default_factory=MetaTotals)
    crs: dict[str, MetaCRSStats] = Field(default_factory=dict)

    @classmethod
    def from_work_dir(
        cls,
        work_dir: WorkDir,
        run_id: str,
        sanitizer: str,
    ) -> "RunMeta":
        meta_path = work_dir.get_run_meta_file(run_id, sanitizer)
        out = cls(path=str(meta_path))
        if not meta_path.exists():
            return out
        try:
            raw = json.loads(meta_path.read_text())
        except (json.JSONDecodeError, OSError):
            return out
        if not isinstance(raw, dict):
            return out
        # meta.json files written before run timing existed have no "run" block.
        run_raw = raw.get("run")
        if isinstance(run_raw, dict):
            try:
                out.run = MetaRunInfo.model_validate(run_raw)
            except ValidationError:
                # A malformed optional block should not hide the counts.
                out.run = None
        out.totals = MetaTotals.model_validate(raw.get("totals") or {})
        crs_raw = raw.get("crs")
        if isinstance(crs_raw, dict):
            out.crs = {
                str(name): MetaCRSStats.model_validate(stats or {})
                for name, stats in crs_raw.items()
            }
        return out


class CRSArtifacts(BaseModel):
    """Artifacts for a single CRS."""

    build: Optional[str] = None
    submit_dir: Optional[str] = None
    pov: Optional[str] = None
    seed: Optional[str] = None
    bug_candidate: Optional[str] = None
    report: Optional[str] = None
    patch: Optional[str] = None
    harness: Optional[str] = None
    fetch: Optional[str] = None
    shared: Optional[str] = None
    log_dir: Optional[str] = None
    sidecar_metrics: Optional[str] = None
    run_logs: Optional[str] = None

    @classmethod
    def from_work_dir(
        cls,
        work_dir: WorkDir,
        crs_name: str,
        target: Target,
        build_id: str | None,
        run_id: str,
        sanitizer: str,
        exchange_dir_base: str | None = None,
    ) -> "CRSArtifacts":
        """Create CRSArtifacts from work_dir paths."""
        artifacts = cls()

        if build_id:
            build_path = work_dir.get_build_output_dir(
                crs_name, target, build_id, sanitizer, create=False
            )
            artifacts.build = str(build_path)

        submit_path = work_dir.get_submit_dir(
            crs_name, target, run_id, sanitizer, create=False
        )
        artifacts.submit_dir = str(submit_path)
        artifacts.pov = str(submit_path / "povs")
        artifacts.seed = str(submit_path / "seeds")
        artifacts.bug_candidate = str(submit_path / "bug-candidates")
        artifacts.report = str(submit_path / "reports")
        artifacts.patch = str(submit_path / "patches")
        artifacts.harness = str(submit_path / "harnesses")
        artifacts.fetch = exchange_dir_base
        artifacts.shared = str(
            work_dir.get_shared_dir(crs_name, target, run_id, sanitizer, create=False)
        )
        artifacts.log_dir = str(
            work_dir.get_log_dir(crs_name, target, run_id, sanitizer, create=False)
        )
        # Per-CRS sidecar API-call log (build/test/pov), written server-side
        # by the builder/runner sidecars under LOG_DIR. Counts are summarized
        # in meta.crs[name].sidecar; this points at the raw JSONL trail. Only
        # advertised when the sidecars actually produced it.
        sidecar_metrics_path = work_dir.get_sidecar_metrics_file(
            crs_name, target, run_id, sanitizer
        )
        if sidecar_metrics_path.exists():
            artifacts.sidecar_metrics = str(sidecar_metrics_path)
        run_logs_root = work_dir.get_run_logs_dir(
            target, run_id, sanitizer, create=False
        )
        artifacts.run_logs = str(run_logs_root / "crs" / crs_name)

        return artifacts


class ArtifactsOutput(BaseModel):
    """Complete artifacts output structure."""

    build_id: Optional[str] = None
    run_id: str
    sanitizer: Optional[str] = None
    meta: Optional[RunMeta] = None
    exchange_dir: Optional[ExchangeDir] = None
    run_logs: Optional[RunLogs] = None
    crs: dict[str, CRSArtifacts] = Field(default_factory=dict)

    def to_json(self, indent: int = 2) -> str:
        """Serialize to JSON string."""
        return self.model_dump_json(indent=indent, exclude_none=True)
