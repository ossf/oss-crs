# SPDX-License-Identifier: MIT
"""``oss-crs completion``: shell completion scripts generated from the parser.

The scripts are built from the live argparse tree, so new commands and flags
are picked up without editing them. bash and zsh share one script (zsh loads
it through ``bashcompinit``); fish gets native ``complete`` rules.
"""

from __future__ import annotations

import argparse
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

PROG = "oss-crs"
EXAMPLES_DIR = Path(__file__).resolve().parents[3] / "example"

FLAG = "flag"  # takes no value
FILE = "file"
DIR = "dir"
VALUE = "value"  # free-form value; nothing to complete


@dataclass
class Option:
    flags: list[str]
    kind: str
    help: str = ""
    choices: list[str] = field(default_factory=list)


@dataclass
class Command:
    """One parser in the tree; ``path`` is e.g. ``()``, ``("clean", "run")``."""

    path: tuple[str, ...]
    help: str = ""
    options: list[Option] = field(default_factory=list)
    subcommands: dict[str, "Command"] = field(default_factory=dict)
    positional_choices: list[str] = field(default_factory=list)

    def walk(self):
        yield self
        for sub in self.subcommands.values():
            yield from sub.walk()


def example_names(examples_dir: Path = EXAMPLES_DIR) -> list[str]:
    if not examples_dir.is_dir():
        return []
    return sorted(
        d.name for d in examples_dir.iterdir() if (d / "compose.yaml").is_file()
    )


def _value_hints() -> dict[tuple[tuple[str, ...], str], list[str]]:
    """Completions for free-text options whose values are known up front."""
    return {(("gen-compose",), "--example"): example_names()}


def _option_kind(action: argparse.Action) -> str:
    if action.nargs == 0:
        return FLAG
    if action.type is Path:
        long_flags = [f for f in action.option_strings if f.startswith("--")]
        name = long_flags[0] if long_flags else action.option_strings[0]
        return DIR if name.endswith(("-dir", "-path")) else FILE
    return VALUE


def _clean_help(text: Optional[str]) -> str:
    if not text or text == argparse.SUPPRESS:
        return ""
    return re.sub(r"\s+", " ", text % {"default": "", "prog": PROG}).strip()


def build_tree(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = (), help_text: str = ""
) -> Command:
    command = Command(path=path, help=help_text)
    hints = _value_hints()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {a.dest: a.help for a in action._choices_actions}
            for name, sub in action.choices.items():
                command.subcommands[name] = build_tree(
                    sub, path + (name,), _clean_help(helps.get(name))
                )
        elif action.option_strings:
            if isinstance(action, argparse._HelpAction):
                kind = FLAG
            else:
                kind = _option_kind(action)
            choices = [str(c) for c in action.choices or []]
            for flag in action.option_strings:
                choices = choices or hints.get((path, flag), [])
            if choices:
                kind = VALUE
            command.options.append(
                Option(
                    flags=list(action.option_strings),
                    kind=kind,
                    help=_clean_help(action.help),
                    choices=choices,
                )
            )
        elif action.choices:
            command.positional_choices.extend(str(c) for c in action.choices)
    return command


# ---------------------------------------------------------------------------
# bash / zsh
# ---------------------------------------------------------------------------


def _case_label(path: tuple[str, ...]) -> str:
    return shlex.quote(" ".join(path))


def _words(values) -> str:
    return shlex.quote(" ".join(values))


