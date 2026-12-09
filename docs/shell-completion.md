# Shell Completion

`oss-crs completion <shell>` prints a completion script for **bash**, **zsh** or
**fish**. With it loaded, `<Tab>` completes:

- subcommands, including nested ones (`oss-crs clean <Tab>`, `oss-crs web-ui <Tab>`)
- the options of the current subcommand (`oss-crs run --<Tab>`)
- file names after options that take a file (`--compose-file`, `--diff`, `--pov`, ...)
- directory names after options that take a directory (`--fuzz-proj-path`, `--work-dir`, ...)
- example names after `oss-crs gen-compose --example`
- the shell name after `oss-crs completion`

The script is generated from the CLI's own argument parser, so it always matches
the installed version. Regenerate it after upgrading OSS-CRS to pick up new
commands and options.

## Requirements

The script completes the `oss-crs` command, so `oss-crs` must be on your `PATH`:
either activate the project's virtual environment (`source .venv/bin/activate`)
or install the CLI with `uv tool install .`. Completion does not apply to
`uv run oss-crs ...`, because the shell is completing `uv` there, not `oss-crs`.

## Installing

Write the script to a file once rather than running `oss-crs completion` every
time a shell starts; that keeps shell startup fast.

### bash

Requires the `bash-completion` package (on macOS: `brew install bash-completion@2`).
The script works with bash 3.2, which macOS ships, as well as newer versions.

```bash
mkdir -p ~/.local/share/bash-completion/completions
oss-crs completion bash > ~/.local/share/bash-completion/completions/oss-crs
```

Without `bash-completion`, source the file from `~/.bashrc` instead:

```bash
oss-crs completion bash > ~/.oss-crs-completion.bash
echo 'source ~/.oss-crs-completion.bash' >> ~/.bashrc
```

### zsh

The zsh script uses zsh's `bashcompinit` layer and starts with `#compdef oss-crs`,
so it can be dropped into any directory on `fpath`:

```zsh
mkdir -p ~/.zsh/completions
oss-crs completion zsh > ~/.zsh/completions/_oss-crs
```

Then, in `~/.zshrc`, before `compinit` runs:

```zsh
fpath=(~/.zsh/completions $fpath)
autoload -U compinit && compinit
```

If you use a framework such as Oh My Zsh, put the file in its custom completions
directory instead. Run `rm -f ~/.zcompdump; compinit` if the new file is not picked up.

### fish

```fish
oss-crs completion fish > ~/.config/fish/completions/oss-crs.fish
```

fish loads it automatically in new shells.

## Trying it without installing

```bash
source <(oss-crs completion bash)   # bash
source <(oss-crs completion zsh)    # zsh
oss-crs completion fish | source    # fish
```

## Limitations

- Completion is static: it knows the commands, options and example names, but
  not values that depend on your setup, such as harness names or run IDs.
- In fish, option values count as words when working out the subcommand, so
  `oss-crs clean --compose-file run <Tab>` is read as `clean run`. Put the
  subcommand first (`oss-crs clean run --compose-file ...`) to avoid this.
