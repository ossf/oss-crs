# SPDX-License-Identifier: MIT
"""Tests for the compose.yaml / crs.yaml JSON Schemas."""

import json
import sys
from argparse import Namespace
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from oss_crs.src import schema as schema_mod
from oss_crs.src.config.crs import CRSConfig
from oss_crs.src.config.crs_compose import CRSComposeConfig
from oss_crs.src.schema import compose_schema, crs_schema, handle_schema, render

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = Draft202012Validator(compose_schema())
CRS = Draft202012Validator(crs_schema())


def _errors(validator, data) -> list[str]:
    return [e.message for e in validator.iter_errors(data)]


# ---------------------------------------------------------------------------
# Committed files and real configs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(schema_mod.SCHEMAS))
def test_committed_schema_is_up_to_date(name):
    file_name, _ = schema_mod.SCHEMAS[name]
    committed = (REPO_ROOT / "schemas" / file_name).read_text()
    assert committed == render(name), (
        f"schemas/{file_name} is stale; run `uv run oss-crs schema --write`"
    )


@pytest.mark.parametrize("build", [compose_schema, crs_schema])
def test_schemas_are_valid_draft_2020_12(build):
    Draft202012Validator.check_schema(build())


def _repo_files(pattern: str) -> list[Path]:
    return sorted(p for p in REPO_ROOT.glob(pattern) if ".venv" not in p.parts)


