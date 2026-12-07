# SPDX-License-Identifier: MIT
import hashlib
import logging
import os
import time
from types import SimpleNamespace

import pytest

import libCRS.submit as submit_mod
from libCRS.submit import SETTLE_TIME, SubmitHelper


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _age(path, seconds=SETTLE_TIME + 5):
    past = time.time_ns() - int(seconds * 1e9)
    os.utime(path, ns=(past, past))


@pytest.fixture
def helper(tmp_path):
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()
    return SubmitHelper(submit_dir)


def _enqueue(helper, path):
    helper._SubmitHelper__enqueue_file(path)


def _flush(helper):
    return helper._SubmitHelper__flush(batch_time=0, batch_size=1)


def _submitted(helper):
    return sorted(p.name for p in helper.shared_fs_dir.iterdir())


def test_settled_file_is_submitted_under_its_hash(tmp_path, helper):
    pov = tmp_path / "crash-1"
    pov.write_bytes(b"crash")
    pov.chmod(0o644)
    _age(pov)

    _enqueue(helper, pov)
    _flush(helper)

    assert _submitted(helper) == [_md5(b"crash")]
    submitted = helper.shared_fs_dir / _md5(b"crash")
    assert submitted.read_bytes() == b"crash"
    assert submitted.stat().st_mode & 0o777 == 0o644


def test_file_extended_after_enqueue_is_not_submitted_under_stale_hash(
    tmp_path, helper
):
    pov = tmp_path / "crash-1"
    pov.write_bytes(b"A" * 100)
    _age(pov, seconds=SETTLE_TIME + 10)
    _enqueue(helper, pov)

    with pov.open("ab") as f:
        f.write(b"B" * 100)
    _age(pov)
    _flush(helper)
    assert _submitted(helper) == []

    _enqueue(helper, pov)
    _flush(helper)
    assert _submitted(helper) == [_md5(b"A" * 100 + b"B" * 100)]


def test_recently_modified_file_is_retried_once_settled(tmp_path, helper, monkeypatch):
    seed = tmp_path / "seed.bin"
    seed.write_bytes(b"seed")

    _enqueue(helper, seed)
    _flush(helper)
    assert _submitted(helper) == []
    assert len(helper.queue) == 1

    later = time.time() + SETTLE_TIME + 1
    monkeypatch.setattr(
        submit_mod, "time", SimpleNamespace(time=lambda: later, sleep=time.sleep)
    )
    _flush(helper)
    assert _submitted(helper) == [f"{_md5(b'seed')}.bin"]
    assert helper.queue == []


def test_duplicate_events_submit_once(tmp_path, helper):
    pov = tmp_path / "crash-1"
    pov.write_bytes(b"crash")
    _age(pov)

    for _ in range(3):
        _enqueue(helper, pov)
    _flush(helper)

    assert _submitted(helper) == [_md5(b"crash")]


def test_vanished_file_is_dropped_quietly(tmp_path, helper, caplog):
    pov = tmp_path / "crash-1"
    pov.write_bytes(b"crash")
    _age(pov)
    _enqueue(helper, pov)
    pov.unlink()

    _flush(helper)

    assert _submitted(helper) == []
    assert helper.queue == []
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_future_mtime_is_not_held_forever(tmp_path, helper):
    pov = tmp_path / "crash-1"
    pov.write_bytes(b"crash")
    _age(pov, seconds=-3600)

    _enqueue(helper, pov)
    _flush(helper)

    assert _submitted(helper) == [_md5(b"crash")]
