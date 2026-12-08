# SPDX-License-Identifier: MIT
import argparse
import json
import sys

import pytest
from rich.console import Console

import oss_crs.src.cli.crs_compose as cli_module
import oss_crs.src.trials as trials_module
from oss_crs.src.cli.discovery import discover_artifact_dirs
from oss_crs.src.crs_compose import CRSCompose
from oss_crs.src.trials import (
    format_seconds,
    show_trials_summary,
    summarize_trials,
    trial_outcome,
)
from oss_crs.src.ui import TaskResult
from oss_crs.src.utils import normalize_run_id
from oss_crs.src.workdir import WorkDir

SANITIZER = "address"


def _meta(crs_povs, crs_first, duration=3600.0, credits=0.5):
    crs = {
        name: {
            "artifacts": {"povs": povs, "seeds": 10},
            "first_artifact_seconds": {"povs": crs_first.get(name), "seeds": 1.0},
            "llm": {"credits_used": credits},
        }
        for name, povs in crs_povs.items()
    }
    firsts = [s for s in crs_first.values() if s is not None]
    return {
        "run": {"duration_seconds": duration, "outcome": "timeout"},
        "totals": {
            "artifacts": {"povs": sum(crs_povs.values()), "seeds": 10 * len(crs)},
            "first_artifact_seconds": {"povs": min(firsts) if firsts else None},
            "llm": {"credits_used": credits * len(crs)},
        },
        "crs": crs,
    }


def test_summarize_trials_spreads_results_across_trials():
    trials = [
        {
            "run_id": "exp-t1",
            "outcome": "timeout",
            "meta": _meta({"crs-a": 2, "crs-b": 0}, {"crs-a": 120.0}),
        },
        {
            "run_id": "exp-t2",
            "outcome": "timeout",
            "meta": _meta({"crs-a": 0, "crs-b": 1}, {"crs-b": 600.0}),
        },
        {
            "run_id": "exp-t3",
            "outcome": "early_exit",
            "meta": _meta({"crs-a": 1, "crs-b": 0}, {"crs-a": 300.0}, 300.0),
        },
        {"run_id": "exp-t4", "outcome": "error", "meta": None},
    ]

    summary = summarize_trials("exp", 4, trials)

    assert summary["requested"] == 4
    assert summary["completed"] == 3
    assert summary["outcomes"] == {"timeout": 2, "early_exit": 1, "error": 1}
    assert [t["duration_seconds"] for t in summary["trials"]] == [
        3600.0,
        3600.0,
        300.0,
        None,
    ]
    crs_a = summary["crs"]["crs-a"]["artifacts"]["povs"]
    assert crs_a["found_in"] == 2
    assert crs_a["count"] == {"min": 0, "median": 1, "max": 2}
    assert crs_a["first_seconds"] == {"min": 120.0, "median": 210.0, "max": 300.0}
    assert summary["crs"]["crs-b"]["artifacts"]["povs"]["found_in"] == 1
    assert summary["totals"]["artifacts"]["povs"]["found_in"] == 3
    assert summary["totals"]["artifacts"]["povs"]["first_seconds"]["median"] == 300.0
    assert summary["totals"]["artifacts"]["patches"]["first_seconds"] is None
    assert summary["crs"]["crs-a"]["llm_credits_used"]["median"] == 0.5


def test_summarize_trials_without_completed_trials():
    summary = summarize_trials(
        "exp", 2, [{"run_id": "exp-t1", "outcome": "error", "meta": None}]
    )

    assert summary["completed"] == 0
    assert summary["crs"] == {}
    assert summary["totals"]["artifacts"]["povs"] == {
        "found_in": 0,
        "count": None,
        "first_seconds": None,
    }
    assert summary["totals"]["llm_credits_used"] is None


def _capture_summary(monkeypatch, summary, tmp_path):
    console = Console(record=True, width=200)
    monkeypatch.setattr(trials_module, "get_console", lambda: console)
    show_trials_summary(summary, tmp_path / "trials.json")
    return console.export_text()


