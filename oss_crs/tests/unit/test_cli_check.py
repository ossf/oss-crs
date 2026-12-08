# SPDX-License-Identifier: MIT
"""Unit tests for ``oss-crs check``."""

import json
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from oss_crs.src.cli import check as check_mod
from oss_crs.src.cli.check import (
    ERROR,
    WARNING,
    CheckReport,
    _check_resources,
    handle_check,
    run_checks,
)
from oss_crs.src.config.crs_compose import CRSComposeConfig

FIXTURE_CRS = (
    Path(__file__).resolve().parents[1]
    / "integration"
    / "fixtures"
    / "builder-sidecar-lite"
)


def _crs_dir(tmp_path: Path, name: str = "crs", extra_yaml: str = "") -> Path:
    dest = tmp_path / name
    shutil.copytree(FIXTURE_CRS, dest)
    if extra_yaml:
        with open(dest / "oss-crs" / "crs.yaml", "a") as f:
            f.write(extra_yaml)
    return dest


def _compose(tmp_path: Path, body: str, header: str | None = None) -> Path:
    if header is None:
        header = (
            "run_env: local\n"
            "docker_registry: local\n"
            "oss_crs_infra:\n"
            '  cpuset: "0"\n'
            "  memory: 1G\n"
        )
    path = tmp_path / "compose.yaml"
    path.write_text(header + body)
    return path


def _local_entry(name: str, path: Path, cpuset: str = "1", extra: str = "") -> str:
    return (
        f"{name}:\n"
        f'  cpuset: "{cpuset}"\n'
        "  memory: 1G\n"
        "  source:\n"
        f"    local_path: {path}\n"
        f"{extra}"
    )


def _run(compose: Path, tmp_path: Path, **kwargs) -> CheckReport:
    kwargs.setdefault("host_checks", False)
    return run_checks(compose, tmp_path / "work", **kwargs)


def _messages(report: CheckReport, level: str, check: str | None = None):
    return [
        f.message
        for f in report.findings
        if f.level == level and (check is None or f.check == check)
    ]


# ---------------------------------------------------------------------------
# Compose parsing
# ---------------------------------------------------------------------------


def test_valid_local_crs_has_no_findings(tmp_path):
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path)))
    report = _run(compose, tmp_path)
    assert report.findings == []
    assert report.to_dict()["ok"] is True


def test_validation_errors_are_reported_per_field(tmp_path):
    compose = _compose(
        tmp_path,
        "crs:\n"
        '  cpuset: "1"\n'
        "  memory: 8X\n"
        "  source:\n"
        "    url: https://example.com/crs.git\n",
    )
    report = _run(compose, tmp_path)
    messages = _messages(report, ERROR, "compose")
    assert any(m.startswith("crs.memory: Unknown memory unit") for m in messages)
    assert any(m.startswith("crs.source: 'ref' is required") for m in messages)


def test_invalid_yaml_is_an_error(tmp_path):
    compose = tmp_path / "compose.yaml"
    compose.write_text("run_env: [unclosed\n")
    report = _run(compose, tmp_path)
    assert _messages(report, ERROR, "compose")[0].startswith("invalid YAML")


def test_non_mapping_root_is_an_error_not_a_crash(tmp_path):
    compose = tmp_path / "compose.yaml"
    compose.write_text("- just\n- a list\n")
    report = _run(compose, tmp_path)
    assert len(report.errors) == 1


def test_missing_compose_file_is_an_error(tmp_path):
    report = _run(tmp_path / "nope.yaml", tmp_path)
    assert _messages(report, ERROR, "compose")[0].startswith("cannot read")


# ---------------------------------------------------------------------------
# Sources and CRS configs
# ---------------------------------------------------------------------------


def test_missing_local_path(tmp_path):
    compose = _compose(tmp_path, _local_entry("crs", tmp_path / "missing"))
    report = _run(compose, tmp_path)
    assert "local_path does not exist" in _messages(report, ERROR, "source")[0]


def test_local_path_without_crs_yaml(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    compose = _compose(tmp_path, _local_entry("crs", empty))
    report = _run(compose, tmp_path)
    assert "has no oss-crs/crs.yaml" in _messages(report, ERROR, "source")[0]


def test_uncloned_url_is_a_warning_and_creates_nothing(tmp_path):
    compose = _compose(
        tmp_path,
        "crs:\n"
        '  cpuset: "1"\n'
        "  memory: 1G\n"
        "  source:\n"
        "    url: https://example.com/crs.git\n"
        "    ref: main\n",
    )
    report = _run(compose, tmp_path)
    assert report.errors == []
    assert "is not cloned yet" in _messages(report, WARNING, "source")[0]
    assert not (tmp_path / "work").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_existing_checkout_is_checked_and_origin_mismatch_warns(tmp_path):
    work = tmp_path / "work"
    checkout = work / "crs_compose" / "crs_src" / "crs"
    checkout.parent.mkdir(parents=True)
    shutil.copytree(FIXTURE_CRS, checkout)
    (checkout / "oss-crs" / "patcher.Dockerfile").unlink()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", "https://x/old.git"],
        check=True,
    )
    compose = _compose(
        tmp_path,
        "crs:\n"
        '  cpuset: "1"\n'
        "  memory: 1G\n"
        "  source:\n"
        "    url: https://x/new.git\n"
        "    ref: main\n",
    )
    report = _run(compose, tmp_path)
    assert "points at https://x/old.git" in _messages(report, WARNING, "source")[0]
    # The checkout's CRS config was still checked.
    assert "patcher" in _messages(report, ERROR, "crs-files")[0]


