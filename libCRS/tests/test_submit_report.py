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
    assert (
        helper._SubmitHelper__flush(batch_time=60, batch_size=100, force=True) is True
    )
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


def test_register_dir_scans_undispatched_file_on_sigterm(tmp_path, monkeypatch):
    import hashlib
    import os
    import signal
    import libCRS.submit as submit_mod
    from libCRS.submit import SubmitHelper

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()

    # Simulate an inotify event that has not been dispatched yet before SIGTERM.
    monkeypatch.setattr(
        submit_mod.NewFileHandler, "on_created", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        submit_mod.NewFileHandler, "on_modified", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(submit_mod.NewFileHandler, "on_moved", lambda *_a, **_kw: None)

    def write_and_stop():
        (watch_dir / "late-pov").write_bytes(b"late-payload")
        os.kill(os.getpid(), signal.SIGTERM)

    helper = SubmitHelper(submit_dir)
    helper.register_dir(
        watch_dir, batch_time=60, batch_size=100, on_ready=write_and_stop
    )

    expected = hashlib.md5(b"late-payload").hexdigest()
    assert (submit_dir / expected).read_bytes() == b"late-payload"


def test_stop_submit_dirs_cli_flushes_before_batch_time(tmp_path):
    import hashlib
    import os
    import shutil
    import subprocess
    import sys
    import time

    if not hasattr(os, "fork") or shutil.which("rsync") is None:
        pytest.skip("requires POSIX fork and rsync")

    watch_dir = tmp_path / "povs"
    watch_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()

    from pathlib import Path

    env = os.environ.copy()
    env["OSS_CRS_RUN_ENV_TYPE"] = "local"
    env["OSS_CRS_SUBMIT_DIR"] = str(submit_dir)
    libcrs_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = (
        f"{libcrs_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else libcrs_root
    )

    start = time.monotonic()
    reg = subprocess.run(
        [
            sys.executable,
            "-m",
            "libCRS.cli.main",
            "register-submit-dir",
            "pov",
            str(watch_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    try:
        assert "Started daemon with PID:" in reg.stdout
        (watch_dir / "crash-fast").write_bytes(b"fast-exit-pov")
        stop = subprocess.run(
            [sys.executable, "-m", "libCRS.cli.main", "stop-submit-dirs"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert stop.returncode == 0
        assert time.monotonic() - start < 8.0
    finally:
        subprocess.run(
            [sys.executable, "-m", "libCRS.cli.main", "stop-submit-dirs"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    expected = hashlib.md5(b"fast-exit-pov").hexdigest()
    assert (submit_dir / "povs" / expected).read_bytes() == b"fast-exit-pov"

    # Idempotent second call succeeds with no active daemons.
    stop_again = subprocess.run(
        [sys.executable, "-m", "libCRS.cli.main", "stop-submit-dirs"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert stop_again.returncode == 0


def test_stop_submit_dirs_cleans_stale_and_unrelated_pid_files(tmp_path, monkeypatch):
    import os
    import libCRS.cli.main as cli_main

    if not hasattr(os, "getuid"):
        pytest.skip("requires POSIX getuid")

    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    monkeypatch.setattr(cli_main, "_submit_pids_dir", lambda: pid_dir)

    # Missing directory case is also a clean no-op.
    assert cli_main.stop_submit_dirs(timeout=1.0) == 0

    (pid_dir / "bad.pid").write_text("not-a-pid")
    (pid_dir / "dead.pid").write_text("9999999")
    # Current test process does not contain register-submit-dir in cmdline.
    (pid_dir / "self.pid").write_text(str(os.getpid()))

    assert cli_main.stop_submit_dirs(timeout=1.0) == 0
    assert list(pid_dir.iterdir()) == []


def test_stop_submit_dirs_in_pid_namespace(tmp_path):
    import hashlib
    import os
    import shutil
    import subprocess
    import sys

    if (
        not hasattr(os, "fork")
        or shutil.which("rsync") is None
        or shutil.which("unshare") is None
    ):
        pytest.skip("requires POSIX fork, rsync, and unshare")

    watch_dir = tmp_path / "povs"
    watch_dir.mkdir()
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()

    from pathlib import Path

    env = os.environ.copy()
    env["OSS_CRS_RUN_ENV_TYPE"] = "local"
    env["OSS_CRS_SUBMIT_DIR"] = str(submit_dir)
    libcrs_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = (
        f"{libcrs_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else libcrs_root
    )

    script = (
        f"{sys.executable} -m libCRS.cli.main register-submit-dir pov '{watch_dir}' && "
        f"printf 'pidns-pov' > '{watch_dir}/crash-pidns' && "
        f"{sys.executable} -m libCRS.cli.main stop-submit-dirs"
    )
    probe = subprocess.run(
        [
            "unshare",
            "--user",
            "--map-root-user",
            "--pid",
            "--fork",
            "--mount-proc",
            "sh",
            "-c",
            "true",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        pytest.skip(f"unshare PID namespace unavailable: {probe.stderr.strip()}")

    subprocess.run(
        [
            "unshare",
            "--user",
            "--map-root-user",
            "--pid",
            "--fork",
            "--mount-proc",
            "sh",
            "-c",
            script,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )

    expected = hashlib.md5(b"pidns-pov").hexdigest()
    assert (submit_dir / "povs" / expected).read_bytes() == b"pidns-pov"


def test_stop_submit_dirs_stall_timeout_resets_on_progress(tmp_path, monkeypatch):
    import os
    import threading
    import time
    import libCRS.cli.main as cli_main

    if not hasattr(os, "getuid"):
        pytest.skip("requires POSIX getuid")

    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    submit_dir = tmp_path / "submit"
    povs_dir = submit_dir / "povs"
    povs_dir.mkdir(parents=True)
    monkeypatch.setenv("OSS_CRS_SUBMIT_DIR", str(submit_dir))
    monkeypatch.setattr(cli_main, "_submit_pids_dir", lambda: pid_dir)
    monkeypatch.setattr(cli_main, "_is_submit_daemon_alive", lambda _pid: True)
    monkeypatch.setattr(cli_main, "_is_register_submit_proc", lambda _pid: True)
    monkeypatch.setattr(cli_main.os, "kill", lambda _pid, _sig: None)

    pid_file = pid_dir / "123456.pid"
    pid_file.write_text("123456")

    def simulate_copies():
        # Copy beyond the 0.3s stall timeout while keeping progress moving.
        for i in range(6):
            time.sleep(0.08)
            (povs_dir / f"item-{i}").write_bytes(b"x")
        pid_file.unlink(missing_ok=True)

    worker = threading.Thread(target=simulate_copies, daemon=True)
    worker.start()
    try:
        assert cli_main.stop_submit_dirs(timeout=0.3) == 0
    finally:
        worker.join(timeout=2.0)

    # Without progress, a wedged daemon times out and returns 1.
    pid_file.write_text("123456")
    assert cli_main.stop_submit_dirs(timeout=0.2) == 1
    pid_file.unlink(missing_ok=True)


def test_stop_submit_dirs_cli_accepts_timeout_flag(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = os.environ.copy()
    env["OSS_CRS_SUBMIT_DIR"] = str(tmp_path / "empty-submit")
    libcrs_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = (
        f"{libcrs_root}{os.pathsep}{env['PYTHONPATH']}"
        if env.get("PYTHONPATH")
        else libcrs_root
    )
    res = subprocess.run(
        [sys.executable, "-m", "libCRS.cli.main", "stop-submit-dirs", "--timeout", "0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0
