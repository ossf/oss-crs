# SPDX-License-Identifier: MIT
"""build-target fails fast when the local oss-crs-deps image is missing (#715)."""

from types import SimpleNamespace

import pytest

from oss_crs.src.crs_compose import CRSCompose


def _make_compose(monkeypatch) -> CRSCompose:
    compose = CRSCompose.__new__(CRSCompose)
    compose.crs_list = []
    monkeypatch.setattr(
        compose,
        "_resolve_target_build_options",
        lambda target, sanitizer=None: ("address", None, None),
    )
    return compose


def _target(calls: list):
    def build_docker_image():
        calls.append("build_docker_image")
        return None  # stop build_target right after the check

    return SimpleNamespace(build_docker_image=build_docker_image)


def test_missing_deps_image_stops_before_any_build(monkeypatch, capsys):
    compose = _make_compose(monkeypatch)
    monkeypatch.setattr("oss_crs.src.crs_compose.docker_available", lambda: True)
    monkeypatch.setattr("oss_crs.src.crs_compose.deps_image_exists", lambda: False)
    calls: list = []

    assert compose.build_target(_target(calls)) is False
    assert calls == []
    out = capsys.readouterr().out
    assert "oss-crs-deps" in out
    assert "oss-crs prepare" in out


@pytest.mark.parametrize(
    "docker_ok, image_ok",
    [(True, True), (False, False)],
    ids=["image-present", "no-docker-cli"],
)
def test_check_does_not_block_otherwise(monkeypatch, docker_ok, image_ok):
    compose = _make_compose(monkeypatch)
    monkeypatch.setattr("oss_crs.src.crs_compose.docker_available", lambda: docker_ok)
    monkeypatch.setattr("oss_crs.src.crs_compose.deps_image_exists", lambda: image_ok)
    calls: list = []

    compose.build_target(_target(calls))
    assert calls == ["build_docker_image"]
