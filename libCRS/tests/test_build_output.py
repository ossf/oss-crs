# SPDX-License-Identifier: MIT
from pathlib import Path

import pytest

from libCRS.local import LocalCRSUtils


@pytest.fixture
def build_out(tmp_path, monkeypatch):
    out = tmp_path / "build-out"
    out.mkdir()
    monkeypatch.setenv("OSS_CRS_BUILD_OUT_DIR", str(out))
    monkeypatch.delenv("OSS_CRS_REBUILD_ID", raising=False)
    return out


@pytest.mark.parametrize("phase", ["build-target", "run"])
@pytest.mark.parametrize("rebuild_id", [None, 3])
def test_submit_build_output_always_writes_to_build_out_dir(
    tmp_path, monkeypatch, build_out, phase, rebuild_id
):
    # rebuild_id and OSS_CRS_CURRENT_PHASE no longer change where output goes:
    # a rebuild container mounts its rebuild output dir at OSS_CRS_BUILD_OUT_DIR.
    monkeypatch.setenv("OSS_CRS_CURRENT_PHASE", phase)
    src = tmp_path / "fuzzer"
    src.write_text("binary")

    LocalCRSUtils().submit_build_output(
        str(src), Path("bin/fuzzer"), rebuild_id=rebuild_id
    )

    assert (build_out / "bin" / "fuzzer").read_text() == "binary"


def test_download_build_output_reads_build_out_dir_without_rebuild_id(
    tmp_path, build_out
):
    (build_out / "fuzzer").write_text("base")
    dst = tmp_path / "dst" / "fuzzer"

    LocalCRSUtils().download_build_output("fuzzer", dst)

    assert dst.read_text() == "base"


@pytest.fixture
def rebuild_out(tmp_path, monkeypatch):
    out = tmp_path / "rebuild-out"
    (out / "my-crs" / "2").mkdir(parents=True)
    (out / "my-crs" / "2" / "fuzzer").write_text("rebuilt")
    monkeypatch.setenv("OSS_CRS_REBUILD_OUT_DIR", str(out))
    monkeypatch.setenv("OSS_CRS_NAME", "my-crs")
    return out


def test_download_build_output_reads_rebuild_dir_with_rebuild_id(
    tmp_path, build_out, rebuild_out
):
    (build_out / "fuzzer").write_text("base")
    dst = tmp_path / "dst" / "fuzzer"

    LocalCRSUtils().download_build_output("fuzzer", dst, rebuild_id=2)

    assert dst.read_text() == "rebuilt"


def test_download_build_output_uses_rebuild_id_from_env(
    tmp_path, monkeypatch, build_out, rebuild_out
):
    (build_out / "fuzzer").write_text("base")
    monkeypatch.setenv("OSS_CRS_REBUILD_ID", "2")
    dst = tmp_path / "dst" / "fuzzer"

    LocalCRSUtils().download_build_output("fuzzer", dst)

    assert dst.read_text() == "rebuilt"
