# SPDX-License-Identifier: MIT
"""Tests for ``oss-crs completion``."""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from oss_crs.src.cli import completion as comp
from oss_crs.src.cli.completion import (
    DIR,
    FILE,
    FLAG,
    VALUE,
    bash_script,
    build_tree,
    fish_script,
    zsh_script,
)
from oss_crs.src.cli.crs_compose import build_parser

BASH = shutil.which("bash")
ZSH = shutil.which("zsh")
FISH = shutil.which("fish")


@pytest.fixture(scope="module")
def tree():
    return build_tree(build_parser())


def _option(tree, path, flag):
    node = tree
    for name in path:
        node = node.subcommands[name]
    return next(o for o in node.options if flag in o.flags)


# ---------------------------------------------------------------------------
# Tree extracted from the parser
# ---------------------------------------------------------------------------


def test_tree_covers_every_command_and_option(tree):
    """Every parser and flag in the CLI shows up, so scripts cannot drift."""

    def expected(parser, path=()):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, sub in action.choices.items():
                    yield from expected(sub, path + (name,))
            for flag in action.option_strings:
                yield path, flag

    found = {
        (cmd.path, flag) for cmd in tree.walk() for o in cmd.options for flag in o.flags
    }
    assert set(expected(build_parser())) == found
    assert {"run", "clean", "web-ui", "completion"} <= set(tree.subcommands)
    assert set(tree.subcommands["clean"].subcommands) == {
        "prepare",
        "build-target",
        "run",
    }


@pytest.mark.parametrize(
    ("path", "flag", "kind"),
    [
        (("run",), "--compose-file", FILE),
        (("run",), "--fuzz-proj-path", DIR),
        (("run",), "--target-source-path", DIR),
        (("run",), "--work-dir", DIR),
        (("run",), "--early-exit", FLAG),
        (("run",), "--run-id", VALUE),
        (("run",), "--help", FLAG),
        (("archive",), "--out", VALUE),
        (("gen-compose",), "--example", VALUE),
    ],
)
def test_option_kinds(tree, path, flag, kind):
    assert _option(tree, path, flag).kind == kind


def test_example_names_are_offered(tree):
    option = _option(tree, ("gen-compose",), "--example")
    assert "crs-libfuzzer" in option.choices
    assert option.choices == comp.example_names()


def test_example_names_ignore_dirs_without_compose(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "compose.yaml").write_text("")
    (tmp_path / "b").mkdir()
    assert comp.example_names(tmp_path) == ["a"]
    assert comp.example_names(tmp_path / "missing") == []


def test_positional_choices(tree):
    assert tree.subcommands["completion"].positional_choices == ["bash", "fish", "zsh"]


def test_help_text_is_single_line(tree):
    for cmd in tree.walk():
        assert "\n" not in cmd.help
        for option in cmd.options:
            assert "\n" not in option.help


# ---------------------------------------------------------------------------
# bash (run in a real bash; macOS ships 3.2, so avoid bash 4 features)
# ---------------------------------------------------------------------------

HARNESS = r"""
source "$1"; shift
COMP_WORDS=(oss-crs "$@"); COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
_oss_crs_complete
printf '%s\n' "${COMPREPLY[@]}"
"""


@pytest.fixture
def workspace(tmp_path, tree):
    (tmp_path / "compose.yaml").write_text("")
    (tmp_path / "cfile.txt").write_text("")
    (tmp_path / "projdir").mkdir()
    script = tmp_path / "oss-crs.bash"
    script.write_text(bash_script(tree))
    harness = tmp_path / "harness.sh"
    harness.write_text(HARNESS)
    return tmp_path


def _bash(workspace, *words) -> list[str]:
    result = subprocess.run(
        [BASH, str(workspace / "harness.sh"), str(workspace / "oss-crs.bash"), *words],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    )
    return sorted(line for line in result.stdout.splitlines() if line)