def test_show_trials_summary_lists_found_artifacts(monkeypatch, tmp_path):
    summary = summarize_trials(
        "exp",
        2,
        [
            {
                "run_id": "t1",
                "outcome": "timeout",
                "meta": _meta({"crs-a": 3}, {"crs-a": 252.0}),
            },
            {"run_id": "t2", "outcome": "timeout", "meta": _meta({"crs-a": 0}, {})},
        ],
    )

    text = _capture_summary(monkeypatch, summary, tmp_path)

    assert "2/2 completed: timeout 2" in text
    assert "POVs" in text and "1/2" in text and "0 / 1.5 / 3" in text
    assert "4m12s" in text
    assert "all CRSs" not in text
    assert str(tmp_path / "trials.json") in text


def test_show_trials_summary_without_findings(monkeypatch, tmp_path):
    summary = summarize_trials(
        "exp", 1, [{"run_id": "t1", "outcome": "error", "meta": None}]
    )

    text = _capture_summary(monkeypatch, summary, tmp_path)

    assert "No artifacts were found in any trial." in text


_RESULTS = {
    "success": TaskResult(success=True),
    "early_exit": TaskResult(
        success=True, interrupted=True, interrupt_reason="early_exit"
    ),
    "timeout": TaskResult(success=False, interrupted=True, interrupt_reason="timeout"),
    "interrupted": TaskResult(success=False, interrupted=True, interrupt_reason="user"),
    "error": TaskResult(success=False),
}


@pytest.mark.parametrize("outcome", sorted(_RESULTS))
def test_trial_outcome(outcome):
    assert trial_outcome(_RESULTS[outcome]) == outcome


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0.4, "0s"), (59.9, "59s"), (61, "1m01s"), (3725, "1h02m05s")],
)
def test_format_seconds(seconds, expected):
    assert format_seconds(seconds) == expected


class _FakeCompose:
    def __init__(self, work_dir, outcomes, build_id="build-1"):
        self.work_dir = work_dir
        self.outcomes = list(outcomes)
        self.build_id = build_id
        self.calls = []
        self.deadlines = []
        self._last_run_result = None

    def _resolve_target_build_options(self, target, *, sanitizer=None):
        return (sanitizer or SANITIZER, "libfuzzer", "x86_64")

    def set_deadline(self, deadline):
        self.deadlines.append(deadline)

    def run(self, target, run_id=None, build_id=None, sanitizer=None, **kwargs):
        self.calls.append({"run_id": run_id, "build_id": build_id, **kwargs})
        outcome, code = self.outcomes.pop(0)
        if outcome == "ctrl-c":
            raise KeyboardInterrupt
        if outcome is None:
            return code
        self.work_dir.write_build_id_for_run(run_id, sanitizer, self.build_id)
        self.work_dir.write_run_meta_for_run(
            run_id, sanitizer, _meta({"crs-a": 1}, {"crs-a": 60.0})
        )
        self._last_run_result = _RESULTS[outcome]
        return code

    _read_json_file = staticmethod(CRSCompose._read_json_file)
    run_trials = CRSCompose.run_trials


@pytest.fixture
def work_dir(tmp_path):
    return WorkDir(tmp_path / "work")


def _summary_file(work_dir, group_id):
    return work_dir.get_trials_file(group_id, SANITIZER)


