# SPDX-License-Identifier: MIT
from pathlib import Path

from libCRS.base import SourceType
from libCRS.local import LocalCRSUtils


def test_download_source_uses_env_overrides(tmp_path: Path, monkeypatch):
    fuzz_proj = tmp_path / "fuzz-proj"
    fuzz_proj.mkdir()
    (fuzz_proj / "Dockerfile").write_text("FROM ubuntu:22.04\n")

    target_src = tmp_path / "target-src"
    target_src.mkdir()
    (target_src / "main.c").write_text("int main(void) { return 0; }\n")

    monkeypatch.setenv("OSS_CRS_FUZZ_PROJ", str(fuzz_proj))
    monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(target_src))

    utils = LocalCRSUtils()
    dst_proj = tmp_path / "dst-proj"
    dst_src = tmp_path / "dst-src"

    utils.download_source(SourceType.FUZZ_PROJ, dst_proj)
    utils.download_source(SourceType.TARGET_SOURCE, dst_src)

    assert (dst_proj / "Dockerfile").is_file()
    assert (dst_src / "main.c").is_file()


def test_get_service_url_uses_host_overrides(monkeypatch):
    monkeypatch.setenv("OSS_CRS_BUILDER_SIDECAR_URL", "http://127.0.0.1:41001/")
    monkeypatch.setenv("OSS_CRS_RUNNER_SIDECAR_URL", "http://127.0.0.1:41002")
    monkeypatch.setenv("OSS_CRS_SERVICE_URL_CUSTOM_SVC", "http://127.0.0.1:41003/")

    utils = LocalCRSUtils()

    assert utils._get_service_url("builder-sidecar") == "http://127.0.0.1:41001"
    assert utils._get_service_url("runner-sidecar") == "http://127.0.0.1:41002"
    assert utils._get_service_url("custom-svc") == "http://127.0.0.1:41003"
