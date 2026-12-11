# SPDX-License-Identifier: MIT
"""Tests for cgroup setup helpers."""

import json
from pathlib import Path

import pytest

from oss_crs.src import cgroup


def _generated_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: dict | None
) -> dict:
    """Return the daemon.json that setup would write over *current*."""
    config_path = tmp_path / "daemon.json"
    if current is not None:
        config_path.write_text(json.dumps(current))
    monkeypatch.setattr(cgroup, "get_docker_daemon_config_path", lambda: config_path)

    commands = dict(cgroup.generate_docker_config_commands())
    write_command = commands["Write Docker daemon configuration"]
    return json.loads(write_command.split("'")[1])


@pytest.mark.parametrize(
    "existing", ["native.cgroupdriver=systemd", "native.cgroupdriver=cgroupfs"]
)
def test_docker_config_sets_cgroup_driver_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str
) -> None:
    config = _generated_config(tmp_path, monkeypatch, {"exec-opts": [existing]})

    assert config == {"exec-opts": ["native.cgroupdriver=cgroupfs"]}


def test_docker_config_keeps_other_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _generated_config(
        tmp_path,
        monkeypatch,
        {
            "log-driver": "json-file",
            "exec-opts": ["native.cgroupdriver=systemd", "other.option=1"],
        },
    )

    assert config == {
        "log-driver": "json-file",
        "exec-opts": ["other.option=1", "native.cgroupdriver=cgroupfs"],
    }


def test_docker_config_without_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _generated_config(tmp_path, monkeypatch, None)

    assert config == {"exec-opts": ["native.cgroupdriver=cgroupfs"]}