def test_run_trials_runs_each_trial_with_own_id_and_timeout(work_dir):
    compose = _FakeCompose(
        work_dir, [("timeout", 124), ("timeout", 124), ("early_exit", 0)]
    )

    rc = compose.run_trials(None, 3, run_id="Exp One", timeout=600, early_exit=True)

    assert rc == 124
    run_ids = [call["run_id"] for call in compose.calls]
    assert [rid.rsplit("-", 1)[0] for rid in run_ids] == [
        "exp-one-t1",
        "exp-one-t2",
        "exp-one-t3",
    ]
    assert [call["build_id"] for call in compose.calls] == [None, "build-1", "build-1"]
    assert all(call["early_exit"] for call in compose.calls)
    assert len(compose.deadlines) == 3
    assert compose.deadlines == sorted(compose.deadlines)

    summary = json.loads(
        _summary_file(work_dir, normalize_run_id("Exp One")).read_text()
    )
    assert summary["completed"] == 3
    assert [t["run_id"] for t in summary["trials"]] == run_ids
    assert summary["totals"]["artifacts"]["povs"]["found_in"] == 3


def test_run_trials_without_timeout_leaves_deadline_alone(work_dir):
    compose = _FakeCompose(work_dir, [("success", 0), ("success", 0)])

    assert compose.run_trials(None, 2, run_id="exp") == 0
    assert compose.deadlines == []


def test_run_trials_stops_after_user_interrupt(work_dir):
    compose = _FakeCompose(
        work_dir, [("timeout", 124), ("interrupted", 124), ("timeout", 124)]
    )

    rc = compose.run_trials(None, 3, run_id="exp")

    assert rc == 124
    assert len(compose.calls) == 2
    summary = json.loads(_summary_file(work_dir, normalize_run_id("exp")).read_text())
    assert summary["requested"] == 3
    assert summary["outcomes"] == {"timeout": 1, "interrupted": 1}


def test_run_trials_keeps_summary_when_interrupted_between_trials(work_dir):
    compose = _FakeCompose(
        work_dir, [("timeout", 124), ("ctrl-c", 0), ("timeout", 124)]
    )

    assert compose.run_trials(None, 3, run_id="exp") == 124
    assert len(compose.calls) == 2
    summary = json.loads(_summary_file(work_dir, normalize_run_id("exp")).read_text())
    assert summary["completed"] == 1
    assert summary["outcomes"] == {"timeout": 1, "interrupted": 1}


def test_run_trials_reraises_interrupt_in_first_trial(work_dir):
    compose = _FakeCompose(work_dir, [("ctrl-c", 0)])

    with pytest.raises(KeyboardInterrupt):
        compose.run_trials(None, 2, run_id="exp")
    assert work_dir.iter_trial_groups() == []


def test_run_trials_aborts_when_first_trial_cannot_start(work_dir):
    compose = _FakeCompose(work_dir, [(None, 1), ("timeout", 124)])

    assert compose.run_trials(None, 2, run_id="exp") == 1
    assert len(compose.calls) == 1
    assert work_dir.iter_trial_groups() == []


def test_run_trials_records_later_failure_and_keeps_going(work_dir):
    compose = _FakeCompose(work_dir, [("timeout", 124), (None, 1), ("timeout", 124)])

    assert compose.run_trials(None, 3, run_id="exp") == 1
    assert len(compose.calls) == 3
    summary = json.loads(_summary_file(work_dir, normalize_run_id("exp")).read_text())
    assert summary["completed"] == 2
    assert summary["outcomes"] == {"timeout": 2, "error": 1}


def test_run_trials_generates_group_id(work_dir):
    compose = _FakeCompose(work_dir, [("success", 0), ("success", 0)])

    compose.run_trials(None, 2)

    groups = work_dir.iter_trial_groups()
    assert len(groups) == 1
    assert all(
        call["run_id"].startswith(groups[0].name.rsplit("-", 1)[0])
        for call in compose.calls
    )


def test_clean_discovers_trial_groups(work_dir):
    trials_file = work_dir.get_trials_file("exp", SANITIZER)
    trials_file.parent.mkdir(parents=True)
    trials_file.write_text("{}")
    work_dir.write_build_id_for_run("exp-t1", SANITIZER, "b1")

    assert set(discover_artifact_dirs(work_dir, "run")) == {
        work_dir.get_run_dir("exp-t1", SANITIZER),
        trials_file.parent,
    }
    assert discover_artifact_dirs(work_dir, "build-target") == []
    assert [r.run_id for r in work_dir.iter_runs()] == ["exp-t1"]


