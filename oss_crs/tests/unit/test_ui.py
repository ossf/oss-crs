# SPDX-License-Identifier: MIT
"""Unit tests for MultiTaskProgress cleanup semantics."""

import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from oss_crs.src.ui import (
    MAX_ERROR_OUTPUT_LINES,
    MultiTaskProgress,
    TaskResult,
    _tail_output,
)


def test_run_added_tasks_fails_on_cleanup_failure_by_default() -> None:
    progress = MultiTaskProgress(tasks=[], title="test")

    progress.add_task("main", lambda p: TaskResult(success=True))
    progress.add_cleanup_task("cleanup", lambda p: TaskResult(success=False, error="x"))

    result = progress.run_added_tasks()

    assert result.success is False


def test_run_added_tasks_can_ignore_cleanup_failure() -> None:
    progress = MultiTaskProgress(tasks=[], title="test")

    progress.add_task("main", lambda p: TaskResult(success=True))
    progress.add_cleanup_task("cleanup", lambda p: TaskResult(success=False, error="x"))

    result = progress.run_added_tasks(cleanup_failure_is_error=False)

    assert result.success is True


def test_docker_compose_down_prunes_project_scoped_images(monkeypatch) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    docker_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, **_kwargs):
        docker_cmds.append(cmd)
        if cmd[:6] == [
            "docker",
            "compose",
            "-p",
            "proj",
            "-f",
            "/tmp/docker-compose.yml",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:5] == [
            "docker",
            "image",
            "ls",
            "--filter",
            "label=com.docker.compose.project=proj",
        ]:
            return SimpleNamespace(
                returncode=0, stdout="proj-svc-label:latest\n", stderr=""
            )
        if cmd[:3] == ["docker", "image", "ls"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "proj-svc1:latest\n"
                    "other:latest\n"
                    "proj-svc2:latest\n"
                    "oss-crs-litellm-key-gen:latest\n"
                ),
                stderr="",
            )
        if cmd[:4] == ["docker", "image", "inspect", "--format"]:
            ref = cmd[5]
            if ref == "proj-svc1:latest":
                return SimpleNamespace(
                    returncode=0, stdout="sha256:svc1 proj\n", stderr=""
                )
            if ref == "proj-svc2:latest":
                return SimpleNamespace(
                    returncode=0, stdout="sha256:svc2 proj\n", stderr=""
                )
            return SimpleNamespace(
                returncode=0, stdout="sha256:other other\n", stderr=""
            )
        if cmd[:4] == ["docker", "image", "rm", "-f"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:4] == ["docker", "image", "prune", "-f"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)
    result = progress.docker_compose_down("proj", Path("/tmp/docker-compose.yml"))

    assert result.success is True
    assert [
        "docker",
        "compose",
        "-p",
        "proj",
        "-f",
        "/tmp/docker-compose.yml",
        "down",
        "-v",
        "--rmi",
        "local",
        "--remove-orphans",
    ] in docker_cmds
    assert [
        "docker",
        "image",
        "ls",
        "--filter",
        "label=com.docker.compose.project=proj",
        "--format",
        "{{.Repository}}:{{.Tag}}",
    ] in docker_cmds
    assert [
        "docker",
        "image",
        "ls",
        "--format",
        "{{.Repository}}:{{.Tag}}",
    ] in docker_cmds
    assert [
        "docker",
        "image",
        "rm",
        "-f",
        "proj-svc-label:latest",
        "proj-svc1:latest",
        "proj-svc2:latest",
    ] in docker_cmds


