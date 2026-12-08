# SPDX-License-Identifier: MIT
"""Tests for CRS registry validation and registry source resolution."""

import shutil
import subprocess
from pathlib import Path

import pytest

from oss_crs.src import registry_check as rc
from oss_crs.src.config.crs_compose import (
    REPO_ROOT,
    resolve_registry_local_path,
    resolve_source_from_registry,
)
from oss_crs.src.registry_check import (
    check_entry_online,
    check_registry,
    check_registry_online,
    main,
)

FIXTURE_CRS = REPO_ROOT / "oss_crs" / "tests" / "integration" / "fixtures"
LITE = "builder-sidecar-lite"

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _entry(
    name: str = "my-crs",
    types: str = "  - bug-finding\n",
    source: str = "  url: https://example.com/crs.git\n  ref: main\n",
    extra: str = "",
) -> str:
    return f"name: {name}\ntype:\n{types}source:\n{source}{extra}"


def _registry(tmp_path: Path, files: dict[str, str]) -> Path:
    registry = tmp_path / "registry"
    registry.mkdir(parents=True)
    for file_name, content in files.items():
        (registry / file_name).write_text(content)
    return registry


def _messages(registry: Path) -> list[str]:
    return [p.message for p in check_registry(registry, registry.parent)]


# ---------------------------------------------------------------------------
# The real registry
# ---------------------------------------------------------------------------


def test_repository_registry_passes_offline_checks():
    problems = check_registry()
    assert problems == [], "\n".join(str(p) for p in problems)


# ---------------------------------------------------------------------------
# Offline rules
# ---------------------------------------------------------------------------


def test_valid_url_entry(tmp_path):
    assert _messages(_registry(tmp_path, {"my-crs.yaml": _entry()})) == []


def test_description_is_optional_but_must_be_a_string(tmp_path):
    ok = _entry(extra='description: "A CRS"\n')
    bad = _entry(extra="description: [1]\n")
    assert _messages(_registry(tmp_path / "a", {"my-crs.yaml": ok})) == []
    assert _messages(_registry(tmp_path / "b", {"my-crs.yaml": bad})) == [
        "'description' must be a string"
    ]


def test_name_must_match_file_name(tmp_path):
    messages = _messages(_registry(tmp_path, {"my-crs.yaml": _entry(name="other")}))
    assert "'name' is 'other' but the file is my-crs.yaml" in messages[0]


def test_missing_name(tmp_path):
    content = "type:\n  - bug-finding\nsource:\n  url: u\n  ref: main\n"
    assert "'name' is required" in _messages(
        _registry(tmp_path, {"my-crs.yaml": content})
    )


def test_duplicate_names_across_files(tmp_path):
    registry = _registry(
        tmp_path,
        {"a.yaml": _entry(name="a"), "b.yaml": _entry(name="a")},
    )
    messages = _messages(registry)
    assert "name 'a' is used by more than one entry: a.yaml, b.yaml" in messages


def test_unknown_keys(tmp_path):
    content = _entry(extra="sourcee: oops\n")
    messages = _messages(_registry(tmp_path, {"my-crs.yaml": content}))
    assert messages[0].startswith("unknown key(s) sourcee")


@pytest.mark.parametrize(
    ("types", "expected"),
    [
        ("  - bug-findin\n", "unknown type(s) ['bug-findin']"),
        ("  - bug-finding\n  - bug-finding\n", "lists a type more than once"),
        ("  []\n", "'type' must be a non-empty list"),
    ],
)
def test_type_rules(tmp_path, types, expected):
    content = _entry(types=types).replace("type:\n  []", "type: []")
    messages = _messages(_registry(tmp_path, {"my-crs.yaml": content}))
    assert any(expected in m for m in messages), messages


def test_type_string_instead_of_list(tmp_path):
    content = "name: my-crs\ntype: bug-finding\nsource:\n  url: u\n  ref: main\n"
    assert "'type' must be a non-empty list" in _messages(
        _registry(tmp_path, {"my-crs.yaml": content})
    )