def test_trials_flag_rejects_values_below_one():
    parser = argparse.ArgumentParser()
    cli_module.add_run_command(parser.add_subparsers(dest="command"))
    base = ["run", "--compose-file", "c.yaml", "--fuzz-proj-path", "/tmp/t"]

    assert parser.parse_args(base).trials == 1
    assert parser.parse_args([*base, "--trials", "5"]).trials == 5
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--trials", "0"])


class _CliCompose:
    def __init__(self):
        self.calls = []
        self.deadline = None

    def set_deadline(self, deadline):
        self.deadline = deadline

    def run(self, target, **kwargs):
        self.calls.append(("run", kwargs))
        return 0

    def run_trials(self, target, trials, **kwargs):
        self.calls.append(("run_trials", {"trials": trials, **kwargs}))
        return 0


def _run_cli(monkeypatch, tmp_path, *extra):
    compose = _CliCompose()
    monkeypatch.setattr(
        cli_module.CRSCompose, "from_yaml_file", lambda *a, **k: compose
    )
    monkeypatch.setattr(cli_module, "init_target_from_args", lambda *a, **k: object())
    monkeypatch.setattr(cli_module, "_resolve_source_only", lambda *a: False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "oss-crs",
            "run",
            "--compose-file",
            str(tmp_path / "c.yaml"),
            "--fuzz-proj-path",
            str(tmp_path),
            "--target-harness",
            "fuzz",
            *extra,
        ],
    )
    return compose, cli_module.cli()


def test_cli_routes_trials_with_per_trial_timeout(monkeypatch, tmp_path):
    compose, result = _run_cli(
        monkeypatch, tmp_path, "--trials", "3", "--timeout", "60"
    )

    assert result is True
    assert compose.deadline is None
    ((name, kwargs),) = compose.calls
    assert name == "run_trials"
    assert kwargs["trials"] == 3
    assert kwargs["timeout"] == 60
    assert "prompt_forward_artifacts" not in kwargs


def test_cli_single_run_is_unchanged(monkeypatch, tmp_path):
    compose, result = _run_cli(monkeypatch, tmp_path, "--timeout", "60")

    assert result is True
    assert compose.deadline is not None
    ((name, kwargs),) = compose.calls
    assert name == "run"
    assert kwargs["prompt_forward_artifacts"] is False


def test_cli_rejects_trials_with_forward_artifacts_prompt(
    monkeypatch, tmp_path, capsys
):
    compose, result = _run_cli(
        monkeypatch, tmp_path, "--trials", "2", "--forward-artifacts"
    )

    assert result is False
    assert compose.calls == []
    assert "--trials needs explicit run ids" in capsys.readouterr().err


def test_show_trials_summary_hides_first_column_without_timing(monkeypatch, tmp_path):
    meta = _meta({"crs-a": 2, "crs-b": 1}, {})
    for scope in [meta["totals"], *meta["crs"].values()]:
        scope.pop("first_artifact_seconds")
    summary = summarize_trials(
        "exp", 1, [{"run_id": "t1", "outcome": "timeout", "meta": meta}]
    )

    text = _capture_summary(monkeypatch, summary, tmp_path)

    assert "First (median)" not in text
    assert "all CRSs" in text


def test_run_trials_ignores_stale_meta_from_reused_run_id(work_dir):
    stale_id = normalize_run_id("exp-t2")
    work_dir.write_run_meta_for_run(stale_id, SANITIZER, _meta({"crs-a": 9}, {}))
    compose = _FakeCompose(work_dir, [("timeout", 124), (None, 1)])

    assert compose.run_trials(None, 2, run_id="exp") == 1
    summary = json.loads(_summary_file(work_dir, normalize_run_id("exp")).read_text())
    assert summary["completed"] == 1
    assert summary["totals"]["artifacts"]["povs"]["count"]["max"] == 1
