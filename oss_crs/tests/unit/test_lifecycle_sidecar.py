# SPDX-License-Identifier: MIT
"""Unit tests for the lifecycle sidecar (oss-crs-infra/lifecycle/main.py)."""

import importlib.util
import json
import os
import signal
import stat
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_LIFECYCLE_PATH = (
    Path(__file__).resolve().parents[3] / "oss-crs-infra" / "lifecycle" / "main.py"
)


def _load_lifecycle(tmp_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("lifecycle_sidecar", _LIFECYCLE_PATH)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.EXCHANGE_ROOT = tmp_path
    return module


def test_whitespace_only_watch_services_exits_without_ready(tmp_path, monkeypatch):
    """WATCH_SERVICES with only commas/whitespace must not emit a ready signal."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", " , , ")

    with patch.object(lifecycle.docker, "from_env") as from_env:
        lifecycle.main()

    from_env.assert_not_called()
    assert not (tmp_path / "status" / "ready").exists()


def test_write_ready_is_atomic_and_world_readable(tmp_path, monkeypatch):
    """_write_ready stages via temp file + os.replace with mode 0644."""
    lifecycle = _load_lifecycle(tmp_path)
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        src_path = Path(src)
        assert src_path.parent == tmp_path / "status"
        assert src_path != Path(dst)
        assert stat.S_IMODE(src_path.stat().st_mode) == 0o644
        replace_calls.append((src_path, Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(lifecycle.os, "replace", tracking_replace)

    payload = {"crs-a_runner": {"exit_code": 0, "status": "exited"}}
    lifecycle._write_ready(payload)

    ready_path = tmp_path / "status" / "ready"
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == ready_path
    assert json.loads(ready_path.read_text()) == payload
    assert list((tmp_path / "status").iterdir()) == [ready_path]


def test_write_ready_cleans_up_temp_file_on_replace_failure(tmp_path, monkeypatch):
    """If os.replace fails, no temp file or partial ready file is left behind."""
    lifecycle = _load_lifecycle(tmp_path)

    def fail_replace(_src, _dst):
        raise OSError("disk error")

    monkeypatch.setattr(lifecycle.os, "replace", fail_replace)

    with pytest.raises(OSError, match="disk error"):
        lifecycle._write_ready({"crs-a_runner": {"exit_code": 1, "status": "exited"}})

    status_dir = tmp_path / "status"
    assert list(status_dir.iterdir()) == []


def test_shutdown_signal_closes_blocking_event_stream(tmp_path, monkeypatch):
    """SIGTERM closes the active event stream so main() exits without waiting."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", "crs-a_runner")

    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        lifecycle.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    class _BlockingEventStream:
        def __init__(self):
            self.started = threading.Event()
            self._unblock = threading.Event()
            self.closed = False

        def __iter__(self):
            self.started.set()
            self._unblock.wait(timeout=5.0)
            return
            yield  # pragma: no cover

        def close(self):
            self.closed = True
            self._unblock.set()

    stream = _BlockingEventStream()
    client = MagicMock()
    client.containers.list.return_value = []
    client.events.return_value = stream
    monkeypatch.setattr(lifecycle.docker, "from_env", lambda: client)

    worker = threading.Thread(target=lifecycle.main, daemon=True)
    worker.start()
    assert stream.started.wait(timeout=2.0)

    start = time.monotonic()
    sigterm_handler = handlers[signal.SIGTERM]
    assert callable(sigterm_handler)
    sigterm_handler(signal.SIGTERM, None)
    worker.join(timeout=1.5)
    elapsed = time.monotonic() - start

    assert stream.closed is True
    assert not worker.is_alive(), "lifecycle.main() stayed blocked after SIGTERM"
    assert elapsed < 1.5
    assert not (tmp_path / "status" / "ready").exists()


def test_shutdown_before_event_stream_skips_listening(tmp_path, monkeypatch):
    """If SIGTERM arrives while listing containers, main() skips client.events()."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", "crs-a_runner")

    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        lifecycle.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    def list_then_sigterm(**_kwargs):
        handler = handlers[signal.SIGTERM]
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return []

    client = MagicMock()
    client.containers.list.side_effect = list_then_sigterm
    monkeypatch.setattr(lifecycle.docker, "from_env", lambda: client)

    lifecycle.main()

    client.events.assert_not_called()
    assert not (tmp_path / "status" / "ready").exists()


def test_signal_shutdown_tolerates_active_generator(tmp_path, monkeypatch):
    """If close() fails (e.g. an actively executing generator), shutdown still exits."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", "crs-a_runner")

    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        lifecycle.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    def fake_events(**_kwargs):
        handler = handlers[signal.SIGTERM]
        assert callable(handler)
        handler(signal.SIGTERM, None)
        yield {"Actor": {"Attributes": {"com.docker.compose.service": "crs-a_runner"}}}

    client = MagicMock()
    client.containers.list.return_value = []
    client.events.side_effect = fake_events
    monkeypatch.setattr(lifecycle.docker, "from_env", lambda: client)

    lifecycle.main()

    assert not (tmp_path / "status" / "ready").exists()


def test_shutdown_during_events_connect_does_not_iterate(tmp_path, monkeypatch):
    """If SIGTERM arrives while client.events() connects, main() closes and exits."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", "crs-a_runner")

    handlers: dict[int, object] = {}
    monkeypatch.setattr(
        lifecycle.signal, "signal", lambda sig, fn: handlers.__setitem__(sig, fn)
    )

    stream = MagicMock()

    def connect_then_sigterm(**_kwargs):
        handler = handlers[signal.SIGTERM]
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return stream

    client = MagicMock()
    client.containers.list.return_value = []
    client.events.side_effect = connect_then_sigterm
    monkeypatch.setattr(lifecycle.docker, "from_env", lambda: client)

    lifecycle.main()

    stream.__iter__.assert_not_called()
    stream.close.assert_called_once()
    assert not (tmp_path / "status" / "ready").exists()


def test_event_stream_emits_ready_once_all_services_die(tmp_path, monkeypatch):
    """Normal flow writes status/ready once every watched service has exited."""
    lifecycle = _load_lifecycle(tmp_path)
    monkeypatch.setenv("COMPOSE_PROJECT", "proj-1")
    monkeypatch.setenv("WATCH_SERVICES", "crs-a_runner, crs-b_runner")
    monkeypatch.setattr(lifecycle.signal, "signal", lambda _sig, _fn: None)

    exited = MagicMock()
    exited.labels = {"com.docker.compose.service": "crs-a_runner"}
    exited.status = "exited"
    exited.attrs = {"State": {"ExitCode": 0}}

    client = MagicMock()
    client.containers.list.return_value = [exited]
    client.events.return_value = iter(
        [
            {
                "Actor": {
                    "Attributes": {
                        "com.docker.compose.service": "crs-b_runner",
                        "exitCode": "2",
                    }
                }
            }
        ]
    )
    monkeypatch.setattr(lifecycle.docker, "from_env", lambda: client)

    lifecycle.main()

    ready_data = json.loads((tmp_path / "status" / "ready").read_text())
    assert ready_data == {
        "crs-a_runner": {"exit_code": 0, "status": "exited"},
        "crs-b_runner": {"exit_code": 2, "status": "exited"},
    }
