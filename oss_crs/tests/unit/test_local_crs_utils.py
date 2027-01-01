# SPDX-License-Identifier: MIT
"""Unit tests for LocalCRSUtils sidecar integration.

Tests all INT-* requirements with mocked HTTP requests and DNS resolution.
No real Docker or sidecar services needed.
"""

from unittest.mock import MagicMock, patch

import pytest

# Patch socket.gethostbyname before importing local to avoid DNS errors
with patch("socket.gethostbyname", return_value="127.0.0.1"):
    from libCRS.libCRS.local import LocalCRSUtils


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _mock_response(status_code=200, json_data=None, content=b""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    resp.content = content
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = Exception(f"HTTP {status_code}")
    return resp


def _setup_rebuild_logs(tmp_path, rebuild_id, stdout="", stderr="", exit_code="0"):
    """Create log files at the path apply_patch_build/test reads via rsync_copy."""
    crs_name = "test-crs"
    rebuild_out = tmp_path / "rebuild_out"
    log_dir = rebuild_out / crs_name / str(rebuild_id)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "stdout.log").write_text(stdout)
    (log_dir / "stderr.log").write_text(stderr)
    (log_dir / "exit_code").write_text(exit_code)
    return rebuild_out


def _rebuild_env(tmp_path, rebuild_id, stdout="", stderr="", exit_code="0"):
    """Return a dict of env vars + create log files for rebuild output."""
    rebuild_out = _setup_rebuild_logs(tmp_path, rebuild_id, stdout, stderr, exit_code)
    return {
        "OSS_CRS_REBUILD_OUT_DIR": str(rebuild_out),
        "OSS_CRS_NAME": "test-crs",
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def crs_utils():
    with patch("libCRS.libCRS.local.socket.gethostbyname", return_value="127.0.0.1"):
        utils = LocalCRSUtils()
        # Pre-mark both builder and runner as healthy to skip health polling
        utils._builders_healthy = {"test-builder": True, "test-runner": True}
        # Mock get_service_domain so tests don't need OSS_CRS_NAME or real DNS
        utils.get_service_domain = lambda name: f"{name}.test-crs"
        return utils


# ---------------------------------------------------------------------------
# INT-01: apply_patch_build
# ---------------------------------------------------------------------------


class TestApplyPatchBuild:
    """INT-01: apply_patch_build calls /build and parses nested response."""

    @patch("libCRS.libCRS.local.http_requests")
    def test_successful_build_parses_nested_response(
        self, mock_requests, crs_utils, tmp_path
    ):
        # Sidecar returns nested format
        submit_resp = _mock_response(json_data={"id": "job123", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "job123",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "Build OK",
                    "stderr": "",
                    "rebuild_id": "build-abc",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "test.patch"
        patch_file.write_text("diff content")
        response_dir = tmp_path / "response"

        env = _rebuild_env(tmp_path, "build-abc", stdout="Build OK")
        env["OSS_CRS_BUILD_ID"] = "build-abc"
        with patch.dict("os.environ", env):
            exit_code = crs_utils.apply_patch_build(
                patch_file, response_dir, "test-builder"
            )

        assert exit_code == 0
        assert (response_dir / "retcode").read_text() == "0"
        assert (response_dir / "stdout.log").read_text() == "Build OK"
        assert (response_dir / "rebuild_id").read_text() == "build-abc"

    @patch("libCRS.libCRS.local.http_requests")
    def test_failed_build(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "job123", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "job123",
                "status": "done",
                "result": {
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "compile error",
                    "rebuild_id": "b1",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "test.patch"
        patch_file.write_text("bad diff")
        response_dir = tmp_path / "response"

        env = _rebuild_env(tmp_path, "b1", stderr="compile error", exit_code="1")
        env["OSS_CRS_BUILD_ID"] = "b1"
        with patch.dict("os.environ", env):
            exit_code = crs_utils.apply_patch_build(
                patch_file, response_dir, "test-builder"
            )

        assert exit_code == 1
        assert (response_dir / "retcode").read_text() == "1"
        assert (response_dir / "stderr.log").read_text() == "compile error"

    @patch("libCRS.libCRS.local.http_requests")
    def test_sends_builder_name_in_form_data(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "j1", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "j1",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "",
                    "stderr": "",
                    "rebuild_id": "b1",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "test.patch"
        patch_file.write_text("diff")
        response_dir = tmp_path / "response"

        env = _rebuild_env(tmp_path, "b1")
        env["OSS_CRS_BUILD_ID"] = "b1"
        with patch.dict("os.environ", env):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")

        # Verify builder_name was sent in the POST data
        call_args = mock_requests.post.call_args
        data = call_args.kwargs.get("data") or (
            call_args[1].get("data", {}) if len(call_args) > 1 else {}
        )
        assert "builder_name" in data

    def test_unavailable_builder_writes_exit_code_1(self, crs_utils, tmp_path):
        # Simulate health check failure by mocking _wait_for_service_health
        crs_utils._wait_for_service_health = lambda *a, **kw: False

        patch_file = tmp_path / "test.patch"
        patch_file.write_text("diff")
        response_dir = tmp_path / "response"

        exit_code = crs_utils.apply_patch_build(
            patch_file, response_dir, "test-builder"
        )

        assert exit_code == 1
        assert (response_dir / "retcode").read_text() == "1"

    @patch("libCRS.libCRS.local.http_requests")
    def test_stores_last_builder_and_build_id_on_success(
        self, mock_requests, crs_utils, tmp_path
    ):
        submit_resp = _mock_response(json_data={"id": "j1", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "j1",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "",
                    "stderr": "",
                    "rebuild_id": "stored-build-id",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "test.patch"
        patch_file.write_text("diff")
        response_dir = tmp_path / "response"

        env = _rebuild_env(tmp_path, "stored-build-id")
        env["OSS_CRS_BUILD_ID"] = "stored-build-id"
        with patch.dict("os.environ", env):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")

        assert crs_utils._last_rebuild_id == "stored-build-id"


# ---------------------------------------------------------------------------
# INT-02: download_build_output
# ---------------------------------------------------------------------------


class TestDownloadBuildOutput:
    """download_build_output copies build-target artifacts from local filesystem."""

    def test_copies_from_build_out_dir(self, crs_utils, tmp_path):
        build_out = tmp_path / "build_out"
        build_out.mkdir()
        (build_out / "fuzzer_binary").write_bytes(b"ELF")

        dst = tmp_path / "dst"
        with patch.dict("os.environ", {"OSS_CRS_BUILD_OUT_DIR": str(tmp_path)}):
            crs_utils.download_build_output("build_out/fuzzer_binary", dst)


class TestDownloadBuildOutputWithRebuildId:
    """download_build_output with rebuild_id copies from OSS_CRS_REBUILD_OUT_DIR."""

    @patch("libCRS.libCRS.local.rsync_copy")
    def test_copies_from_rebuild_out_dir_with_rebuild_id(
        self, mock_rsync, crs_utils, tmp_path
    ):
        dst = tmp_path / "artifacts"
        rebuild_out = tmp_path / "rebuild_out"
        rebuild_out.mkdir()
        with patch.dict(
            "os.environ",
            {
                "OSS_CRS_NAME": "test-crs",
                "OSS_CRS_REBUILD_OUT_DIR": str(rebuild_out),
            },
        ):
            crs_utils.download_build_output("build", dst, rebuild_id=1)

        # Verify rsync_copy was called with the rebuild output path
        call_args = mock_rsync.call_args
        src_path = call_args[0][0]
        assert "rebuild_out" in str(src_path)
        assert "test-crs" in str(src_path)
        assert "1" in str(src_path)

    @patch("libCRS.libCRS.local.rsync_copy")
    def test_ephemeral_container_uses_rebuild_out_dir(
        self, mock_rsync, crs_utils, tmp_path
    ):
        """When OSS_CRS_REBUILD_ID is set, copies from rebuild output directory."""
        dst = tmp_path / "artifacts"
        rebuild_out = tmp_path / "rebuild_out"
        rebuild_out.mkdir()
        with patch.dict(
            "os.environ",
            {
                "OSS_CRS_REBUILD_ID": "2",
                "OSS_CRS_NAME": "test-crs",
                "OSS_CRS_REBUILD_OUT_DIR": str(rebuild_out),
            },
        ):
            crs_utils.download_build_output("build", dst)

        call_args = mock_rsync.call_args
        src_path = call_args[0][0]
        assert "test-crs" in str(src_path)
        assert "2" in str(src_path)


# ---------------------------------------------------------------------------
# INT-03: run_pov routes to runner-sidecar
# ---------------------------------------------------------------------------


class TestRunPov:
    """INT-03: run_pov routes to runner-sidecar, not builder-sidecar."""

    @patch("libCRS.libCRS.local.http_requests")
    def test_routes_to_runner_sidecar(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": ""}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        crs_utils.run_pov(pov_file, "fuzzer", response_dir, "1", "test-runner")

        # Verify POST was to the runner URL (test-runner service)
        call_url = mock_requests.post.call_args[0][0]
        assert "test-runner" in call_url or "run-pov" in call_url

    @patch("libCRS.libCRS.local.http_requests")
    def test_sends_pov_as_file_upload(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 1, "stderr": "CRASH"}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        crs_utils.run_pov(pov_file, "fuzzer", response_dir, "1", "test-runner")

        call_kwargs = mock_requests.post.call_args
        data = call_kwargs.kwargs.get("data") or (
            call_kwargs[1].get("data", {}) if len(call_kwargs) > 1 else {}
        )
        assert "harness_name" in data
        # POV is uploaded as a file, not sent as form data path
        files = call_kwargs.kwargs.get("files") or (
            call_kwargs[1].get("files") if len(call_kwargs) > 1 else None
        )
        assert files is not None
        assert "pov" in files

    @patch("libCRS.libCRS.local.http_requests")
    def test_sends_harness_and_rebuild_id_in_data(
        self, mock_requests, crs_utils, tmp_path
    ):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": ""}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "testcase"
        pov_file.write_bytes(b"testdata")

        crs_utils.run_pov(pov_file, "fuzzer", response_dir, "1", "test-runner")

        call_kwargs = mock_requests.post.call_args
        data = call_kwargs.kwargs.get("data") or (
            call_kwargs[1].get("data", {}) if len(call_kwargs) > 1 else {}
        )
        assert data["harness_name"] == "fuzzer"
        assert data["rebuild_id"] == "1"

    @patch("libCRS.libCRS.local.http_requests")
    def test_writes_pov_exit_code(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 1, "stderr": "AddressSanitizer"}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        exit_code = crs_utils.run_pov(
            pov_file, "fuzzer", response_dir, "1", "test-runner"
        )

        assert exit_code == 1
        assert (response_dir / "retcode").read_text() == "1"
        assert (response_dir / "stderr.log").read_text() == "AddressSanitizer"

    @patch("libCRS.libCRS.local.http_requests")
    def test_pov_success_writes_exit_code_0(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": ""}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        exit_code = crs_utils.run_pov(
            pov_file, "fuzzer", response_dir, "1", "test-runner"
        )

        assert exit_code == 0
        assert (response_dir / "retcode").read_text() == "0"

    @patch("libCRS.libCRS.local.http_requests")
    def test_does_not_use_submit_and_poll(self, mock_requests, crs_utils, tmp_path):
        """run_pov is synchronous: no job ID polling should occur."""
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": ""}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        crs_utils.run_pov(pov_file, "fuzzer", response_dir, "1", "test-runner")

        # Only one POST call (the /run-pov call), no GET for /status/{job_id}
        assert mock_requests.post.call_count == 1
        # No GET calls were made (no job polling)
        assert mock_requests.get.call_count == 0

    @patch("libCRS.libCRS.local.http_requests")
    def test_omits_rebuild_id_when_none(self, mock_requests, crs_utils, tmp_path):
        """When rebuild_id is None (base build), the client must not send a
        rebuild_id field at all.  The server uses Form(None) default to detect
        this.  Sending a sentinel string instead of omitting the field caused
        a writable-overlay bug on the server side.
        """
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": ""}
        )
        response_dir = tmp_path / "response"
        pov_file = tmp_path / "crash"
        pov_file.write_bytes(b"crashdata")

        crs_utils.run_pov(
            pov_file, "fuzzer", response_dir, rebuild_id=None, builder="test-runner"
        )

        call_kwargs = mock_requests.post.call_args
        data = call_kwargs.kwargs.get("data") or (
            call_kwargs[1].get("data", {}) if len(call_kwargs) > 1 else {}
        )
        assert "rebuild_id" not in data, (
            f"Client must not send rebuild_id when it is None, "
            f"but sent: {data.get('rebuild_id')!r}"
        )


# ---------------------------------------------------------------------------
# INT-04: apply_patch_test
# ---------------------------------------------------------------------------


class TestApplyPatchTest:
    """INT-04: apply_patch_test calls /test with patch and nested response parsing."""

    @patch("libCRS.libCRS.local.http_requests")
    def test_parses_nested_test_response(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "t1", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "t1",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "tests passed",
                    "stderr": "",
                    "rebuild_id": "b1",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp
        response_dir = tmp_path / "response"
        patch_file = tmp_path / "test.diff"
        patch_file.write_text("patch content")

        env = _rebuild_env(tmp_path, "b1", stdout="tests passed")
        with patch.dict("os.environ", env):
            exit_code = crs_utils.apply_patch_test(
                patch_file, response_dir, "test-builder"
            )

        assert exit_code == 0
        assert (response_dir / "retcode").read_text() == "0"
        assert (response_dir / "stdout.log").read_text() == "tests passed"

    @patch("libCRS.libCRS.local.http_requests")
    def test_failed_test_writes_exit_code_1(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "t2", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "t2",
                "status": "done",
                "result": {
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "test failure",
                    "rebuild_id": "b2",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp
        response_dir = tmp_path / "response"
        patch_file = tmp_path / "test.diff"
        patch_file.write_text("patch content")

        env = _rebuild_env(tmp_path, "b2", stderr="test failure", exit_code="1")
        with patch.dict("os.environ", env):
            exit_code = crs_utils.apply_patch_test(
                patch_file, response_dir, "test-builder"
            )

        assert exit_code == 1
        assert (response_dir / "retcode").read_text() == "1"
        assert (response_dir / "stderr.log").read_text() == "test failure"

    @patch("libCRS.libCRS.local.http_requests")
    def test_sends_builder_name_and_build_id(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "t3", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "t3",
                "status": "done",
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp
        response_dir = tmp_path / "response"
        patch_file = tmp_path / "test.diff"
        patch_file.write_text("patch content")

        crs_utils.apply_patch_test(patch_file, response_dir, "test-builder")

        call_kwargs = mock_requests.post.call_args
        data = call_kwargs.kwargs.get("data") or (
            call_kwargs[1].get("data", {}) if len(call_kwargs) > 1 else {}
        )
        assert "crs_name" in data
        assert "builder_name" not in data  # test endpoint no longer needs builder_name

    @patch("libCRS.libCRS.local.http_requests")
    def test_sends_patch_file_to_test_endpoint(
        self, mock_requests, crs_utils, tmp_path
    ):
        """apply_patch_test sends the patch file to the /test endpoint."""
        submit_resp = _mock_response(json_data={"id": "t4", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "t4",
                "status": "done",
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp
        response_dir = tmp_path / "response"
        patch_file = tmp_path / "test.diff"
        patch_file.write_text("real patch content")

        crs_utils.apply_patch_test(patch_file, response_dir, "test-builder")

        # Verify files dict was passed with a "patch" key
        call_kwargs = mock_requests.post.call_args
        files = call_kwargs.kwargs.get("files") or (
            call_kwargs[1].get("files") if len(call_kwargs) > 1 else None
        )
        assert files is not None
        assert "patch" in files


# ---------------------------------------------------------------------------
# INT-05: response directory file name compatibility
# ---------------------------------------------------------------------------


class TestResponseDirCompat:
    """INT-05: Response directory files maintain expected names."""

    @patch("libCRS.libCRS.local.http_requests")
    def test_build_response_files(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "j1", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "j1",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "ok",
                    "stderr": "warn",
                    "rebuild_id": "bid",
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "p.diff"
        patch_file.write_text("")
        response_dir = tmp_path / "resp"

        env = _rebuild_env(tmp_path, "bid", stdout="ok", stderr="warn")
        env["OSS_CRS_BUILD_ID"] = "bid"
        with patch.dict("os.environ", env):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")

        # Verify exact file names that CRS modules expect
        assert (response_dir / "retcode").exists()
        assert (response_dir / "stdout.log").exists()
        assert (response_dir / "stderr.log").exists()
        assert (response_dir / "rebuild_id").exists()

    @patch("libCRS.libCRS.local.http_requests")
    def test_pov_response_files(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stderr": "no crash"}
        )
        response_dir = tmp_path / "resp"
        pov_file = tmp_path / "pov_input"
        pov_file.write_bytes(b"povdata")

        crs_utils.run_pov(pov_file, "fuzz", response_dir, "1", "test-runner")

        assert (response_dir / "retcode").exists()
        assert (response_dir / "stderr.log").exists()

    @patch("libCRS.libCRS.local.http_requests")
    def test_test_response_files(self, mock_requests, crs_utils, tmp_path):
        submit_resp = _mock_response(json_data={"id": "j2", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "j2",
                "status": "done",
                "result": {
                    "exit_code": 0,
                    "stdout": "pass",
                    "stderr": "",
                    "rebuild_id": None,
                },
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp
        response_dir = tmp_path / "resp"
        patch_file = tmp_path / "test.diff"
        patch_file.write_text("")

        crs_utils.apply_patch_test(patch_file, response_dir, "test-builder")

        assert (response_dir / "retcode").exists()

    @patch("libCRS.libCRS.local.http_requests")
    def test_build_exit_code_is_string_integer(
        self, mock_requests, crs_utils, tmp_path
    ):
        """build_exit_code file contains a plain integer string, not JSON."""
        submit_resp = _mock_response(json_data={"id": "j3", "status": "queued"})
        poll_resp = _mock_response(
            json_data={
                "id": "j3",
                "status": "done",
                "result": {"exit_code": 0, "stdout": "", "stderr": "", "rebuild_id": 1},
            }
        )
        mock_requests.post.return_value = submit_resp
        mock_requests.get.return_value = poll_resp

        patch_file = tmp_path / "p.diff"
        patch_file.write_text("")
        response_dir = tmp_path / "resp"

        env = _rebuild_env(tmp_path, 1)
        env["OSS_CRS_BUILD_ID"] = "b3"
        with patch.dict("os.environ", env):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")

        content = (response_dir / "retcode").read_text()
        assert content == "0"
        int(content)  # Must be parseable as int

    @patch("libCRS.libCRS.local.http_requests")
    def test_pov_exit_code_is_string_integer(self, mock_requests, crs_utils, tmp_path):
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 77, "stderr": ""}
        )
        response_dir = tmp_path / "resp"
        pov_file = tmp_path / "pov_input"
        pov_file.write_bytes(b"povdata")

        crs_utils.run_pov(pov_file, "fuzz", response_dir, "1", "test-runner")

        content = (response_dir / "retcode").read_text()
        assert content == "77"
        int(content)  # Must be parseable as int


class TestResponseDirReuse:
    """A response directory only has the results of the last call."""

    @staticmethod
    def _build_results(mock_requests, exit_code, rebuild_id):
        mock_requests.post.return_value = _mock_response(
            json_data={"id": "j1", "status": "queued"}
        )
        mock_requests.get.return_value = _mock_response(
            json_data={
                "id": "j1",
                "status": "done",
                "result": {"exit_code": exit_code, "rebuild_id": rebuild_id},
            }
        )

    @patch("libCRS.libCRS.local.http_requests")
    def test_failed_build_has_no_rebuild_id(self, mock_requests, crs_utils, tmp_path):
        patch_file = tmp_path / "p.diff"
        patch_file.write_text("")
        response_dir = tmp_path / "resp"

        self._build_results(mock_requests, 0, 1)
        with patch.dict("os.environ", _rebuild_env(tmp_path, 1, stdout="ok")):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")
        assert (response_dir / "rebuild_id").read_text() == "1"

        self._build_results(mock_requests, 1, 2)
        with patch.dict("os.environ", _rebuild_env(tmp_path, 2, stderr="error")):
            crs_utils.apply_patch_build(patch_file, response_dir, "test-builder")
        assert (response_dir / "retcode").read_text() == "1"
        assert (response_dir / "stderr.log").read_text() == "error"
        assert not (response_dir / "rebuild_id").exists()

    def test_build_project_error_leaves_no_results(self, crs_utils, tmp_path):
        response_dir = tmp_path / "resp"
        response_dir.mkdir()
        (response_dir / "retcode").write_text("0")
        (response_dir / "rebuild_id").write_text("1")
        (response_dir / "notes.txt").write_text("keep")

        with pytest.raises(RuntimeError):
            crs_utils.build_project(response_dir, fuzz_proj_dir=tmp_path / "missing")

        assert [p.name for p in response_dir.iterdir()] == ["notes.txt"]

    def test_unavailable_builder_keeps_no_test_output(self, crs_utils, tmp_path):
        patch_file = tmp_path / "p.diff"
        patch_file.write_text("")
        response_dir = tmp_path / "resp"
        response_dir.mkdir()
        for name in ("stdout.log", "exit_code"):
            (response_dir / name).write_text("old")

        with patch.object(crs_utils, "_submit_and_poll", return_value=None):
            crs_utils.apply_patch_test(patch_file, response_dir, "test-builder")

        names = sorted(p.name for p in response_dir.iterdir())
        assert names == ["retcode", "stderr.log"]

    @patch("libCRS.libCRS.local.http_requests")
    def test_pov_without_output(self, mock_requests, crs_utils, tmp_path):
        """Old logs are removed, but the rebuild_id of a build is kept."""
        pov_file = tmp_path / "pov_input"
        pov_file.write_bytes(b"povdata")
        response_dir = tmp_path / "resp"
        response_dir.mkdir()
        (response_dir / "stderr.log").write_text("AddressSanitizer: old crash")
        (response_dir / "rebuild_id").write_text("1")
        mock_requests.post.return_value = _mock_response(
            json_data={"exit_code": 0, "stdout": "", "stderr": ""}
        )

        crs_utils.run_pov(pov_file, "fuzz", response_dir, "1", "test-runner")

        names = sorted(p.name for p in response_dir.iterdir())
        assert names == ["rebuild_id", "retcode"]


class TestDiffAgainstBase:
    """_diff_against_base produces a root-relative, git-apply-able diff."""

    @staticmethod
    def _git_apply(base_dir, diff_bytes, dst_dir):
        import shutil
        import subprocess

        shutil.copytree(base_dir, dst_dir)
        diff_file = dst_dir.parent / "applied.diff"
        diff_file.write_bytes(diff_bytes)
        subprocess.run(["git", "apply", str(diff_file)], cwd=str(dst_dir), check=True)

    def test_roundtrip_modify_add_delete(self, tmp_path):
        base = tmp_path / "base"
        base.mkdir()
        (base / "keep.txt").write_text("unchanged\n")
        (base / "mod.txt").write_text("original\n")
        (base / "gone.txt").write_text("to be deleted\n")
        sub = base / "sub"
        sub.mkdir()
        (sub / "nested.c").write_text("int main(){return 0;}\n")

        new = tmp_path / "new"
        new.mkdir()
        (new / "keep.txt").write_text("unchanged\n")
        (new / "mod.txt").write_text("modified\n")  # modify
        (new / "added.txt").write_text("brand new\n")  # add
        new_sub = new / "sub"
        new_sub.mkdir()
        (new_sub / "nested.c").write_text("int main(){return 0;}\n")
        # gone.txt deleted

        diff = LocalCRSUtils._diff_against_base(base, new)
        assert diff, "expected a non-empty diff"

        # Applying the diff to a fresh copy of base must reproduce `new`.
        applied = tmp_path / "applied"
        self._git_apply(base, diff, applied)

        assert (applied / "mod.txt").read_text() == "modified\n"
        assert (applied / "added.txt").read_text() == "brand new\n"
        assert not (applied / "gone.txt").exists()
        assert (applied / "keep.txt").read_text() == "unchanged\n"

    def test_identical_dirs_empty_diff(self, tmp_path):
        base = tmp_path / "base"
        base.mkdir()
        (base / "a.txt").write_text("same\n")
        new = tmp_path / "new"
        new.mkdir()
        (new / "a.txt").write_text("same\n")

        assert LocalCRSUtils._diff_against_base(base, new) == b""