@pytest.mark.parametrize(
    "path",
    _repo_files("example/*/compose*.yaml")
    + _repo_files("oss_crs/tests/**/compose*.yaml"),
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_repository_compose_files_match_schema(path):
    assert _errors(COMPOSE, yaml.safe_load(path.read_text())) == []


@pytest.mark.parametrize(
    "path",
    _repo_files("**/oss-crs/crs.yaml"),
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_repository_crs_files_match_schema(path):
    assert _errors(CRS, yaml.safe_load(path.read_text())) == []


# ---------------------------------------------------------------------------
# Parity with the Pydantic loaders
# ---------------------------------------------------------------------------

BASE_COMPOSE = {
    "run_env": "local",
    "docker_registry": "local",
    "oss_crs_infra": {"cpuset": "0-1", "memory": "8G"},
}
ENTRY = {"cpuset": "2-3", "memory": "4G", "source": {"local_path": "/x"}}


def _compose(**changes):
    data = json.loads(json.dumps(BASE_COMPOSE))
    data["my-crs"] = dict(ENTRY)
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def _entry(**changes):
    entry = dict(ENTRY)
    entry.update(changes)
    return _compose(**{"my-crs": entry})


def _pydantic_accepts_compose(data) -> bool:
    try:
        CRSComposeConfig.from_dict(json.loads(json.dumps(data)))
        return True
    except Exception:
        return False


EXTERNAL = {"url": "http://x", "key_env": "K"}

COMPOSE_CASES = [
    ("minimal", _compose(), True),
    ("fractional and spaced memory", _entry(memory="1.5 GB"), True),
    ("cpuset list", _entry(cpuset="0,2,4-7"), True),
    ("url and ref", _entry(source={"url": "https://x/y.git", "ref": "main"}), True),
    ("env map", _entry(additional_env={"A_B": "1"}), True),
    ("null env", _entry(additional_env=None), True),
    ("llm budget", _entry(llm_budget=5), True),
    (
        "legacy llm_config",
        _compose(llm_config={"litellm_config": str(REPO_ROOT / "pyproject.toml")}),
        True,
    ),
    ("null llm_config", _compose(llm_config=None), True),
    (
        "external llm",
        _compose(llm_config={"litellm": {"mode": "external", "external": EXTERNAL}}),
        True,
    ),
    ("bad memory unit", _entry(memory="8X"), False),
    ("memory without unit", _entry(memory="8"), False),
    ("bad cpuset", _entry(cpuset="0--3"), False),
    ("cpuset as number", _entry(cpuset=0), False),
    ("url without ref", _entry(source={"url": "https://x"}), False),
    ("local_path with ref", _entry(source={"local_path": "/x", "ref": "m"}), False),
    ("empty source", _entry(source={}), False),
    ("zero llm budget", _entry(llm_budget=0), False),
    ("bad env key", _entry(additional_env={"1BAD": "x"}), False),
    ("non-string env value", _entry(additional_env={"A": 1}), False),
    ("hyphen in mcp server", _entry(mcp_servers=["ast-grep"]), False),
    ("bad run_env", _compose(run_env="cloud"), False),
    ("missing infra", _compose(oss_crs_infra=None), False),
    ("bad CRS name", _compose(**{"../evil": dict(ENTRY)}), False),
    (
        "external mode without block",
        _compose(llm_config={"litellm": {"mode": "external"}}),
        False,
    ),
    (
        "external with url and url_env",
        _compose(
            llm_config={
                "litellm": {
                    "mode": "external",
                    "external": {**EXTERNAL, "url_env": "U"},
                }
            }
        ),
        False,
    ),
    (
        "internal mode with external block",
        _compose(llm_config={"litellm": {"mode": "internal", "external": EXTERNAL}}),
        False,
    ),
]


@pytest.mark.parametrize(
    ("data", "valid"),
    [case[1:] for case in COMPOSE_CASES],
    ids=[case[0] for case in COMPOSE_CASES],
)
def test_compose_schema_agrees_with_pydantic(data, valid):
    assert _pydantic_accepts_compose(data) is valid, "case is wrong for pydantic"
    assert (_errors(COMPOSE, data) == []) is valid


BASE_CRS = {
    "name": "my-crs",
    "type": ["bug-finding"],
    "version": "1.0.0",
    "crs_run_phase": {"main": {"dockerfile": "oss-crs/main.Dockerfile"}},
    "supported_target": {"mode": ["full"], "language": ["c"]},
}


def _crs(**changes):
    data = json.loads(json.dumps(BASE_CRS))
    data.update(changes)
    return data


def _pydantic_accepts_crs(data) -> bool:
    try:
        CRSConfig.from_dict(json.loads(json.dumps(data)))
        return True
    except Exception:
        return False


BUILD = {"name": "b", "dockerfile": "oss-crs/builder.Dockerfile"}

CRS_CASES = [
    ("minimal", _crs(), True),
    ("builds as list", _crs(target_build_phase=[BUILD]), True),
    ("builds as mapping", _crs(target_build_phase={"builds": [BUILD]}), True),
    (
        "infra dockerfile",
        _crs(crs_run_phase={"m": {"dockerfile": "oss-crs-infra:default-builder"}}),
        True,
    ),
    ("prepare hcl", _crs(prepare_phase={"hcl": "oss-crs/bake.hcl"}), True),
    ("required lists", _crs(required_inputs=["pov"], required_envs=["API_KEY"]), True),
    ("several types", _crs(type=["bug-fixing", "bug-fixing-ensemble"]), True),
    ("unknown type", _crs(type=["bug-findin"]), False),
    ("type as string", _crs(type="bug-finding"), False),
    ("blank version", _crs(version="   "), False),
    (
        "missing run phase",
        {k: v for k, v in BASE_CRS.items() if k != "crs_run_phase"},
        False,
    ),
    ("bad dockerfile", _crs(crs_run_phase={"m": {"dockerfile": "run.sh"}}), False),
    (
        "empty infra module",
        _crs(crs_run_phase={"m": {"dockerfile": "oss-crs-infra:"}}),
        False,
    ),
    ("hcl extension", _crs(prepare_phase={"hcl": "bake.txt"}), False),
    (
        "output with ..",
        _crs(target_build_phase=[{**BUILD, "outputs": ["../x"]}]),
        False,
    ),
    ("unknown required input", _crs(required_inputs=["povs"]), False),
    ("bad required env", _crs(required_envs=["1X"]), False),
    (
        "bad language",
        _crs(supported_target={"mode": ["full"], "language": ["cobol"]}),
        False,
    ),
    (
        "bad module env key",
        _crs(
            crs_run_phase={
                "m": {"dockerfile": "D.Dockerfile", "additional_env": {"a-b": "1"}}
            }
        ),
        False,
    ),
]


@pytest.mark.parametrize(
    ("data", "valid"),
    [case[1:] for case in CRS_CASES],
    ids=[case[0] for case in CRS_CASES],
)
def test_crs_schema_agrees_with_pydantic(data, valid):
    assert _pydantic_accepts_crs(data) is valid, "case is wrong for pydantic"
    assert (_errors(CRS, data) == []) is valid


# ---------------------------------------------------------------------------
# Intentional differences
# ---------------------------------------------------------------------------


def test_unknown_keys_are_schema_errors_to_catch_typos():
    """Pydantic ignores unknown keys; the schema flags them so typos show up."""
    typo = _entry(memroy="8G")
    assert _pydantic_accepts_compose(typo)
    assert any("memroy" in e for e in _errors(COMPOSE, typo))

    crs_typo = _crs(
        crs_run_phase={"m": {"dockerfile": "D.Dockerfile", "target_dependant": False}}
    )
    assert _pydantic_accepts_crs(crs_typo)
    assert any("target_dependant" in e for e in _errors(CRS, crs_typo))


def test_removed_keys_are_deprecated_not_errors():
    old = _crs(
        run={"image": "x"},
        target_build_phase=[{**BUILD, "snapshot": True}],
        crs_run_phase={"m": {"dockerfile": "D.Dockerfile", "run_snapshot": True}},
    )
    assert _pydantic_accepts_crs(old)
    assert _errors(CRS, old) == []
    schema = crs_schema()
    assert schema["properties"]["run"]["deprecated"] is True
    assert schema["$defs"]["BuildConfig"]["properties"]["snapshot"]["deprecated"]


def test_mcp_servers_at_top_level_is_rejected():
    data = _compose(mcp_servers=["ast_grep"])
    assert not _pydantic_accepts_compose(data)
    assert _errors(COMPOSE, data)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_handle_schema_prints_json(capsys):
    assert handle_schema(Namespace(kind="compose", write=False)) is True
    printed = json.loads(capsys.readouterr().out)
    assert printed["title"] == "OSS-CRS compose file"


def test_handle_schema_requires_a_kind(capsys):
    assert handle_schema(Namespace(kind=None, write=False)) is False
    assert "name a schema" in capsys.readouterr().err


def test_handle_schema_write(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(schema_mod, "SCHEMAS_DIR", tmp_path / "schemas")
    assert handle_schema(Namespace(kind=None, write=True)) is True
    written = sorted((tmp_path / "schemas").iterdir())
    assert [p.name for p in written] == ["compose.schema.json", "crs.schema.json"]
    for path in written:
        Draft202012Validator.check_schema(json.loads(path.read_text()))
    assert capsys.readouterr().out.count("Wrote ") == 2


def test_cli_dispatches_schema(monkeypatch, capsys):
    from oss_crs.src.cli import crs_compose as cli_mod

    monkeypatch.setattr(sys, "argv", ["oss-crs", "schema", "crs"])
    assert cli_mod.cli() is True
    assert json.loads(capsys.readouterr().out)["title"].startswith("OSS-CRS CRS")
