# SPDX-License-Identifier: MIT
"""Tests for layered compose files (``--compose-file`` given more than once)."""

import json
import sys
from pathlib import Path

import pytest
import yaml

from oss_crs.src.cli import compose_config
from oss_crs.src.config.compose_merge import (
    RESET,
    ComposeMergeError,
    Override,
    describe_sources,
    load_compose_files,
    load_layer,
    merge,
    merge_layers,
    parse_layer,
    strip_markers,
)
from oss_crs.src.config.crs_compose import CRSComposeConfig

REPO_ROOT = Path(__file__).resolve().parents[3]

BASE = """\
run_env: local
docker_registry: local
oss_crs_infra:
  cpuset: "0-3"
  memory: "16G"
crs-libfuzzer:
  cpuset: "4-7"
  memory: "16G"
  additional_env:
    A: "1"
    B: "2"
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


# ---------------------------------------------------------------------------
# merge rules
# ---------------------------------------------------------------------------


def test_mappings_merge_recursively():
    base = {"a": {"x": 1, "y": {"p": 1, "q": 2}}, "b": 1}
    over = {"a": {"y": {"q": 3, "r": 4}}, "c": 2}
    assert merge(base, over) == {
        "a": {"x": 1, "y": {"p": 1, "q": 3, "r": 4}},
        "b": 1,
        "c": 2,
    }


def test_merge_does_not_modify_inputs():
    base = {"a": {"x": 1}}
    over = {"a": {"y": 2}}
    merge(base, over)
    assert base == {"a": {"x": 1}}
    assert over == {"a": {"y": 2}}


@pytest.mark.parametrize(
    ("base", "over", "expected"),
    [
        ({"k": 1}, {"k": 2}, {"k": 2}),
        ({"k": [1, 2]}, {"k": [3]}, {"k": [3]}),
        ({"k": {"x": 1}}, {"k": "scalar"}, {"k": "scalar"}),
        ({"k": "scalar"}, {"k": {"x": 1}}, {"k": {"x": 1}}),
        ({"k": 1}, {"k": None}, {"k": None}),
        ({}, {"k": {"x": 1}}, {"k": {"x": 1}}),
    ],
)
def test_scalars_and_lists_replace(base, over, expected):
    assert merge(base, over) == expected


def test_reset_removes_key():
    assert merge({"a": 1, "b": {"c": 1, "d": 2}}, {"a": RESET, "b": {"c": RESET}}) == {
        "b": {"d": 2}
    }


def test_reset_of_missing_key_is_ignored():
    assert merge({"a": 1}, {"zzz": RESET}) == {"a": 1}


def test_override_replaces_mapping():
    base = {"a": {"x": 1, "y": 2}}
    assert merge(base, {"a": Override({"z": 3})}) == {"a": {"z": 3}}


def test_crs_source_is_replaced_not_merged():
    base = {"my-crs": {"source": {"url": "https://x", "ref": "main"}}}
    over = {"my-crs": {"source": {"local_path": "/src"}}}
    assert merge(base, over) == {"my-crs": {"source": {"local_path": "/src"}}}


@pytest.mark.parametrize("reserved", ["oss_crs_infra", "llm_config"])
def test_source_rule_only_applies_to_crs_entries(reserved):
    base = {reserved: {"source": {"a": 1}}}
    over = {reserved: {"source": {"b": 2}}}
    assert merge(base, over) == {reserved: {"source": {"a": 1, "b": 2}}}


def test_nested_source_key_merges():
    base = {"crs": {"additional_env": {"source": "x"}}}
    assert merge(base, {"crs": {"additional_env": {"OTHER": "y"}}}) == {
        "crs": {"additional_env": {"source": "x", "OTHER": "y"}}
    }


def test_strip_markers():
    value = {"a": RESET, "b": Override({"c": [1, RESET, Override(2)]})}
    assert strip_markers(value) == {"b": {"c": [1, 2]}}


def test_merge_layers_applies_in_order():
    layers = [{"k": 1, "m": {"a": 1}}, {"k": 2, "m": {"b": 2}}, {"k": 3}]
    assert merge_layers(layers) == {"k": 3, "m": {"a": 1, "b": 2}}


def test_merge_layers_strips_markers_left_in_base():
    assert merge_layers([{"a": RESET, "b": 1}]) == {"b": 1}


def test_markers_never_leak_into_result():
    merged = merge_layers(
        [{"a": {"x": 1}}, {"a": Override({"y": {"z": RESET}}), "b": RESET}]
    )
    assert merged == {"a": {"y": {}}}
    assert "!reset" not in yaml.safe_dump(merged)


# ---------------------------------------------------------------------------
# YAML tags and parsing
# ---------------------------------------------------------------------------


def test_reset_tag_parses():
    data = parse_layer("a: !reset null\nb: !reset {}\nc: !reset\n")
    assert data == {"a": RESET, "b": RESET, "c": RESET}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("k: !override {x: 1}", {"x": 1}),
        ("k: !override [1, 2]", [1, 2]),
        ("k: !override 4", 4),
        ("k: !override '4'", "4"),
        ("k: !override true", True),
        ("k: !override text", "text"),
    ],
)
def test_override_tag_keeps_types(text, value):
    assert parse_layer(text) == {"k": Override(value)}


def test_empty_layer_is_empty_mapping():
    assert parse_layer("") == {}
    assert parse_layer("# only a comment\n") == {}


@pytest.mark.parametrize("text", ["- a\n- b\n", "just a string\n", "42\n"])
def test_non_mapping_layer_rejected(text):
    with pytest.raises(ComposeMergeError, match="mapping at the top level"):
        parse_layer(text, "f.yaml")


def test_non_string_top_level_key_rejected():
    with pytest.raises(ComposeMergeError, match="must be strings"):
        parse_layer("1: a\n", "f.yaml")


def test_invalid_yaml_names_file():
    with pytest.raises(ComposeMergeError, match=r"^f\.yaml: invalid YAML"):
        parse_layer("a: [1, 2\n", "f.yaml")


def test_unknown_tags_still_rejected():
    with pytest.raises(ComposeMergeError, match="invalid YAML"):
        parse_layer("a: !!python/object:os.system x\n")


def test_load_layer_errors(tmp_path):
    with pytest.raises(ComposeMergeError, match="compose file not found"):
        load_layer(tmp_path / "missing.yaml")
    with pytest.raises(ComposeMergeError, match="is a directory"):
        load_layer(tmp_path)


def test_load_compose_files_requires_one_file():
    with pytest.raises(ComposeMergeError, match="at least one"):
        load_compose_files([])


def test_describe_sources():
    assert describe_sources([Path("a.yaml")]) == "a.yaml"
    assert (
        describe_sources([Path("a.yaml"), Path("b.yaml"), Path("c.yaml")])
        == "a.yaml (with overrides: b.yaml, c.yaml)"
    )


# ---------------------------------------------------------------------------
# Parity with single-file loading
# ---------------------------------------------------------------------------

COMPOSE_FILES = sorted(
    p
    for pattern in ("example/**/compose*.yaml", "oss_crs/tests/**/compose*.yaml")
    for p in REPO_ROOT.glob(pattern)
)


@pytest.mark.parametrize(
    "path", COMPOSE_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT))
)
def test_single_file_loads_exactly_as_before(path):
    assert load_compose_files([path]) == (yaml.safe_load(path.read_text()) or {})


def test_repo_has_compose_files():
    assert len(COMPOSE_FILES) > 10


# ---------------------------------------------------------------------------
# CRSComposeConfig.from_yaml_files
# ---------------------------------------------------------------------------


def test_from_yaml_files_merges_and_validates(tmp_path):
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(
        tmp_path,
        "over.yaml",
        """\