@pytest.mark.skipif(BASH is None, reason="bash not installed")
@pytest.mark.parametrize(
    ("words", "expected"),
    [
        (["r"], ["run"]),
        (["", ""][:1], None),  # all top-level commands, checked below
        (["run", "--compose-f"], ["--compose-file"]),
        (["run", "--compose-file", "c"], ["cfile.txt", "compose.yaml"]),
        (["run", "--compose-file", "x.yaml", "--fuzz-proj-path", "p"], ["projdir"]),
        (["gen-compose", "--example", "crs-lib"], ["crs-libfuzzer"]),
        (["clean", ""], ["build-target", "prepare", "run"]),
        (["clean", "run", "--a"], ["--artifacts"]),
        (["web-ui", "s"], ["start", "status", "stop"]),
        (["run", "--compose-file", "=", "c"], ["cfile.txt", "compose.yaml"]),
        (["completion", ""], ["bash", "fish", "zsh"]),
        (["run", "--run-id", ""], []),
        # "run" is --compose-file's value here, not the `clean run` subcommand.
        (["clean", "--compose-file", "run", ""], ["build-target", "prepare", "run"]),
        (["run", "--early-exit", "--web"], ["--web-ui"]),
    ],
)
def test_bash_completions(workspace, words, expected, tree):
    got = _bash(workspace, *words)
    if expected is None:
        expected = sorted(tree.subcommands)
    assert got == expected


def test_bash_script_avoids_bash4_features(tree):
    script = bash_script(tree)
    for feature in ("mapfile", "readarray", "declare -A", "local -A", ",,}", "^^}"):
        assert feature not in script


@pytest.mark.skipif(BASH is None, reason="bash not installed")
def test_bash_script_parses(tmp_path, tree):
    script = tmp_path / "s.bash"
    script.write_text(bash_script(tree))
    subprocess.run([BASH, "-n", str(script)], check=True)


# ---------------------------------------------------------------------------
# zsh (bashcompinit) and fish
# ---------------------------------------------------------------------------

ZSH_HARNESS = r"""
autoload -U compinit && compinit -u -D
source "$1"; shift
setopt ksharrays
COMP_WORDS=(oss-crs "$@"); COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
_oss_crs_complete
print -rl -- "${COMPREPLY[@]}"
"""


@pytest.mark.skipif(ZSH is None, reason="zsh not installed")
def test_zsh_script_loads_and_completes(tmp_path, tree):
    """zsh's compgen emulation leaves prefix filtering to zsh itself."""
    script = tmp_path / "_oss-crs"
    script.write_text(zsh_script(tree))
    harness = tmp_path / "h.zsh"
    harness.write_text(ZSH_HARNESS)

    def run(*words):
        result = subprocess.run(
            [ZSH, "-f", str(harness), str(script), *words],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        )
        return set(result.stdout.split())

    assert run("clean", "") == {"build-target", "prepare", "run"}
    assert "--compose-file" in run("run", "--c")
    assert run("clean", "--compose-file", "run", "") == {
        "build-target",
        "prepare",
        "run",
    }
    assert zsh_script(tree).startswith("#compdef oss-crs\n")


def test_fish_script(tree):
    script = fish_script(tree)
    assert "complete -c oss-crs -n '__oss_crs_path_is' -a run" in script
    assert "-n '__oss_crs_path_is clean' -a run" in script
    assert "-n '__oss_crs_path_is run' -l compose-file -r -F" in script
    assert "-l fuzz-proj-path -r -a '(__fish_complete_directories)'" in script
    assert "-n '__oss_crs_path_is completion' -a 'bash fish zsh'" in script
    assert "-l example -r -a '42-directed" in script
    # Help text with quotes is escaped for fish.
    assert comp._fish_quote("it's") == "'it\\'s'"


@pytest.mark.skipif(FISH is None, reason="fish not installed")
def test_fish_script_parses(tmp_path, tree):
    script = tmp_path / "oss-crs.fish"
    script.write_text(fish_script(tree))
    subprocess.run([FISH, "--no-execute", str(script)], check=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_cli_prints_script(shell, monkeypatch, capsys):
    from oss_crs.src.cli import crs_compose as cli_mod

    monkeypatch.setattr(sys, "argv", ["oss-crs", "completion", shell])
    assert cli_mod.cli() is True
    out = capsys.readouterr().out
    assert "oss-crs" in out and "gen-compose" in out


def test_cli_rejects_unknown_shell(monkeypatch):
    from oss_crs.src.cli import crs_compose as cli_mod

    monkeypatch.setattr(sys, "argv", ["oss-crs", "completion", "tcsh"])
    with pytest.raises(SystemExit):
        cli_mod.cli()


def test_completion_does_not_need_a_compose_file(tmp_path, monkeypatch):
    """The command works from any directory, before anything is set up."""
    monkeypatch.chdir(tmp_path)
    assert Path.cwd() == tmp_path
    args = argparse.Namespace(shell="bash")
    assert comp.handle_completion(args, build_parser()) is True