def test_source_rules(tmp_path):
    no_ref = _entry(source="  url: https://example.com/crs.git\n")
    missing = "name: my-crs\ntype:\n  - bug-finding\n"
    assert _messages(_registry(tmp_path / "a", {"my-crs.yaml": no_ref})) == [
        "source: 'ref' is required when 'url' is provided"
    ]
    assert _messages(_registry(tmp_path / "b", {"my-crs.yaml": missing})) == [
        "'source' is required and must be a mapping"
    ]


def test_invalid_file_name(tmp_path):
    content = _entry(name="my crs")
    messages = _messages(_registry(tmp_path, {"my crs.yaml": content}))
    assert any("not a valid CRS entry name" in m for m in messages)


def test_unparsable_and_non_mapping_files(tmp_path):
    registry = _registry(
        tmp_path, {"broken.yaml": "name: [unclosed\n", "list.yaml": "- a\n"}
    )
    messages = _messages(registry)
    assert any(m.startswith("could not be parsed") for m in messages)
    assert "must be a YAML mapping" in messages


def test_yml_extension_is_flagged(tmp_path):
    messages = _messages(_registry(tmp_path, {"my-crs.yml": _entry()}))
    assert any("use the .yaml extension" in m for m in messages)


def _local_registry(tmp_path: Path, local_path: str, types="  - bug-fixing\n"):
    """A repo root with a CRS fixture copied to crs/ and a registry entry."""
    shutil.copytree(FIXTURE_CRS / LITE, tmp_path / "crs")
    source = f"  local_path: {local_path}\n"
    return _registry(tmp_path, {"my-crs.yaml": _entry(types=types, source=source)})


def test_local_path_entry_is_checked_against_its_crs_yaml(tmp_path):
    assert _messages(_local_registry(tmp_path, "crs")) == []
    mismatch = _local_registry(tmp_path / "m", "crs", types="  - bug-finding\n")
    assert _messages(mismatch) == [
        "type ['bug-finding'] does not match oss-crs/crs.yaml type ['bug-fixing']"
    ]


def test_local_path_must_exist_and_be_relative(tmp_path):
    missing = _messages(_local_registry(tmp_path / "a", "nope"))
    assert missing[0].startswith("source.local_path does not exist")
    absolute = _messages(_local_registry(tmp_path / "b", str(tmp_path / "b" / "crs")))
    assert absolute == [
        "source.local_path must be relative to the repository root, "
        "not an absolute path"
    ]


def test_invalid_local_crs_yaml(tmp_path):
    registry = _local_registry(tmp_path, "crs")
    (tmp_path / "crs" / "oss-crs" / "crs.yaml").write_text("name: x\n")
    messages = _messages(registry)
    assert messages and all("oss-crs/crs.yaml is invalid" in m for m in messages)


# ---------------------------------------------------------------------------
# Registry source resolution
# ---------------------------------------------------------------------------


def test_registry_local_path_resolves_from_repo_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = resolve_source_from_registry(LITE)
    assert source.local_path == str(FIXTURE_CRS / LITE)
    assert (Path(source.local_path) / "oss-crs" / "crs.yaml").is_file()


def test_resolve_registry_local_path_keeps_absolute_paths(tmp_path):
    assert resolve_registry_local_path(str(tmp_path)) == tmp_path
    assert resolve_registry_local_path("a/b", tmp_path) == tmp_path / "a" / "b"


def test_url_entries_are_returned_unchanged():
    source = resolve_source_from_registry("crs-libfuzzer")
    assert source.url and source.ref and source.local_path is None


# ---------------------------------------------------------------------------
# Online checks (against local git repositories, no network)
# ---------------------------------------------------------------------------


def _git(*args, cwd=None):
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOME": str(cwd or Path.cwd()),
            "PATH": __import__("os").environ["PATH"],
        },
    )


