# SPDX-License-Identifier: MIT
"""Unit tests for the oss-crs gen-compose CLI handler."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from oss_crs.src.cli import crs_compose as cli_mod
from oss_crs.src.cli.crs_compose import _handle_gen_compose
from oss_crs.src.config.crs_compose import COMPOSE_RESERVED_KEYS, CRSComposeConfig
from oss_crs.src.cpuset import parse_cpuset


def _make_args(
    example: str,
    compose_output: Path,
    *,
    cpus: str | None = None,
    memory: str | None = None,
    litellm_external: list[str] | None = None,
    litellm_proxy: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        example=example,
        cpus=cpus,
        memory=memory,
        litellm_external=litellm_external,
        litellm_proxy=litellm_proxy,
        compose_output=compose_output,
    )


def _write_example(tmp_path: Path, name: str, data: dict) -> Path:
    example_dir = tmp_path / "example" / name
    example_dir.mkdir(parents=True, exist_ok=True)
    (example_dir / "compose.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    return example_dir


def test_compose_reserved_keys_match_model_fields() -> None:
    expected = set(CRSComposeConfig.model_fields) - {"crs_entries"}
    assert COMPOSE_RESERVED_KEYS == expected


def test_gen_compose_preserves_extra_ca_certs_when_scaling(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cli_mod, "_repo_root", lambda: tmp_path)
    _write_example(
        tmp_path,
        "custom-ca",
        {
            "run_env": "local",
            "docker_registry": "local",
            "extra_ca_certs": "/etc/pki/corp-root.pem",
            "oss_crs_infra": {"cpuset": "0-3", "memory": "8G"},
            "crs-libfuzzer": {
                "cpuset": "4-7",
                "memory": "8G",
                "source": {"local_path": "/tmp/crs-libfuzzer"},
            },
        },
    )
    out = tmp_path / "out.yaml"

    assert (
        _handle_gen_compose(_make_args("custom-ca", out, cpus="0-15", memory="32G"))
        is True
    )

    generated = yaml.safe_load(out.read_text())
    assert generated["extra_ca_certs"] == "/etc/pki/corp-root.pem"
    infra_cpus = parse_cpuset(generated["oss_crs_infra"]["cpuset"])
    crs_cpus = parse_cpuset(generated["crs-libfuzzer"]["cpuset"])
    assert len(infra_cpus) == 8
    assert len(crs_cpus) == 8
    assert generated["oss_crs_infra"]["memory"] == "16G"
    assert generated["crs-libfuzzer"]["memory"] == "16G"


def test_gen_compose_handles_null_infra_and_crs_sections(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cli_mod, "_repo_root", lambda: tmp_path)
    _write_example(
        tmp_path,
        "minimal-null",
        {
            "run_env": "local",
            "docker_registry": "local",
            "extra_ca_certs": "/etc/pki/corp-root.pem",
            "oss_crs_infra": None,
            "crs-libfuzzer": None,
        },
    )
    out = tmp_path / "out.yaml"

    assert (
        _handle_gen_compose(_make_args("minimal-null", out, cpus="0-7", memory="16G"))
        is True
    )

    generated = yaml.safe_load(out.read_text())
    assert generated["extra_ca_certs"] == "/etc/pki/corp-root.pem"
    assert parse_cpuset(generated["oss_crs_infra"]["cpuset"]) | parse_cpuset(
        generated["crs-libfuzzer"]["cpuset"]
    ) == set(range(8))


def test_gen_compose_rejects_conflicting_litellm_flags(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cli_mod, "_repo_root", lambda: tmp_path)
    out = tmp_path / "out.yaml"

    with pytest.raises(ValueError, match="cannot be used together"):
        _handle_gen_compose(
            _make_args(
                "crs-libfuzzer",
                out,
                litellm_external=["URL_ENV", "KEY_ENV"],
                litellm_proxy=["KEY_ENV", "openai"],
            )
        )
    assert not out.exists()
