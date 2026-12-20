# SPDX-License-Identifier: MIT
"""Build-output paths must stay inside the build output directory."""

from unittest.mock import patch

import pytest

with patch("socket.gethostbyname", return_value="127.0.0.1"):
    from libCRS.libCRS.local import LocalCRSUtils


@pytest.fixture
def crs_utils():
    with patch("libCRS.libCRS.local.socket.gethostbyname", return_value="127.0.0.1"):
        return LocalCRSUtils()


@pytest.fixture
def build_out(tmp_path):
    out = tmp_path / "build_out"
    out.mkdir()
    with patch.dict("os.environ", {"OSS_CRS_BUILD_OUT_DIR": str(out)}):
        yield out


@patch("libCRS.libCRS.local.rsync_copy")
def test_submit_relative_path_lands_in_build_out(mock_rsync, crs_utils, build_out):
    crs_utils.submit_build_output("/out/fuzzer", "asan/fuzzer")
    assert mock_rsync.call_args[0][1] == build_out / "asan" / "fuzzer"


@patch("libCRS.libCRS.local.rsync_copy")
def test_submit_absolute_path_inside_build_out_is_kept(
    mock_rsync, crs_utils, build_out
):
    crs_utils.submit_build_output("/out/fuzzer", str(build_out / "fuzzer"))
    assert mock_rsync.call_args[0][1] == build_out / "fuzzer"


@pytest.mark.parametrize("dst", ["/fuzzer", "../fuzzer", "asan/../../fuzzer"])
@patch("libCRS.libCRS.local.rsync_copy")
def test_submit_path_outside_build_out_is_rejected(
    mock_rsync, crs_utils, build_out, dst
):
    with pytest.raises(ValueError, match="outside the build output directory"):
        crs_utils.submit_build_output("/out/fuzzer", dst)
    mock_rsync.assert_not_called()


@patch("libCRS.libCRS.local.rsync_copy")
def test_skip_absolute_path_is_rejected(mock_rsync, crs_utils, build_out):
    with pytest.raises(ValueError, match="outside the build output directory"):
        crs_utils.skip_build_output("/optional-sanitizer-build")
    mock_rsync.assert_not_called()


@patch("libCRS.libCRS.local.rsync_copy")
def test_skip_relative_path_writes_sentinel_in_build_out(
    mock_rsync, crs_utils, build_out
):
    crs_utils.skip_build_output("coverage/build")
    assert mock_rsync.call_args[0][1] == build_out / "coverage" / ".build.skip"


@patch("libCRS.libCRS.local.rsync_copy")
def test_download_absolute_path_is_rejected(mock_rsync, crs_utils, build_out, tmp_path):
    with pytest.raises(ValueError, match="outside the build output directory"):
        crs_utils.download_build_output("/fuzzer", tmp_path / "dst")
    mock_rsync.assert_not_called()


@patch("libCRS.libCRS.local.rsync_copy")
def test_download_with_rebuild_id_rejects_absolute_path(
    mock_rsync, crs_utils, tmp_path
):
    env = {"OSS_CRS_NAME": "test-crs", "OSS_CRS_REBUILD_OUT_DIR": str(tmp_path)}
    with patch.dict("os.environ", env):
        with pytest.raises(ValueError, match="outside the build output directory"):
            crs_utils.download_build_output("/build", tmp_path / "dst", rebuild_id=1)
    mock_rsync.assert_not_called()
