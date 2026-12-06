# SPDX-License-Identifier: MIT
"""Sidecar health polling must tolerate a service domain that does not resolve yet."""

import socket
import types

import pytest

import libCRS.local as local
from libCRS.local import LocalCRSUtils, ServiceDomainUnresolvedError


class _FakeClock:
    """Stands in for libCRS.local.time so backoff sleeps advance time instantly."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(
        local, "time", types.SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep)
    )
    return fake


@pytest.fixture
def crs_env(monkeypatch):
    monkeypatch.setenv("OSS_CRS_NAME", "my-crs")
    monkeypatch.setenv("BUILDER_MODULE", "builder-sidecar")


def _dns_resolving_after(monkeypatch, failures):
    """Make gethostbyname fail `failures` times, then resolve. Returns lookup log."""
    lookups = []

    def fake_gethostbyname(host):
        lookups.append(host)
        if failures is None or len(lookups) <= failures:
            raise socket.gaierror(-2, "Name or service not known")
        return "172.18.0.5"

    monkeypatch.setattr(local.socket, "gethostbyname", fake_gethostbyname)
    return lookups


def test_health_wait_retries_until_domain_resolves(monkeypatch, clock, crs_env):
    lookups = _dns_resolving_after(monkeypatch, failures=2)
    monkeypatch.setattr(local.http_requests, "get", lambda *a, **k: _Resp(200))

    assert LocalCRSUtils()._wait_for_service_health("builder-sidecar") is True
    assert lookups == ["builder-sidecar.my-crs"] * 3


def test_health_wait_gives_up_after_max_wait_when_domain_never_resolves(
    monkeypatch, clock, crs_env, caplog
):
    _dns_resolving_after(monkeypatch, failures=None)

    def unexpected_get(*args, **kwargs):
        raise AssertionError("/health must not be requested for an unresolved domain")

    monkeypatch.setattr(local.http_requests, "get", unexpected_get)

    assert (
        LocalCRSUtils()._wait_for_service_health("builder-sidecar", max_wait=30)
        is False
    )
    assert clock.now >= 30
    assert "builder-sidecar.my-crs" in caplog.text


def test_apply_patch_build_waits_for_late_sidecar(
    monkeypatch, clock, crs_env, tmp_path
):
    _dns_resolving_after(monkeypatch, failures=2)
    monkeypatch.setattr(local.http_requests, "get", lambda *a, **k: _Resp(200))
    monkeypatch.setattr(
        local.http_requests,
        "post",
        lambda *a, **k: _Resp(
            200, {"id": "job-1", "status": "done", "result": {"exit_code": 0}}
        ),
    )
    patch = tmp_path / "fix.diff"
    patch.write_text("")
    response_dir = tmp_path / "response"

    assert LocalCRSUtils().apply_patch_build(patch, response_dir) == 0
    assert (response_dir / "retcode").read_text() == "0"


def test_apply_patch_build_reports_unavailable_builder_in_response_dir(
    monkeypatch, clock, crs_env, tmp_path
):
    _dns_resolving_after(monkeypatch, failures=None)
    patch = tmp_path / "fix.diff"
    patch.write_text("")
    response_dir = tmp_path / "response"

    assert LocalCRSUtils().apply_patch_build(patch, response_dir) == 1
    assert (response_dir / "retcode").read_text() == "1"
    assert "Builder unavailable" in (response_dir / "stderr.log").read_text()


def test_run_pov_reports_unavailable_runner_in_response_dir(
    monkeypatch, clock, crs_env, tmp_path
):
    _dns_resolving_after(monkeypatch, failures=None)
    pov = tmp_path / "pov.bin"
    pov.write_bytes(b"\x00")
    response_dir = tmp_path / "response"

    assert LocalCRSUtils().run_pov(pov, "fuzz_xml", response_dir) == 1
    assert (response_dir / "retcode").read_text() == "1"
    assert (response_dir / "stderr.log").read_text() == "Runner unavailable"


def test_health_wait_still_fails_fast_without_crs_name(monkeypatch, clock):
    monkeypatch.delenv("OSS_CRS_NAME", raising=False)

    with pytest.raises(KeyError, match="OSS_CRS_NAME"):
        LocalCRSUtils()._wait_for_service_health("builder-sidecar")
    assert clock.now == 0


def test_get_service_domain_still_raises_runtime_error(monkeypatch, crs_env):
    _dns_resolving_after(monkeypatch, failures=None)

    with pytest.raises(RuntimeError, match="is not accessible") as exc_info:
        LocalCRSUtils().get_service_domain("builder-sidecar")
    assert isinstance(exc_info.value, ServiceDomainUnresolvedError)