@pytest.fixture
def crs_repo(tmp_path) -> str:
    """A git repo with a valid bug-fixing CRS on main and tag v1."""
    repo = tmp_path / "remote"
    shutil.copytree(FIXTURE_CRS / LITE, repo)
    _git("init", "-q", "-b", "main", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "init", cwd=repo)
    _git("tag", "v1", cwd=repo)
    _git("config", "uploadpack.allowFilter", "true", cwd=repo)
    return repo.as_uri()


def _online(tmp_path, url: str, ref: str, types="  - bug-fixing\n") -> list[str]:
    source = f"  url: {url}\n  ref: {ref}\n"
    registry = _registry(
        tmp_path / "reg", {"my-crs.yaml": _entry(types=types, source=source)}
    )
    return [p.message for p in check_registry_online(registry, None, tmp_path)]


@requires_git
@pytest.mark.parametrize("ref", ["main", "v1"])
def test_online_branch_and_tag_pass(tmp_path, crs_repo, ref):
    assert _online(tmp_path, crs_repo, ref) == []


@requires_git
def test_online_missing_ref(tmp_path, crs_repo):
    assert _online(tmp_path, crs_repo, "nope") == [
        f"ref 'nope' is not a branch or tag of {crs_repo}"
    ]


@requires_git
def test_online_ref_must_match_exactly(tmp_path, crs_repo):
    """ls-remote patterns match suffixes; 'ain' must not match 'main'."""
    assert "is not a branch or tag" in _online(tmp_path, crs_repo, "ain")[0]


@requires_git
def test_online_unreachable_repo(tmp_path):
    missing = (tmp_path / "missing").as_uri()
    assert _online(tmp_path, missing, "main")[0].startswith(f"cannot reach {missing}")


@requires_git
def test_online_type_mismatch(tmp_path, crs_repo):
    messages = _online(tmp_path, crs_repo, "main", types="  - bug-finding\n")
    assert messages == [
        f"{crs_repo}@main: type ['bug-finding'] does not match "
        "oss-crs/crs.yaml type ['bug-fixing']"
    ]


@requires_git
def test_online_missing_crs_yaml(tmp_path, crs_repo):
    repo = Path(crs_repo.removeprefix("file://"))
    _git("rm", "-q", "oss-crs/crs.yaml", cwd=repo)
    _git("commit", "-q", "-m", "drop", cwd=repo)
    assert _online(tmp_path, crs_repo, "main") == [
        f"{crs_repo}@main: oss-crs/crs.yaml not found"
    ]


def test_online_skips_local_path_entries(tmp_path):
    data = {"source": {"local_path": "crs"}}
    assert check_entry_online(tmp_path / "x.yaml", data, tmp_path) == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_main_exit_codes(tmp_path, capsys):
    good = _registry(tmp_path / "g", {"my-crs.yaml": _entry()})
    bad = _registry(tmp_path / "b", {"my-crs.yaml": _entry(name="x")})
    assert main(["--registry-dir", str(good)]) == 0
    assert "All 1 registry entries passed (offline checks)" in capsys.readouterr().out
    assert main(["--registry-dir", str(bad)]) == 1
    out = capsys.readouterr().out
    assert "error: registry/my-crs.yaml: 'name' is 'x'" in out
    assert "1 problem(s) in 1 registry entries (offline)" in out


def test_main_online_limited_to_given_files(tmp_path, monkeypatch):
    registry = _registry(
        tmp_path, {"a.yaml": _entry(name="a"), "b.yaml": _entry(name="b")}
    )
    seen = []

    def fake_online(path, data, work_dir):
        seen.append(path.name)
        return []

    monkeypatch.setattr(rc, "check_entry_online", fake_online)
    assert (
        main(["--registry-dir", str(registry), "--online", str(registry / "b.yaml")])
        == 0
    )
    assert seen == ["b.yaml"]

    seen.clear()
    assert main(["--registry-dir", str(registry), "--online", "README.md"]) == 0
    assert seen == []