def test_same_origin_with_git_suffix_does_not_warn(tmp_path):
    assert check_mod._same_repo_url("https://x/a.git", "https://x/a/")


def test_invalid_crs_yaml(tmp_path):
    crs = _crs_dir(tmp_path)
    (crs / "oss-crs" / "crs.yaml").write_text("name: x\ntype: [not-a-type]\n")
    compose = _compose(tmp_path, _local_entry("crs", crs))
    report = _run(compose, tmp_path)
    assert _messages(report, ERROR, "crs-config")


def test_missing_dockerfiles_and_hcl(tmp_path):
    crs = _crs_dir(tmp_path)
    (crs / "oss-crs" / "builder.Dockerfile").unlink()
    with open(crs / "oss-crs" / "crs.yaml", "a") as f:
        f.write("prepare_phase:\n  hcl: oss-crs/missing.hcl\n")
    compose = _compose(tmp_path, _local_entry("crs", crs))
    report = _run(compose, tmp_path)
    messages = _messages(report, ERROR, "crs-files")
    assert any("build 'default-build' dockerfile not found" in m for m in messages)
    assert any("prepare_phase.hcl not found" in m for m in messages)


def test_oss_crs_infra_dockerfile_reference_resolves(tmp_path):
    crs = _crs_dir(tmp_path)
    yaml_path = crs / "oss-crs" / "crs.yaml"
    yaml_path.write_text(
        yaml_path.read_text().replace(
            "oss-crs/builder.Dockerfile", "oss-crs-infra:default-builder"
        )
    )
    compose = _compose(tmp_path, _local_entry("crs", crs))
    assert _run(compose, tmp_path).findings == []


# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------


def test_missing_required_env(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_TEST_TOKEN", raising=False)
    crs = _crs_dir(tmp_path, extra_yaml="required_envs:\n  - CHECK_TEST_TOKEN\n")
    compose = _compose(tmp_path, _local_entry("crs", crs))
    report = _run(compose, tmp_path)
    assert "CHECK_TEST_TOKEN" in _messages(report, ERROR, "env")[0]

    monkeypatch.setenv("CHECK_TEST_TOKEN", "x")
    assert _run(compose, tmp_path).findings == []


def test_unresolved_optional_additional_env_warns(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_TEST_UNSET", raising=False)
    extra = "  additional_env:\n    OPT: ${CHECK_TEST_UNSET}\n"
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path), extra=extra))
    report = _run(compose, tmp_path)
    assert report.errors == []
    assert "CHECK_TEST_UNSET" in _messages(report, WARNING, "env")[0]


# ---------------------------------------------------------------------------
# LLM config
# ---------------------------------------------------------------------------


def _litellm_config(tmp_path: Path, env: str, model: str = "model-a") -> Path:
    path = tmp_path / "litellm.yaml"
    path.write_text(
        "model_list:\n"
        f"  - model_name: {model}\n"
        "    litellm_params:\n"
        f"      model: openai/{model}\n"
        f"      api_key: os.environ/{env}\n"
    )
    return path


def _internal_llm_header(config_path: Path) -> str:
    return (
        "run_env: local\n"
        "docker_registry: local\n"
        "oss_crs_infra:\n"
        '  cpuset: "0"\n'
        "  memory: 1G\n"
        "llm_config:\n"
        "  litellm:\n"
        "    mode: internal\n"
        "    internal:\n"
        f"      config_path: {config_path}\n"
    )


def test_internal_llm_missing_env(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_TEST_KEY", raising=False)
    header = _internal_llm_header(_litellm_config(tmp_path, "CHECK_TEST_KEY"))
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path)), header)
    report = _run(compose, tmp_path)
    assert "CHECK_TEST_KEY" in _messages(report, ERROR, "llm")[0]


