# SPDX-License-Identifier: MIT
"""Tests for the exchange sidecar's submit-dir scan.

The sidecar is a standalone image, so it is loaded from its file path and its
SUBMIT_ROOT / EXCHANGE_ROOT globals are pointed at temporary directories.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
EXCHANGE_MAIN = REPO_ROOT / "oss-crs-infra" / "exchange" / "main.py"


@pytest.fixture
def exchange(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("exchange_main", EXCHANGE_MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SUBMIT_ROOT", tmp_path / "submit")
    monkeypatch.setattr(module, "EXCHANGE_ROOT", tmp_path / "exchange")
    return module


def _submit_dir(exchange: ModuleType, crs: str = "crs-a", data_type: str = "povs"):
    path = exchange.SUBMIT_ROOT / crs / data_type
    path.mkdir(parents=True)
    return path


def _sync(exchange: ModuleType) -> None:
    exchange.sync_once(set(), set())


def _exchanged(exchange: ModuleType, data_type: str = "povs") -> list[str]:
    dst = exchange.EXCHANGE_ROOT / data_type
    return sorted(p.name for p in dst.iterdir()) if dst.is_dir() else []


def test_regular_file_is_copied(exchange: ModuleType) -> None:
    src = _submit_dir(exchange)
    (src / "abc123").write_bytes(b"pov")

    _sync(exchange)

    assert _exchanged(exchange) == ["abc123"]
    assert (exchange.EXCHANGE_ROOT / "povs" / "abc123").read_bytes() == b"pov"


def test_rsync_temp_file_is_not_copied(exchange: ModuleType) -> None:
    # libCRS submits with rsync, which writes `.<name>.XXXXXX` next to the
    # destination and renames it once complete. A scan landing mid-write must
    # not exchange that partial temp file.
    src = _submit_dir(exchange)
    (src / ".abc123.Xy9QzA").write_bytes(b"partial")

    _sync(exchange)

    assert _exchanged(exchange) == []


def test_dotfile_skipped_then_final_name_copied_after_rename(
    exchange: ModuleType,
) -> None:
    src = _submit_dir(exchange)
    tmp = src / ".abc123.Xy9QzA"
    tmp.write_bytes(b"par")

    _sync(exchange)
    assert _exchanged(exchange) == []

    tmp.write_bytes(b"full-pov")
    tmp.rename(src / "abc123")
    _sync(exchange)

    assert _exchanged(exchange) == ["abc123"]
    assert (exchange.EXCHANGE_ROOT / "povs" / "abc123").read_bytes() == b"full-pov"


@pytest.mark.parametrize("name", [".hidden", ".DS_Store", "..double"])
def test_hidden_files_are_not_copied(exchange: ModuleType, name: str) -> None:
    src = _submit_dir(exchange, data_type="seeds")
    (src / name).write_bytes(b"x")
    (src / "seed1").write_bytes(b"y")

    _sync(exchange)

    assert _exchanged(exchange, "seeds") == ["seed1"]


def test_symlink_is_still_skipped(exchange: ModuleType, tmp_path: Path) -> None:
    src = _submit_dir(exchange)
    target = tmp_path / "outside"
    target.write_bytes(b"secret")
    (src / "link").symlink_to(target)

    _sync(exchange)

    assert _exchanged(exchange) == []


def test_files_from_multiple_crs_are_merged(exchange: ModuleType) -> None:
    (_submit_dir(exchange, crs="crs-a") / "aaa").write_bytes(b"a")
    (_submit_dir(exchange, crs="crs-b") / "bbb").write_bytes(b"b")
    (exchange.SUBMIT_ROOT / "crs-b" / "povs" / ".bbb.tmp123").write_bytes(b"p")

    _sync(exchange)

    assert _exchanged(exchange) == ["aaa", "bbb"]
