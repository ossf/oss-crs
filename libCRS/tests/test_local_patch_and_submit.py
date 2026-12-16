# SPDX-License-Identifier: MIT
from pathlib import Path
import shutil
from unittest.mock import patch

from libCRS.base import DataType
from libCRS.fetch import FetchHelper
from libCRS.infra_client import InfraClient
from libCRS.local import LocalCRSUtils
from libCRS.submit import SubmitHelper


def test_apply_patch_test_surfaces_server_error_without_rebuild_id(tmp_path):
    patch_file = tmp_path / "fix.diff"
    patch_file.write_text("--- a/x\n+++ b/x\n")
    resp_dir = tmp_path / "response"

    utils = LocalCRSUtils()
    with patch.object(
        utils,
        "_submit_and_poll",
        return_value={
            "status": "done",
            "error": "git apply failed cleanly",
            "result": {},
        },
    ):
        rc = utils.apply_patch_test(str(patch_file), str(resp_dir), builder="builder-1")  # type: ignore[arg-type]

    assert rc == 1
    assert (resp_dir / "retcode").read_text() == "1"
    assert (resp_dir / "stderr.log").read_text() == "git apply failed cleanly"


def test_apply_patch_test_copies_rebuild_logs(tmp_path, monkeypatch):
    rebuild_out = tmp_path / "rebuild-out"
    log_dir = rebuild_out / "crs-a" / "7"
    log_dir.mkdir(parents=True)
    (log_dir / "stdout.log").write_text("PASS\n")
    (log_dir / "stderr.log").write_text("")
    (log_dir / "exit_code").write_text("0")

    monkeypatch.setenv("OSS_CRS_NAME", "crs-a")
    monkeypatch.setenv("OSS_CRS_REBUILD_OUT_DIR", str(rebuild_out))

    patch_file = tmp_path / "fix.diff"
    patch_file.write_text("diff\n")
    resp_dir = tmp_path / "response"

    utils = LocalCRSUtils()

    def _copy_file(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    with (
        patch.object(
            utils,
            "_submit_and_poll",
            return_value={
                "status": "done",
                "result": {"exit_code": 0, "rebuild_id": 7},
            },
        ),
        patch("libCRS.local.rsync_copy", side_effect=_copy_file),
    ):
        rc = utils.apply_patch_test(patch_file, resp_dir, builder="builder-1")

    assert rc == 0
    assert (resp_dir / "stdout.log").read_text() == "PASS\n"
    assert (resp_dir / "retcode").read_text() == "0"


def test_submit_file_and_fetch_once_accept_string_paths(tmp_path, monkeypatch):
    src_file = tmp_path / "crash.pov"
    src_file.write_bytes(b"BOOM")
    submit_dir = tmp_path / "submit"
    submit_dir.mkdir()

    copied = []

    def _fake_rsync(src: Path, dst: Path) -> None:
        copied.append((src, dst))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    helper = SubmitHelper(submit_dir)
    with patch("libCRS.submit.rsync_copy", side_effect=_fake_rsync):
        helper.submit_file(str(src_file))  # type: ignore[arg-type]

    assert len(copied) == 1
    assert copied[0][1].suffix == ".pov"
    assert copied[0][1].exists()

    monkeypatch.setenv("OSS_CRS_FETCH_DIR", str(tmp_path / "fetch"))
    fetch_helper = FetchHelper(DataType.POV, InfraClient())
    fetched_dir = tmp_path / "out_povs"
    assert fetch_helper.fetch_once(str(fetched_dir)) == []  # type: ignore[arg-type]
    assert fetched_dir.is_dir()