def test_internal_llm_missing_required_model(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_TEST_KEY", "x")
    header = _internal_llm_header(_litellm_config(tmp_path, "CHECK_TEST_KEY"))
    crs = _crs_dir(tmp_path, extra_yaml="required_llms:\n  - model-b\n")
    compose = _compose(tmp_path, _local_entry("crs", crs), header)
    report = _run(compose, tmp_path)
    assert "model-b" in _messages(report, ERROR, "llm")[0]


def test_required_llms_without_llm_config_warns(tmp_path):
    crs = _crs_dir(tmp_path, extra_yaml="required_llms:\n  - model-a\n")
    extra = "  llm_budget: 5\n"
    compose = _compose(tmp_path, _local_entry("crs", crs, extra=extra))
    report = _run(compose, tmp_path)
    assert report.errors == []
    warnings = _messages(report, WARNING, "llm")
    assert any("llm_budget is set" in m for m in warnings)
    assert any("required_llms are declared" in m for m in warnings)


def test_external_llm_model_check_skipped_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_TEST_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("CHECK_TEST_KEY", "x")
    header = (
        "run_env: local\n"
        "docker_registry: local\n"
        "oss_crs_infra:\n"
        '  cpuset: "0"\n'
        "  memory: 1G\n"
        "llm_config:\n"
        "  litellm:\n"
        "    mode: external\n"
        "    external:\n"
        "      url_env: CHECK_TEST_URL\n"
        "      key_env: CHECK_TEST_KEY\n"
    )
    crs = _crs_dir(tmp_path, extra_yaml="required_llms:\n  - model-a\n")
    compose = _compose(tmp_path, _local_entry("crs", crs), header)
    report = _run(compose, tmp_path, offline=True)
    assert report.errors == []
    assert "--offline" in _messages(report, WARNING, "llm")[0]


# ---------------------------------------------------------------------------
# CA bundle
# ---------------------------------------------------------------------------


def test_invalid_extra_ca_certs(tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("not a certificate\n")
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path)))
    report = _run(compose, tmp_path, extra_ca_certs=bundle)
    assert "contains no certificate" in _messages(report, ERROR, "ca-certs")[0]


# ---------------------------------------------------------------------------
# Host resources
# ---------------------------------------------------------------------------


def _resources_config(entries: dict[str, tuple[str, str]]) -> CRSComposeConfig:
    data = {
        "run_env": "local",
        "docker_registry": "local",
        "oss_crs_infra": {"cpuset": "0-1", "memory": "1G"},
    }
    for name, (cpuset, memory) in entries.items():
        data[name] = {
            "cpuset": cpuset,
            "memory": memory,
            "source": {"local_path": "/unused"},
        }
    return CRSComposeConfig.from_dict(data)


def test_cpuset_beyond_host_warns():
    config = _resources_config({"a": ("2-9", "1G")})
    report = CheckReport(compose_file="x")
    _check_resources(report, config, cpus=set(range(4)), memory=None)
    assert "uses CPUs 4-9" in _messages(report, WARNING, "resources")[0]


def test_crs_overlap_warns_but_infra_overlap_does_not():
    config = _resources_config({"a": ("0-2", "1G"), "b": ("2-3", "1G")})
    report = CheckReport(compose_file="x")
    _check_resources(report, config, cpus=set(range(8)), memory=None)
    messages = _messages(report, WARNING, "resources")
    assert messages == ["CRS 'a' and 'b' share CPUs 2"]


def test_memory_over_host_warns():
    config = _resources_config({"a": ("2", "6G")})
    report = CheckReport(compose_file="x")
    _check_resources(report, config, cpus=set(range(8)), memory=4 * 1024**3)
    assert "add up to 7G" in _messages(report, WARNING, "resources")[0]


def test_host_checks_can_be_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(check_mod, "host_cpus", lambda: {0})
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path), "5"))
    assert _run(compose, tmp_path, host_checks=True).warnings
    assert _run(compose, tmp_path, host_checks=False).findings == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _args(compose: Path, tmp_path: Path, **overrides) -> Namespace:
    values = dict(
        compose_file=compose,
        work_dir=tmp_path / "work",
        extra_ca_certs=None,
        offline=False,
        json=False,
        strict=False,
        skip_host_checks=True,
    )
    values.update(overrides)
    return Namespace(**values)


def test_handle_check_exit_status_and_strict(tmp_path):
    uncloned = (
        "crs:\n"
        '  cpuset: "1"\n'
        "  memory: 1G\n"
        "  source:\n"
        "    url: https://example.com/crs.git\n"
        "    ref: main\n"
    )
    compose = _compose(tmp_path, uncloned)
    assert handle_check(_args(compose, tmp_path)) is True
    assert handle_check(_args(compose, tmp_path, strict=True)) is False

    broken = _compose(tmp_path, _local_entry("crs", tmp_path / "missing"))
    assert handle_check(_args(broken, tmp_path)) is False


def test_handle_check_json_output(tmp_path, capsys):
    compose = _compose(tmp_path, _local_entry("crs", tmp_path / "missing"))
    handle_check(_args(compose, tmp_path, json=True))
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["errors"] == 1
    assert out["findings"][0]["check"] == "source"
    assert out["findings"][0]["subject"] == "crs"


def test_cli_dispatches_check_without_initializing_crs_compose(tmp_path, monkeypatch):
    from oss_crs.src.cli import crs_compose as cli_mod

    def fail(*_args, **_kwargs):
        raise AssertionError("check must not build a CRSCompose")

    monkeypatch.setattr(cli_mod.CRSCompose, "from_yaml_file", fail)
    compose = _compose(tmp_path, _local_entry("crs", _crs_dir(tmp_path)))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "oss-crs",
            "check",
            "--compose-file",
            str(compose),
            "--work-dir",
            str(tmp_path / "work"),
            "--skip-host-checks",
        ],
    )
    assert cli_mod.cli() is True