def bash_script(tree: Command) -> str:
    """bash completion; avoids bash 4 features so macOS's bash 3.2 works."""
    subs, opts, kinds, values = [], [], [], []
    for cmd in tree.walk():
        label = _case_label(cmd.path)
        words = list(cmd.subcommands) + cmd.positional_choices
        if words:
            subs.append(f"    {label}) echo {_words(words)} ;;")
        flags = [f for o in cmd.options for f in o.flags]
        if flags:
            opts.append(f"    {label}) echo {_words(flags)} ;;")
        for option in cmd.options:
            for flag in option.flags:
                key = shlex.quote(f"{' '.join(cmd.path)}|{flag}")
                kinds.append(f"    {key}) echo {option.kind} ;;")
                if option.choices:
                    values.append(f"    {key}) echo {_words(option.choices)} ;;")

    def fn(name: str, var: str, arms: list[str]) -> str:
        body = "\n".join(arms)
        return f'{name}() {{\n  case "${var}" in\n{body}\n  esac\n}}\n'

    return f"""# bash completion for {PROG}. Generated by `{PROG} completion bash`;
# regenerate it after upgrading {PROG}.

{fn("_oss_crs_subcommands", "1", subs)}
{fn("_oss_crs_options", "1", opts)}
{fn("_oss_crs_option_kind", "1", kinds)}
{fn("_oss_crs_option_values", "1", values)}
_oss_crs_complete() {{
  local cur prev path i word kind cand
  cur="${{COMP_WORDS[COMP_CWORD]}}"
  prev=""
  if [ "$COMP_CWORD" -gt 0 ]; then
    prev="${{COMP_WORDS[COMP_CWORD-1]}}"
  fi
  # "--flag=value": bash splits on "=", so the option is two words back.
  if [ "$prev" = "=" ] && [ "$COMP_CWORD" -gt 1 ]; then
    prev="${{COMP_WORDS[COMP_CWORD-2]}}"
  elif [ "$cur" = "=" ]; then
    cur=""
  fi

  # Find the (sub)command being completed, skipping option values.
  path=""
  i=1
  while [ "$i" -lt "$COMP_CWORD" ]; do
    word="${{COMP_WORDS[i]}}"
    case "$word" in
      -*)
        kind="$(_oss_crs_option_kind "$path|$word")"
        if [ -n "$kind" ] && [ "$kind" != "{FLAG}" ] \\
          && [ "${{COMP_WORDS[i+1]}}" != "=" ]; then
          i=$((i + 1))
        fi
        ;;
      =) i=$((i + 1)) ;;
      *)
        if [ -z "$path" ]; then cand="$word"; else cand="$path $word"; fi
        case " $(_oss_crs_subcommands "$path") " in
          *" $word "*)
            if [ -n "$(_oss_crs_subcommands "$cand")$(_oss_crs_options "$cand")" ]; then
              path="$cand"
            fi
            ;;
        esac
        ;;
    esac
    i=$((i + 1))
  done

  case "$prev" in
    -*)
      kind="$(_oss_crs_option_kind "$path|$prev")"
      case "$kind" in
        {FILE})
          COMPREPLY=($(compgen -f -- "$cur"))
          return 0
          ;;
        {DIR})
          COMPREPLY=($(compgen -d -- "$cur"))
          return 0
          ;;
        {VALUE})
          COMPREPLY=($(compgen -W "$(_oss_crs_option_values "$path|$prev")" -- "$cur"))
          return 0
          ;;
      esac
      ;;
  esac

  if [ "${{cur#-}}" != "$cur" ]; then
    COMPREPLY=($(compgen -W "$(_oss_crs_options "$path")" -- "$cur"))
  else
    COMPREPLY=($(compgen -W "$(_oss_crs_subcommands "$path")" -- "$cur"))
  fi
  return 0
}}

complete -o filenames -F _oss_crs_complete {PROG}
"""


def zsh_script(tree: Command) -> str:
    return (
        f"#compdef {PROG}\n"
        f"# zsh completion for {PROG}. Generated by `{PROG} completion zsh`.\n"
        "autoload -U +X bashcompinit && bashcompinit\n\n" + bash_script(tree)
    )


# ---------------------------------------------------------------------------
# fish
# ---------------------------------------------------------------------------


def _fish_quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fish_script(tree: Command) -> str:
    all_subcommands = " ".join(
        sorted({name for cmd in tree.walk() for name in cmd.subcommands})
    )
    lines = [
        f"# fish completion for {PROG}. Generated by `{PROG} completion fish`.",
        f"complete -c {PROG} -f",
        "",
        "function __oss_crs_path_is",
        "    # True when the subcommands typed so far are exactly $argv.",
        "    set -l words",
        "    for t in (commandline -opc)[2..-1]",
        "        if not string match -q -- '-*' $t",
        "            set -a words $t",
        "        end",
        "    end",
        "    set -l n (count $argv)",
        "    if test (count $words) -lt $n",
        "        return 1",
        "    end",
        "    for i in (seq $n)",
        "        if test $words[$i] != $argv[$i]",
        "            return 1",
        "        end",
        "    end",
        "    set -l next (math $n + 1)",
        "    if test (count $words) -ge $next",
        f"        contains -- $words[$next] {all_subcommands}",
        "        and return 1",
        "    end",
        "    return 0",
        "end",
        "",
    ]

    for cmd in tree.walk():
        cond = (
            "__oss_crs_path_is " + " ".join(cmd.path)
            if cmd.path
            else ("__oss_crs_path_is")
        )
        cond = _fish_quote(cond.strip())
        for name, sub in cmd.subcommands.items():
            desc = f" -d {_fish_quote(sub.help)}" if sub.help else ""
            lines.append(f"complete -c {PROG} -n {cond} -a {name}{desc}")
        if cmd.positional_choices:
            lines.append(
                f"complete -c {PROG} -n {cond} -a "
                f"{_fish_quote(' '.join(cmd.positional_choices))}"
            )
        for option in cmd.options:
            parts = [f"complete -c {PROG} -n {cond}"]
            for flag in option.flags:
                if flag.startswith("--"):
                    parts.append(f"-l {flag[2:]}")
                elif len(flag) == 2:
                    parts.append(f"-s {flag[1]}")
                else:
                    parts.append(f"-o {flag[1:]}")
            if option.kind == FILE:
                parts.append("-r -F")
            elif option.kind == DIR:
                parts.append("-r -a '(__fish_complete_directories)'")
            elif option.kind == VALUE:
                parts.append("-r")
                if option.choices:
                    parts.append(f"-a {_fish_quote(' '.join(option.choices))}")
            if option.help:
                parts.append(f"-d {_fish_quote(option.help)}")
            lines.append(" ".join(parts))
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

SHELLS = {"bash": bash_script, "zsh": zsh_script, "fish": fish_script}


def add_completion_command(subparsers) -> None:
    parser = subparsers.add_parser(
        "completion",
        help="Print a shell completion script (bash, zsh or fish)",
    )
    parser.add_argument("shell", choices=sorted(SHELLS), help="Target shell")


def handle_completion(args, parser: argparse.ArgumentParser) -> bool:
    print(SHELLS[args.shell](build_tree(parser)), end="")
    return True