oss_crs_infra:
  cpuset: "0-1"
crs-libfuzzer:
  memory: "4G"
  additional_env:
    B: changed
    C: "3"
""",
    )
    config = CRSComposeConfig.from_yaml_files([base, over])
    assert config.oss_crs_infra.cpuset == "0-1"
    assert config.oss_crs_infra.memory == "16G"
    entry = config.crs_entries["crs-libfuzzer"]
    assert entry.cpuset == "4-7"
    assert entry.memory == "4G"
    assert entry.additional_env == {"A": "1", "B": "changed", "C": "3"}


def test_single_file_list_matches_from_yaml_file(tmp_path):
    base = _write(tmp_path, "base.yaml", BASE)
    assert CRSComposeConfig.from_yaml_files([base]) == CRSComposeConfig.from_yaml_file(
        base
    )


def test_override_can_add_and_remove_crs_entries(tmp_path):
    base = _write(tmp_path, "base.yaml", BASE)
    src = tmp_path / "my-crs"
    src.mkdir()
    over = _write(
        tmp_path,
        "over.yaml",
        f"""\
crs-libfuzzer: !reset
my-crs:
  cpuset: "4-5"
  memory: "8G"
  source:
    local_path: {src}
""",
    )
    config = CRSComposeConfig.from_yaml_files([base, over])
    assert list(config.crs_entries) == ["my-crs"]


def test_override_can_switch_source_to_local_path(tmp_path):
    base = _write(
        tmp_path,
        "base.yaml",
        BASE
        + """\
  source:
    url: https://github.com/example/crs.git
    ref: main
