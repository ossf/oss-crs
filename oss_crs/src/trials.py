# SPDX-License-Identifier: MIT
"""Aggregate repeated runs of the same campaign into one summary."""

from collections import Counter
from pathlib import Path
from statistics import median
from typing import Optional

from rich.table import Table

from .constants import SUBMITTED_ARTIFACT_DIR_NAMES
from .ui import TaskResult
from .utils import get_console

ARTIFACT_KEYS = tuple(name.replace("-", "_") for name in SUBMITTED_ARTIFACT_DIR_NAMES)
ARTIFACT_LABELS = {
    "povs": "POVs",
    "seeds": "Seeds",
    "patches": "Patches",
    "bug_candidates": "Bug Candidates",
    "reports": "Reports",
}


def trial_outcome(result: TaskResult) -> str:
    """How a trial ended: success, early_exit, timeout, interrupted or error."""
    if result.interrupt_reason == "early_exit":
        return "early_exit"
    if result.success:
        return "success"
    if result.interrupt_reason == "user":
        return "interrupted"
    if result.interrupted:
        return "timeout"
    return "error"


def format_seconds(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _spread(values: list[float]) -> Optional[dict]:
    if not values:
        return None
    return {
        "min": min(values),
        "median": round(median(values), 3),
        "max": max(values),
    }


def _scope_stats(scopes: list[dict]) -> dict:
    artifacts = {}
    for key in ARTIFACT_KEYS:
        counts = [scope.get("artifacts", {}).get(key, 0) for scope in scopes]
        first_seen = [
            seconds
            for scope in scopes
            if (seconds := (scope.get("first_artifact_seconds") or {}).get(key))
            is not None
        ]
        artifacts[key] = {
            "found_in": sum(1 for count in counts if count),
            "count": _spread(counts),
            "first_seconds": _spread(first_seen),
        }
    credits = [scope.get("llm", {}).get("credits_used", 0.0) for scope in scopes]
    return {"artifacts": artifacts, "llm_credits_used": _spread(credits)}


def summarize_trials(group_id: str, requested: int, trials: list[dict]) -> dict:
    """Combine per-trial run metadata into spreads across trials.

    Each entry in ``trials`` has ``run_id``, ``outcome`` and ``meta``, the
    trial's meta.json content or None when the trial never produced one.
    Only trials with metadata count towards ``completed`` and the statistics.
    """
    measured = [trial["meta"] for trial in trials if trial["meta"]]
    crs_names = sorted({name for meta in measured for name in meta.get("crs", {})})
    return {
        "group_id": group_id,
        "requested": requested,
        "completed": len(measured),
        "outcomes": dict(Counter(trial["outcome"] for trial in trials)),
        "trials": [
            {
                "run_id": trial["run_id"],
                "outcome": trial["outcome"],
                "duration_seconds": ((trial["meta"] or {}).get("run") or {}).get(
                    "duration_seconds"
                ),
            }
            for trial in trials
        ],
        "totals": _scope_stats([meta.get("totals", {}) for meta in measured]),
        "crs": {
            name: _scope_stats(
                [meta["crs"][name] for meta in measured if name in meta.get("crs", {})]
            )
            for name in crs_names
        },
    }


def show_trials_summary(summary: dict, summary_file: Path) -> None:
    console = get_console()
    completed = summary["completed"]
    outcomes = ", ".join(
        f"{outcome} {count}" for outcome, count in sorted(summary["outcomes"].items())
    )
    console.print()
    console.print(
        f"[bold green]Trial Results[/bold green] "
        f"({completed}/{summary['requested']} completed: {outcomes})"
    )

    scopes = list(summary["crs"].items())
    if len(scopes) > 1:
        scopes.append(("all CRSs", summary["totals"]))
    rows = [
        (name, key, stats)
        for name, scope in scopes
        for key, stats in scope["artifacts"].items()
        if stats["found_in"]
    ]
    if not rows:
        console.print("  No artifacts were found in any trial.", style="yellow")
        console.print(f"  Summary: {summary_file}", style="dim")
        return

    show_first = any(stats["first_seconds"] for _, _, stats in rows)
    table = Table(show_edge=False, header_style="bold")
    table.add_column("CRS", no_wrap=True)
    table.add_column("Artifact", no_wrap=True)
    table.add_column("Found in", justify="right")
    table.add_column("Count min/med/max", justify="right")
    if show_first:
        table.add_column("First (median)", justify="right")

    for name, key, stats in rows:
        count = stats["count"]
        first = stats["first_seconds"]
        cells = [
            name,
            ARTIFACT_LABELS.get(key, key),
            f"{stats['found_in']}/{completed}",
            f"{count['min']} / {count['median']:g} / {count['max']}",
        ]
        if show_first:
            cells.append(format_seconds(first["median"]) if first else "-")
        table.add_row(*cells)

    console.print(table)
    console.print(f"  Summary: {summary_file}", style="dim")
