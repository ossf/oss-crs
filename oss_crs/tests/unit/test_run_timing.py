# SPDX-License-Identifier: MIT
"""Run outcome, run-window timing and the end-of-run summary (issue #600)."""

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from oss_crs.src.crs_compose import CRSCompose, RunWindow, run_outcome
from oss_crs.src.ui import MultiTaskProgress, TaskResult, format_duration
from oss_crs.src.workdir import WorkDir


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (TaskResult(success=True), "success"),
        (
            TaskResult(success=True, interrupted=True, interrupt_reason="early_exit"),
            "early_exit",
        ),
        (
            TaskResult(success=False, interrupted=True, interrupt_reason="timeout"),
            "timeout",
        ),
        (
            TaskResult(success=False, interrupted=True, interrupt_reason="user"),
            "interrupted",
        ),
        (TaskResult(success=False, error="boom"), "error"),
    ],
)
def test_run_outcome(result: TaskResult, expected: str) -> None:
    assert run_outcome(result) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0s"),
        (3.1, "3s"),
        (59.6, "1m00s"),
        (252.4, "4m12s"),
        (3600.0, "1h00m00s"),
        (3725, "1h02m05s"),
    ],
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected


def test_earliest_data_file_ctime_skips_hidden_and_old_files(tmp_path: Path) -> None:
    assert WorkDir.earliest_data_file_ctime(tmp_path / "missing") is None
    assert WorkDir.earliest_data_file_ctime(tmp_path) is None

    (tmp_path / ".partial").write_text("x")
    (tmp_path / "subdir").mkdir()
    assert WorkDir.earliest_data_file_ctime(tmp_path) is None

    pov = tmp_path / "pov"
    pov.write_text("x")
    # An old mtime, as rsync leaves on a seed copied from an existing corpus,
    # must not move the time the file landed here.
    os.utime(pov, (0, 0))
    ctime = WorkDir.earliest_data_file_ctime(tmp_path)
    assert ctime == pov.stat().st_ctime
    assert ctime > 0

    assert WorkDir.earliest_data_file_ctime(tmp_path, not_before=ctime + 5) is None


class _FakeProgress:
    def __init__(self, result=None, exc=None):
        self._result = result
        self._exc = exc

    def docker_compose_up(self, _project, _path):
        if self._exc is not None:
            raise self._exc
        return self._result


def _run_env(progress, window: RunWindow) -> TaskResult:
    compose_file = SimpleNamespace(docker_compose=Path("docker-compose.yaml"))
    return CRSCompose._CRSCompose__run_local_running_env(  # type: ignore[attr-defined]
        SimpleNamespace(), "proj", compose_file, progress, window
    )


def test_run_window_covers_compose_up() -> None:
    window = RunWindow()
    ret = _run_env(_FakeProgress(TaskResult(success=True)), window)

    assert ret.success
    assert window.started_at is not None
    assert window.finished_at is not None
    assert window.started_at.tzinfo is not None
    assert window.started_at <= window.finished_at


def test_run_window_ends_at_stop_request() -> None:
    """A deadline or early exit ends the window when the stop is requested,
    so the graceful shutdown that follows is not counted."""
    window = RunWindow()
    stop_at = time.time() - 20.0
    result = TaskResult(
        success=False,
        interrupted=True,
        interrupt_reason="timeout",
        stop_requested_at=stop_at,
    )
    _run_env(_FakeProgress(result), window)

    assert window.finished_at is not None
    assert window.finished_at.timestamp() == pytest.approx(stop_at)


def test_run_window_creates_sentinel(tmp_path: Path) -> None:
    sentinel = tmp_path / "run" / ".run-window-start"
    window = RunWindow(sentinel=sentinel)
    _run_env(_FakeProgress(TaskResult(success=True)), window)

    assert sentinel.is_file()
    assert window.reference_timestamp() == sentinel.stat().st_ctime


def test_run_window_reference_falls_back_to_host_clock(tmp_path: Path) -> None:
    window = RunWindow(sentinel=tmp_path / "missing")
    assert window.reference_timestamp() is None
    window.open()  # parent exists, so the sentinel is created
    (tmp_path / "missing").unlink()
    assert window.started_at is not None
    assert window.reference_timestamp() == window.started_at.timestamp()


def test_timeout_records_stop_request_time() -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    progress.deadline = time.monotonic() + 0.5
    before = time.time()
    ret = progress.run_command_with_streaming_output(
        [sys.executable, "-c", "import time; time.sleep(30)"]
    )

    assert ret.interrupt_reason == "timeout"
    assert ret.stop_requested_at is not None
    assert before <= ret.stop_requested_at <= time.time()


def test_run_window_closes_when_compose_up_raises() -> None:
    window = RunWindow()
    with pytest.raises(KeyboardInterrupt):
        _run_env(_FakeProgress(exc=KeyboardInterrupt()), window)
    assert window.started_at is not None
    assert window.finished_at is not None


def test_show_run_result_prints_outcome_and_first_artifact(tmp_path: Path) -> None:
    submit = tmp_path / "SUBMIT_DIR"
    (submit / "povs").mkdir(parents=True)
    for i in range(3):
        (submit / "povs" / f"pov-{i}").write_text("x")
    (submit / "seeds").mkdir()
    (submit / "seeds" / "seed").write_text("x")

    progress = MultiTaskProgress(tasks=[], title="test")
    progress.show_run_result(
        [
            {
                "name": "my-crs",
                "submit_dir": submit,
                "first_artifact_seconds": {"povs": 252.4, "seeds": 3.1},
            }
        ],
        run_info={"outcome": "timeout", "duration_seconds": 3600.0},
    )

    text = progress._deferred_prints[-1].plain
    assert "Outcome: timeout after 1h00m00s" in text
    assert "POVs: 3 (first after 4m12s)" in text
    assert "Seeds: 1 (first after 3s)" in text
    assert "Patches: 0\n" in text


def test_show_run_result_without_timing_is_unchanged(tmp_path: Path) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    progress.show_run_result([{"name": "my-crs", "submit_dir": tmp_path}])

    text = progress._deferred_prints[-1].plain
    assert "Outcome" not in text
    assert "first after" not in text
    assert "POVs: 0\n" in text