""",
    )
    over = _write(
        tmp_path,
        "over.yaml",
        f"crs-libfuzzer:\n  source:\n    local_path: {tmp_path}\n",
    )
    source = (
        CRSComposeConfig.from_yaml_files([base, over])
        .crs_entries["crs-libfuzzer"]
        .source
    )
    assert source is not None
    assert source.local_path == str(tmp_path)
    assert source.url is None and source.ref is None


def test_override_can_remove_llm_config(tmp_path):
    base = _write(
        tmp_path,
        "base.yaml",
        BASE + "llm_config:\n  litellm:\n    mode: internal\n",
    )
    over = _write(tmp_path, "over.yaml", "llm_config: !reset\n")
    assert CRSComposeConfig.from_yaml_files([base, over]).llm_config is None


def test_switching_litellm_mode_needs_override_tag(tmp_path):
    base = _write(
        tmp_path,
        "base.yaml",
        BASE + "llm_config:\n  litellm:\n    mode: internal\n    internal: {}\n",
    )
    merged_badly = _write(
        tmp_path,
        "bad.yaml",
        "llm_config:\n  litellm:\n    mode: external\n"
        "    external: {url: http://x, key: k}\n",
    )
    with pytest.raises(ValueError, match="internal cannot be set"):
        CRSComposeConfig.from_yaml_files([base, merged_badly])

    with_override = _write(
        tmp_path,
        "good.yaml",
        "llm_config:\n  litellm: !override\n    mode: external\n"
        "    external: {url: http://x, key: k}\n",
    )
    config = CRSComposeConfig.from_yaml_files([base, with_override])
    assert config.llm_config is not None
    assert config.llm_config.litellm.mode.value == "external"


def test_invalid_merged_result_is_rejected(tmp_path):
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(tmp_path, "over.yaml", "crs-libfuzzer:\n  memory: lots\n")
    with pytest.raises(ValueError):
        CRSComposeConfig.from_yaml_files([base, over])


def test_override_file_alone_need_not_be_valid(tmp_path):
    """An override only has to make sense once merged."""
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(tmp_path, "over.yaml", "crs-libfuzzer:\n  cpuset: '6'\n")
    with pytest.raises(ValueError):
        CRSComposeConfig.from_yaml_file(over)
    CRSComposeConfig.from_yaml_files([base, over])


def test_resource_only_override_keeps_work_dir(tmp_path):
    """cpuset/memory/llm_budget/env are excluded from the hash, so builds are reused."""
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(
        tmp_path,
        "over.yaml",
        """\
oss_crs_infra: {cpuset: "0", memory: 2G, llm_budget: 5}
crs-libfuzzer:
  cpuset: "1"
  memory: 2G
  additional_env: {DEBUG: "1"}