def test_docker_compose_down_attempts_image_cleanup_even_on_down_failure(
    monkeypatch,
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    docker_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, **_kwargs):
        docker_cmds.append(cmd)
        if cmd[:6] == [
            "docker",
            "compose",
            "-p",
            "proj",
            "-f",
            "/tmp/docker-compose.yml",
        ]:
            return SimpleNamespace(returncode=1, stdout="x", stderr="y")
        if cmd[:5] == [
            "docker",
            "image",
            "ls",
            "--filter",
            "label=com.docker.compose.project=proj",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["docker", "image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="proj-svc1:latest\n", stderr="")
        if cmd[:4] == ["docker", "image", "inspect", "--format"]:
            return SimpleNamespace(returncode=0, stdout="sha256:svc1 proj\n", stderr="")
        if cmd[:4] == ["docker", "image", "rm", "-f"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:4] == ["docker", "image", "prune", "-f"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)
    result = progress.docker_compose_down("proj", Path("/tmp/docker-compose.yml"))

    assert result.success is False
    assert [
        "docker",
        "image",
        "ls",
        "--format",
        "{{.Repository}}:{{.Tag}}",
    ] in docker_cmds


def test_docker_compose_down_adds_warning_on_image_rm_failure(monkeypatch) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    progress._current_task = "cleanup"
    progress.task_notes["cleanup"] = []

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[:6] == [
            "docker",
            "compose",
            "-p",
            "proj",
            "-f",
            "/tmp/docker-compose.yml",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:5] == [
            "docker",
            "image",
            "ls",
            "--filter",
            "label=com.docker.compose.project=proj",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["docker", "image", "ls"]:
            return SimpleNamespace(returncode=0, stdout="proj-svc1:latest\n", stderr="")
        if cmd[:4] == ["docker", "image", "inspect", "--format"]:
            return SimpleNamespace(returncode=0, stdout="sha256:svc1 proj\n", stderr="")
        if cmd[:4] == ["docker", "image", "rm", "-f"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="rm failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)
    result = progress.docker_compose_down("proj", Path("/tmp/docker-compose.yml"))

    assert result.success is True
    assert any("could not be removed" in n for n in progress.task_notes["cleanup"])


def test_docker_compose_down_does_not_remove_prefix_collision_images(
    monkeypatch,
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    docker_cmds: list[list[str]] = []

    def fake_subprocess_run(cmd, **_kwargs):
        docker_cmds.append(cmd)
        if cmd[:6] == [
            "docker",
            "compose",
            "-p",
            "proj",
            "-f",
            "/tmp/docker-compose.yml",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:5] == [
            "docker",
            "image",
            "ls",
            "--filter",
            "label=com.docker.compose.project=proj",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["docker", "image", "ls"]:
            return SimpleNamespace(
                returncode=0,
                stdout="proj-owned:latest\nproj-collision:latest\n",
                stderr="",
            )
        if cmd[:4] == ["docker", "image", "inspect", "--format"]:
            ref = cmd[5]
            if ref == "proj-owned:latest":
                return SimpleNamespace(
                    returncode=0, stdout="sha256:owned proj\n", stderr=""
                )
            return SimpleNamespace(
                returncode=0, stdout="sha256:collision someone-else\n", stderr=""
            )
        if cmd[:4] == ["docker", "image", "rm", "-f"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)
    result = progress.docker_compose_down("proj", Path("/tmp/docker-compose.yml"))

    assert result.success is True
    assert ["docker", "image", "rm", "-f", "proj-owned:latest"] in docker_cmds


def test_docker_compose_down_warns_when_image_list_fails(monkeypatch) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    progress._current_task = "cleanup"
    progress.task_notes["cleanup"] = []

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[:6] == [
            "docker",
            "compose",
            "-p",
            "proj",
            "-f",
            "/tmp/docker-compose.yml",
        ]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:5] == [
            "docker",
            "image",
            "ls",
            "--filter",
            "label=com.docker.compose.project=proj",
        ]:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        if cmd[:3] == ["docker", "image", "ls"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)
    result = progress.docker_compose_down("proj", Path("/tmp/docker-compose.yml"))

    assert result.success is True
    assert any("compose-labeled images" in n for n in progress.task_notes["cleanup"])
    assert any("cleanup fallback" in n for n in progress.task_notes["cleanup"])


def test_check_failed_containers_ignores_helper_teardown_exit(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  crs-codex_inc-builder-asan:
    image: test
    attach: false
    restart: on-failure:3
    healthcheck:
      test: ["CMD", "true"]
  oss-crs-exchange:
    image: test
    attach: false
""".strip()
    )

    def fake_subprocess_run(cmd, **_kwargs):
        assert cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "crs-codex_patcher:0:proj-crs-codex_patcher-1\n"
                "crs-codex_inc-builder-asan:137:proj-crs-codex_inc-builder-asan-1\n"
                "oss-crs-exchange:143:proj-oss-crs-exchange-1\n"
            ),
            stderr="",
        )

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress._check_failed_containers(
        "proj", compose_path, {"crs-codex_inc-builder-asan", "oss-crs-exchange"}
    )

    assert result.success is True


def test_check_failed_containers_reports_unsuppressed_helper_failures(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  crs-codex_inc-builder-asan:
    image: test
    attach: false
    restart: on-failure:3
""".strip()
    )

    def fake_subprocess_run(cmd, **_kwargs):
        assert cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "crs-codex_patcher:0:proj-crs-codex_patcher-1\n"
                "crs-codex_inc-builder-asan:1:proj-crs-codex_inc-builder-asan-1\n"
            ),
            stderr="",
        )

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress._check_failed_containers("proj", compose_path)

    assert result.success is False
    assert "proj-crs-codex_inc-builder-asan-1 (exit 1)" in result.error


def test_check_failed_containers_still_reports_non_helper_failures(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  oss-crs-exchange:
    image: test
    attach: false
    restart: on-failure:3
""".strip()
    )

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "crs-codex_patcher:1:proj-crs-codex_patcher-1\n"
                    "oss-crs-exchange:137:proj-oss-crs-exchange-1\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress._check_failed_containers("proj", compose_path)

    assert result.success is False
    assert "proj-crs-codex_patcher-1 (exit 1)" in result.error


def test_docker_compose_up_ignores_helper_teardown_after_primary_exit(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  oss-crs-exchange:
    image: test
    attach: false
    restart: on-failure:3
""".strip()
    )

    monkeypatch.setattr(
        progress,
        "run_command_with_streaming_output",
        lambda **_kwargs: TaskResult(success=True, output="compose up ok"),
    )

    class StreamingStdout:
        def __init__(self, initial_lines: list[str]):
            self._lines = initial_lines[:]
            self._closed = False
            self._condition = threading.Condition()

        def push(self, line: str) -> None:
            with self._condition:
                self._lines.append(line)
                self._condition.notify_all()

        def close(self) -> None:
            with self._condition:
                self._closed = True
                self._condition.notify_all()

        def readline(self) -> str:
            with self._condition:
                while not self._lines and not self._closed:
                    self._condition.wait(timeout=1)
                if self._lines:
                    return self._lines.pop(0)
                return ""

    class FakeProcess:
        def __init__(self, initial_lines: list[str]):
            self.stdout = StreamingStdout(initial_lines)

        def terminate(self):
            self.stdout.close()

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.stdout.close()

    process = FakeProcess(
        [
            '{"type":"container","action":"die","service":"crs-codex_patcher","timeNano":200,'
            '"attributes":{"exitCode":"0"}}\n'
        ]
    )

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: process,
    )

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[-1] == "stop":
            process.stdout.push(
                '{"type":"container","action":"die","service":"oss-crs-exchange","timeNano":300,'
                '"attributes":{"exitCode":"137"}}\n'
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "crs-codex_patcher:0:proj-crs-codex_patcher-1\n"
                    "oss-crs-exchange:137:proj-oss-crs-exchange-1\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress.docker_compose_up("proj", compose_path)

    assert result.success is True


def test_get_ignored_helper_exit_services_sorts_out_of_order_events() -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    event_lines = [
        '{"type":"container","action":"die","service":"oss-crs-exchange","timeNano":300,'
        '"attributes":{"exitCode":"137"}}',
        '{"type":"container","action":"die","service":"crs-codex_patcher","timeNano":200,'
        '"attributes":{"exitCode":"0"}}',
        '{"type":"container","action":"die","service":"oss-crs-exchange","timeNano":100,'
        '"attributes":{"exitCode":"1"}}',
    ]

    ignored = progress._get_ignored_helper_exit_services(
        event_lines, {"oss-crs-exchange"}
    )

    assert ignored == set()


def test_docker_compose_up_reports_helper_failure_before_primary_exit(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  oss-crs-exchange:
    image: test
    attach: false
    restart: on-failure:3
""".strip()
    )

    monkeypatch.setattr(
        progress,
        "run_command_with_streaming_output",
        lambda **_kwargs: TaskResult(success=True, output="compose up ok"),
    )

    class FakeProcess:
        def __init__(self, lines: str):
            self.stdout = io.StringIO(lines)

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            return None

    event_lines = (
        '{"type":"container","action":"die","service":"oss-crs-exchange","timeNano":100,'
        '"attributes":{"exitCode":"1"}}\n'
        '{"type":"container","action":"die","service":"crs-codex_patcher","timeNano":200,'
        '"attributes":{"exitCode":"0"}}\n'
    )

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(event_lines),
    )

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[-1] == "stop":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "crs-codex_patcher:0:proj-crs-codex_patcher-1\n"
                    "oss-crs-exchange:1:proj-oss-crs-exchange-1\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress.docker_compose_up("proj", compose_path)

    assert result.success is False
    assert "proj-oss-crs-exchange-1 (exit 1)" in result.error


def test_parse_compose_event_time_accepts_rfc3339_timestamp() -> None:
    progress = MultiTaskProgress(tasks=[], title="test")

    parsed = progress._parse_compose_event_time(
        {"time": "2026-03-11T03:58:14.2193853Z"}
    )

    assert parsed > 0


def test_docker_compose_up_falls_back_to_running_helpers_when_events_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    progress = MultiTaskProgress(tasks=[], title="test")
    compose_path = tmp_path / "docker-compose.yml"
    compose_path.write_text(
        """
services:
  crs-codex_patcher:
    image: test
  oss-crs-exchange:
    image: test
    attach: false
    restart: on-failure:3
""".strip()
    )

    monkeypatch.setattr(
        progress,
        "run_command_with_streaming_output",
        lambda **_kwargs: TaskResult(success=True, output="compose up ok"),
    )
    monkeypatch.setattr(
        progress,
        "_start_compose_event_collection",
        lambda *_args, **_kwargs: ([], lambda: None, False),
    )

    def fake_subprocess_run(cmd, **_kwargs):
        if cmd[-2:] == ["--format", "{{.Service}}"]:
            return SimpleNamespace(
                returncode=0,
                stdout="oss-crs-exchange\n",
                stderr="",
            )
        if cmd[-1] == "stop":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[-2:] == ["--format", "{{.Service}}:{{.ExitCode}}:{{.Name}}"]:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "crs-codex_patcher:0:proj-crs-codex_patcher-1\n"
                    "oss-crs-exchange:143:proj-oss-crs-exchange-1\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("oss_crs.src.ui.subprocess.run", fake_subprocess_run)

    result = progress.docker_compose_up("proj", compose_path)

    assert result.success is True


def test_run_command_with_streaming_output_prints_plain_logs_when_headless(
    monkeypatch,
) -> None:
    console_output = io.StringIO()
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=console_output, force_interactive=False, width=120),
    )

    class FakeStdout:
        def __init__(self, lines: list[str]):
            self._lines = lines

        def readline(self) -> str:
            if self._lines:
                return self._lines.pop(0)
            return ""

    class FakeProcess:
        def __init__(self, lines: list[str]):
            self.stdout = FakeStdout(lines)
            self.returncode = 0

        def wait(self, timeout=None):
            return self.returncode

        def terminate(self):
            self.returncode = 143

        def kill(self):
            self.returncode = 137

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: FakeProcess(["line 1\n", "line 2\n"]),
    )

    progress.add_task(
        "stream",
        lambda p: p.run_command_with_streaming_output(["fake", "cmd"]),
    )

    with progress:
        result = progress.run_added_tasks()

    assert result.success is True
    output = console_output.getvalue()
    assert "line 1" in output
    assert "line 2" in output


class _FakeStreamingStdout:
    def __init__(self, lines: list[str], closed: threading.Event):
        self._lines = lines
        self._closed = closed

    def readline(self) -> str:
        if self._lines:
            return self._lines.pop(0)
        # Mimic a long-running process: block until it is terminated.
        self._closed.wait(timeout=5)
        return ""


class _FakeStreamingProcess:
    def __init__(self, lines: list[str], returncode: int, block: bool = False):
        self._closed = threading.Event()
        if not block:
            self._closed.set()
        self.stdout = _FakeStreamingStdout(lines, self._closed)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.returncode = 143
        self._closed.set()

    def kill(self):
        self.returncode = 137
        self._closed.set()


def _numbered_lines(count: int) -> list[str]:
    return [f"log line {i}\n" for i in range(count)]


def test_tail_output_keeps_short_output_intact() -> None:
    lines = ["a", "b", "c"]

    assert _tail_output(lines, max_lines=3) == "a\nb\nc"


def test_tail_output_keeps_last_lines_and_notes_omitted_count() -> None:
    lines = [str(i) for i in range(10)]

    assert _tail_output(lines, max_lines=3) == "... (7 earlier lines omitted)\n7\n8\n9"


def test_tail_output_points_to_full_logs_when_truncated() -> None:
    lines = [str(i) for i in range(10)]

    assert _tail_output(lines, max_lines=3, log_hint="/w/logs") == (
        "... (7 earlier lines omitted; full logs: /w/logs)\n7\n8\n9"
    )


def test_tail_output_omits_log_hint_when_not_truncated() -> None:
    assert _tail_output(["a", "b"], max_lines=3, log_hint="/w/logs") == "a\nb"


def test_run_command_with_streaming_output_shows_full_logs_path(
    monkeypatch,
) -> None:
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=io.StringIO(), force_interactive=False, width=120),
    )
    progress.full_logs_hint = "/work/runs/abc/logs"
    total = MAX_ERROR_OUTPUT_LINES + 1

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: _FakeStreamingProcess(
            _numbered_lines(total), returncode=1
        ),
    )

    result = progress.run_command_with_streaming_output(["fake", "cmd"])

    assert result.error is not None
    assert (
        "... (1 earlier lines omitted; full logs: /work/runs/abc/logs)" in result.error
    )


def test_run_command_with_streaming_output_truncates_failure_output(
    monkeypatch,
) -> None:
    console_output = io.StringIO()
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=console_output, force_interactive=False, width=120),
    )
    total = MAX_ERROR_OUTPUT_LINES + 150

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: _FakeStreamingProcess(
            _numbered_lines(total), returncode=1
        ),
    )

    progress.add_task(
        "stream",
        lambda p: p.run_command_with_streaming_output(["fake", "cmd"]),
    )

    with progress:
        result = progress.run_added_tasks()

    assert result.success is False
    assert result.error is not None
    assert result.error.startswith("Command failed with exit code 1:\nfake cmd\n\n")
    assert "... (150 earlier lines omitted)" in result.error
    assert f"log line {total - 1}" in result.error
    assert f"log line {total - MAX_ERROR_OUTPUT_LINES}\n" in result.error
    assert f"log line {total - MAX_ERROR_OUTPUT_LINES - 1}\n" not in result.error
    assert progress.error_info["stream"] == result.error


def test_run_command_with_streaming_output_truncates_timeout_output(
    monkeypatch,
) -> None:
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=io.StringIO(), force_interactive=False, width=120),
        deadline=time.monotonic() + 0.2,
    )
    total = MAX_ERROR_OUTPUT_LINES + 5

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: _FakeStreamingProcess(
            _numbered_lines(total), returncode=0, block=True
        ),
    )

    result = progress.run_command_with_streaming_output(["fake", "cmd"])

    assert result.success is False
    assert result.interrupted is True
    assert result.interrupt_reason == "timeout"
    assert result.error is not None
    assert result.error.startswith("■ Timed out.")
    assert "... (5 earlier lines omitted)" in result.error
    assert "log line 4\n" not in result.error
    assert f"log line {total - 1}" in result.error


def test_run_command_with_streaming_output_keeps_full_success_output(
    monkeypatch,
) -> None:
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=io.StringIO(), force_interactive=False, width=120),
    )
    total = MAX_ERROR_OUTPUT_LINES + 50

    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: _FakeStreamingProcess(
            _numbered_lines(total), returncode=0
        ),
    )

    result = progress.run_command_with_streaming_output(["fake", "cmd"])

    assert result.success is True
    assert result.output == "\n".join(f"log line {i}" for i in range(total))


def _render_error_panels(progress: MultiTaskProgress) -> str:
    console = Console(file=io.StringIO(), width=200, color_system=None)
    console.print(progress._build_display())
    output = console.file.getvalue()  # type: ignore[attr-defined]
    return output


def test_failed_ancestors_do_not_repeat_subtask_error() -> None:
    """A failure passed up unchanged is shown once, by the task that failed."""
    progress = MultiTaskProgress(tasks=[], title="test")
    root_cause = "failed to solve: no space left on device"

    def build(p: MultiTaskProgress) -> TaskResult:
        p.add_task(
            "compose build",
            lambda _p: TaskResult(success=False, error=root_cause),
        )
        return p.run_added_tasks()

    def crs(p: MultiTaskProgress) -> TaskResult:
        p.add_task("build", build)
        return p.run_added_tasks()

    progress.add_task("crs-libfuzzer", crs)
    result = progress.run_added_tasks()

    assert result.success is False
    assert result.error == root_cause
    assert progress.error_info == {"crs-libfuzzer/build/compose build": root_cause}
    assert _render_error_panels(progress).count(root_cause) == 1


def test_failed_ancestor_shows_only_context_it_adds() -> None:
    """An ancestor that appends context shows that context, not the error again."""
    progress = MultiTaskProgress(tasks=[], title="test")
    root_cause = "Command failed with exit code 1"
    context = "📝 Docker compose file contents:\n---\nservices: {}\n---"

    def build(p: MultiTaskProgress) -> TaskResult:
        p.add_task(
            "compose run",
            lambda _p: TaskResult(success=False, error=root_cause),
        )
        ret = p.run_added_tasks()
        return TaskResult(success=False, error=f"{ret.error}\n{context}")

    def crs(p: MultiTaskProgress) -> TaskResult:
        p.add_task("build", build)
        return p.run_added_tasks()

    progress.add_task("crs-libfuzzer", crs)
    result = progress.run_added_tasks()

    # Callers still receive the whole message.
    assert result.error == f"{root_cause}\n{context}"
    assert progress.error_info == {
        "crs-libfuzzer/build/compose run": root_cause,
        "crs-libfuzzer/build": context,
    }
    rendered = _render_error_panels(progress)
    assert rendered.count(root_cause) == 1
    assert rendered.count("services: {}") == 1


def test_unrelated_ancestor_error_is_still_shown() -> None:
    """An ancestor reporting a different error keeps its own panel."""
    progress = MultiTaskProgress(tasks=[], title="test")

    def parent(p: MultiTaskProgress) -> TaskResult:
        p.add_task("child", lambda _p: TaskResult(success=False, error="child broke"))
        p.run_added_tasks()
        return TaskResult(success=False, error="parent gave up")

    progress.add_task("parent", parent)
    progress.run_added_tasks()

    assert progress.error_info == {
        "parent/child": "child broke",
        "parent": "parent gave up",
    }


def test_docker_compose_build_failure_lists_compose_file_once(
    monkeypatch, tmp_path: Path
) -> None:
    """Issue #627: a failed compose build should show its output and file once."""
    compose_file = tmp_path / "docker-compose.yaml"
    compose_file.write_text("services:\n  target_builder:\n    image: x\n")
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=io.StringIO(), force_interactive=False, width=120),
    )
    monkeypatch.setattr(
        "oss_crs.src.ui.subprocess.Popen",
        lambda *args, **kwargs: _FakeStreamingProcess(
            ["ERROR: failed to solve: no space left on device"], returncode=1
        ),
    )

    def build(p: MultiTaskProgress) -> TaskResult:
        p.add_task(
            "Prepare docker images defined in docker compose file",
            lambda _p: _p.docker_compose_build("proj", compose_file),
        )
        return p.run_added_tasks()

    def crs(p: MultiTaskProgress) -> TaskResult:
        p.add_task("build", build)
        return p.run_added_tasks()

    progress.add_task("crs-libfuzzer", crs)
    result = progress.run_added_tasks()

    assert result.success is False
    rendered = _render_error_panels(progress)
    assert rendered.count("no space left on device") == 1
    assert rendered.count("image: x") == 1
    assert rendered.count("Error: ") == 1


def test_headless_error_log_does_not_repeat_recorded_prefix() -> None:
    buffer = io.StringIO()
    progress = MultiTaskProgress(
        tasks=[],
        title="test",
        console=Console(file=buffer, force_interactive=False, width=200),
    )

    progress.set_error_info("task", "command failed")
    progress.set_error_info("task", "command failed\nextra context")

    printed = buffer.getvalue()
    assert printed.count("command failed") == 1
    assert printed.count("extra context") == 1
