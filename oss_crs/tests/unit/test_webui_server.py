# SPDX-License-Identifier: MIT
"""Tests for the standalone WebUI server.

The server is a standalone image, so it is loaded from its file path rather
than imported as a package.
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

WEBUI_DIR = Path(__file__).resolve().parents[3] / "oss-crs-infra" / "webui"


@pytest.fixture()
def webui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    name = "webui_server_main"
    spec = importlib.util.spec_from_file_location(name, WEBUI_DIR / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks the module up in sys.modules while it is executing.
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "LOG_DIR", tmp_path)
    return module


def _history_after_restart(webui: ModuleType, run_id: str) -> list[dict]:
    webui._runs.clear()
    webui._rehydrate()
    return list(webui._runs[run_id].history)


def test_reused_run_id_does_not_restore_earlier_telemetry(webui: ModuleType) -> None:
    client = TestClient(webui.app)
    client.post("/api/runs/r1/register", json={"target": "first"})
    client.post("/api/runs/r1/finalize", json={"elapsed_seconds": 900})

    client.post("/api/runs/r1/register", json={"target": "second"})
    assert _history_after_restart(webui, "r1") == []
    assert webui._runs["r1"].latest == {}


def test_telemetry_survives_restart(webui: ModuleType) -> None:
    client = TestClient(webui.app)
    client.post("/api/runs/r1/register", json={"target": "first"})
    client.post("/api/runs/r1/snapshot", json={"elapsed_seconds": 5})

    assert _history_after_restart(webui, "r1") == [{"elapsed_seconds": 5}]