""",
    )
    assert (
        CRSComposeConfig.from_yaml_files([base, over]).md5_hash()
        == CRSComposeConfig.from_yaml_file(base).md5_hash()
    )


def test_source_override_changes_work_dir(tmp_path):
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(
        tmp_path,
        "over.yaml",
        f"crs-libfuzzer:\n  source:\n    local_path: {tmp_path}\n",
    )
    assert (
        CRSComposeConfig.from_yaml_files([base, over]).md5_hash()
        != CRSComposeConfig.from_yaml_file(base).md5_hash()
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cli(monkeypatch, *argv):
    from oss_crs.src.cli import crs_compose as cli_mod

    monkeypatch.setattr(sys, "argv", ["oss-crs", *map(str, argv)])
    return cli_mod.cli()


def test_config_prints_merged_yaml(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(tmp_path, "over.yaml", "crs-libfuzzer:\n  memory: 4G\n")
    assert _cli(monkeypatch, "config", "--compose-file", base, "--compose-file", over)
    out = yaml.safe_load(capsys.readouterr().out)
    assert out["crs-libfuzzer"]["memory"] == "4G"
    assert out["crs-libfuzzer"]["cpuset"] == "4-7"
    assert "source" not in out["crs-libfuzzer"]


def test_config_resolved_fills_registry_source(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    assert _cli(monkeypatch, "config", "--compose-file", base, "--resolved")
    out = yaml.safe_load(capsys.readouterr().out)
    assert "url" in out["crs-libfuzzer"]["source"]


def test_config_json(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    assert _cli(monkeypatch, "config", "--compose-file", base, "--format", "json")
    assert json.loads(capsys.readouterr().out)["run_env"] == "local"


def test_config_hash(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    assert _cli(monkeypatch, "config", "--compose-file", base, "--hash")
    assert (
        capsys.readouterr().out.strip()
        == CRSComposeConfig.from_yaml_file(base).md5_hash()
    )


def test_config_reports_invalid_merge(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(tmp_path, "over.yaml", "crs-libfuzzer:\n  memory: lots\n")
    assert not _cli(
        monkeypatch, "config", "--compose-file", base, "--compose-file", over
    )
    err = capsys.readouterr().err
    assert "invalid compose configuration" in err
    assert "with overrides: " in err and "over.yaml" in err


def test_config_reports_missing_file(tmp_path, monkeypatch, capsys):
    assert not _cli(monkeypatch, "config", "--compose-file", tmp_path / "nope.yaml")
    assert "compose file not found" in capsys.readouterr().err


def test_config_relative_paths_resolved(tmp_path, monkeypatch, capsys):
    _write(tmp_path, "base.yaml", BASE)
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, "config", "--compose-file", "base.yaml")


@pytest.mark.parametrize(
    ("command", "extra"),
    [
        ("prepare", []),
        ("build-target", ["--fuzz-proj-path", "."]),
        ("run", ["--fuzz-proj-path", ".", "--target-harness", "h"]),
        ("artifacts", ["--fuzz-proj-path", ".", "--target-harness", "h"]),
        ("export", ["--out", "bundle"]),
    ],
)
def test_commands_accept_repeated_compose_file(tmp_path, monkeypatch, command, extra):
    from oss_crs.src.cli import crs_compose as cli_mod

    base = _write(tmp_path, "base.yaml", BASE)
    over = _write(tmp_path, "over.yaml", "crs-libfuzzer:\n  memory: 4G\n")
    seen = {}

    class Stop(Exception):
        pass

    def fake_from_yaml_file(compose_file, work_dir, **kwargs):
        seen["files"] = compose_file
        raise Stop

    monkeypatch.setattr(
        cli_mod.CRSCompose, "from_yaml_file", staticmethod(fake_from_yaml_file)
    )
    with pytest.raises(Stop):
        _cli(
            monkeypatch,
            command,
            "--compose-file",
            base,
            "--compose-file",
            over,
            *extra,
        )
    assert seen["files"] == [base.resolve(), over.resolve()]


def test_run_reports_missing_override(tmp_path, monkeypatch, capsys):
    base = _write(tmp_path, "base.yaml", BASE)
    assert not _cli(
        monkeypatch,
        "prepare",
        "--compose-file",
        base,
        "--compose-file",
        tmp_path / "missing.yaml",
    )
    assert "compose file not found" in capsys.readouterr().err


def test_clean_accepts_repeated_compose_file():
    import argparse

    from oss_crs.src.cli import crs_compose as cli_mod
    from oss_crs.src.cli.clean import add_clean_command

    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command")
    add_clean_command(subs, cli_mod.add_common_arguments, cli_mod.add_target_arguments)
    parsed = parser.parse_args(
        ["clean", "run", "--compose-file", "a.yaml", "--compose-file", "b.yaml"]
    )
    assert parsed.compose_file == [Path("a.yaml"), Path("b.yaml")]


def test_render_yaml_keeps_key_order():
    assert compose_config.render({"b": 1, "a": 2}, "yaml") == "b: 1\na: 2\n"
