# SPDX-License-Identifier: MIT
import tarfile

import pytest

from libCRS.base import DataType
from libCRS.local import LocalCRSUtils
from libCRS.submit import submit_report


def _members(tarball):
    with tarfile.open(tarball, "r:gz") as tar:
        return sorted(m.name for m in tar.getmembers())


def test_file_tarball_named_after_stem(tmp_path):
    src = tmp_path / "foo.md"
    src.write_text("hello")
    reports = tmp_path / "reports"

    dst = submit_report(src, reports)

    assert dst == reports / "foo.tar.gz"
    assert _members(dst) == ["foo.md"]


def test_file_collision_gets_counter_suffix(tmp_path):
    src = tmp_path / "foo.md"
    src.write_text("hello")
    reports = tmp_path / "reports"

    first = submit_report(src, reports)
    second = submit_report(src, reports)
    third = submit_report(src, reports)

    assert first == reports / "foo.tar.gz"
    assert second == reports / "foo_1.tar.gz"
    assert third == reports / "foo_2.tar.gz"
    assert all(p.exists() for p in (first, second, third))


def test_directory_tarball_strips_top_level_and_preserves_nesting(tmp_path):
    src = tmp_path / "run-1"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("a")
    (src / "sub" / "b.txt").write_text("b")
    reports = tmp_path / "reports"

    dst = submit_report(src, reports)

    assert dst == reports / "run-1.tar.gz"
    # Contents sit at the tarball root (no leading "run-1/"), nesting kept.
    assert _members(dst) == ["a.txt", "sub", "sub/b.txt"]


def test_directory_collision_gets_counter_suffix(tmp_path):
    src = tmp_path / "run-1"
    src.mkdir()
    (src / "a.txt").write_text("a")
    reports = tmp_path / "reports"

    first = submit_report(src, reports)
    second = submit_report(src, reports)

    assert first == reports / "run-1.tar.gz"
    assert second == reports / "run-1_1.tar.gz"


def test_missing_path_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        submit_report(tmp_path / "nope", tmp_path / "reports")


def test_submit_report_routes_through_local_crs_utils(tmp_path, monkeypatch):
    submit_dir = tmp_path / "submit"
    monkeypatch.setenv("OSS_CRS_SUBMIT_DIR", str(submit_dir))
    src = tmp_path / "audit.json"
    src.write_text("{}")

    LocalCRSUtils().submit(DataType.REPORT, src)

    assert (submit_dir / "reports" / "audit.tar.gz").exists()


def test_register_submit_dir_rejects_report(tmp_path):
    with pytest.raises(ValueError, match="not supported for reports"):
        LocalCRSUtils().register_submit_dir(DataType.REPORT, tmp_path / "reports")


def test_submit_helper_force_flush_ignores_batch_time(tmp_path):
    import hashlib
    from libCRS.submit import SubmitHelper

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()
    pov = src_dir / "crash-1"
    pov.write_bytes(b"boom")

    helper = SubmitHelper(submit_dir)
    helper._SubmitHelper__enqueue_file(pov)
    # Without force, high batch_time and batch_size suppress flush.
    assert helper._SubmitHelper__flush(batch_time=60, batch_size=100) is False
    assert list(submit_dir.iterdir()) == []

    # Forced shutdown flush submits pending items immediately.
    assert helper._SubmitHelper__flush(batch_time=60, batch_size=100, force=True) is True
    expected = hashlib.md5(b"boom").hexdigest()
    assert (submit_dir / expected).read_bytes() == b"boom"


def test_register_dir_flushes_pending_file_on_sigterm(tmp_path):
    import hashlib
    import os
    import signal
    import threading
    from libCRS.submit import SubmitHelper

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()
    pov = watch_dir / "crash-1"
    pov.write_bytes(b"sigterm-pov")

    timer = threading.Timer(0.05, os.kill, args=(os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        helper = SubmitHelper(submit_dir)
        helper.register_dir(watch_dir, batch_time=60, batch_size=100)
    finally:
        timer.cancel()

    expected = hashlib.md5(b"sigterm-pov").hexdigest()
    assert (submit_dir / expected).read_bytes() == b"sigterm-pov"


def test_register_dir_completes_inflight_flush_on_sigterm(tmp_path, monkeypatch):
    import hashlib
    import os
    import signal
    import libCRS.submit as submit_mod
    from libCRS.submit import SubmitHelper

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()
    (watch_dir / "pov-1").write_bytes(b"first-item")
    (watch_dir / "pov-2").write_bytes(b"second-item")

    real_rsync = submit_mod.rsync_copy
    calls = 0

    def sigterm_mid_flush(src, dst):
        nonlocal calls
        calls += 1
        real_rsync(src, dst)
        if calls == 1:
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(submit_mod, "rsync_copy", sigterm_mid_flush)
    helper = SubmitHelper(submit_dir)
    helper.register_dir(watch_dir, batch_time=0.05, batch_size=100)

    for payload in (b"first-item", b"second-item"):
        expected = hashlib.md5(payload).hexdigest()
        assert (submit_dir / expected).read_bytes() == payload
