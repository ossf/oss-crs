# SPDX-License-Identifier: MIT
"""Check functionality-test metrics against the actual project test runner."""

import json
from pathlib import Path

import docker
import pytest

from .conftest import docker_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker,
    pytest.mark.skipif(not docker_available(), reason="Docker not available"),
]


@pytest.fixture(scope="module")
def project_image():
    # Same base image as the mock C project, with /src and /out but no test script.
    image = "ghcr.io/aixcc-finals/base-builder:v1.3.0"
    client = docker.from_env()
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        client.images.pull(image)
    finally:
        client.close()
    return image


@pytest.mark.parametrize(
    ("filename", "line", "exit_code", "skipped"),
    [
        ("note.txt", "hello", 0, True),
        ("test.sh", "exit 0", 0, False),
        ("test.sh", "exit 1", 1, False),
    ],
    ids=["missing-script", "passing-script", "failing-script"],
)
def test_patch_test_metrics(
    tmp_path, monkeypatch, project_image, filename, line, exit_code, skipped
):
    sidecar = Path(__file__).resolve().parents[3] / "oss-crs-infra" / "builder-sidecar"
    monkeypatch.syspath_prepend(str(sidecar))
    import server

    monkeypatch.setenv("PROJECT_BASE_IMAGE", project_image)
    monkeypatch.setenv("REBUILD_OUT_DIR", str(tmp_path / "rebuild"))
    monkeypatch.setenv("HOST_REBUILD_OUT_DIR", str(tmp_path / "rebuild"))
    monkeypatch.setenv("HANDLER_SCRIPT_PATH", str(sidecar / "oss_crs_handler.sh"))
    monkeypatch.setenv("RUN_TESTS_SCRIPT_PATH", str(sidecar / "run_tests.sh"))
    monkeypatch.setenv("INCREMENTAL_BUILD", "false")
    monkeypatch.setattr(server, "_API_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(server, "job_results", {"job": {}})
    patch = f"--- /dev/null\n+++ b/{filename}\n@@ -0,0 +1 @@\n+{line}\n"
    server._run_job(
        "test",
        "job",
        patch_content=patch.encode(),
        fuzz_proj_patch_content=b"",
        crs_name="patch-check",
        rebuild_id=1,
        cpuset="",
        mem_limit="",
    )
    event = json.loads(
        (tmp_path / "logs/patch-check/libcrs-sidecar-metrics.jsonl").read_text()
    )
    assert event["exit_code"] == exit_code
    assert event["test_passed"] is (exit_code == 0)
    assert event["skipped"] is skipped
    assert "test_skipped" not in server.get_job_status("job")["result"]
