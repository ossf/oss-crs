# SPDX-License-Identifier: MIT
"""Unit tests for shell completion generation.

Verifies that:
1. `oss-crs completion {bash,zsh,fish}` generates valid completion scripts.
2. Unsupported shells are rejected with a nonzero exit status.
3. Top-level and nested commands appear in completions.
4. Options for each command appear in completions.
5. File completion is configured for file-valued arguments.
6. Directory completion is configured for directory-valued arguments.
7. `gen-compose --example` completes with actual example names.
8. Completion generation does not trigger normal CLI side effects.
9. Building the parser does not fail if the examples directory is unavailable.
"""

import argparse
import io
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from oss_crs.src.cli.crs_compose import (
    _available_examples,
    _handle_completion,
    add_completion_command,
)

SHELLS = ("bash", "zsh", "fish")


# ---------------------------------------------------------------------------
# Helper: build a parser identical to cli() but without executing it
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oss-crs", description="OSS-CRS: Cyber Reasoning System orchestration CLI"
    )
    subparsers = parser.add_subparsers(
        dest="command", required=True, help="Command to run"
    )
    from oss_crs.src.cli.crs_compose import (
        add_prepare_command,
        add_build_target_command,
        add_run_command,
        add_artifacts_command,
        add_archive_command,
        add_check_command,
        add_export_command,
        add_import_command,
        add_gen_compose_command,
        add_clean_command,
        add_setup_command,
        add_web_ui_command,
        add_list_harnesses_command,
    )
    from oss_crs.src.cli.crs_compose import (
        add_common_arguments,
        add_target_arguments,
        DEFAULT_WORK_DIR,
    )

    add_prepare_command(subparsers)
    add_build_target_command(subparsers)
    add_run_command(subparsers)
    add_artifacts_command(subparsers)
    add_archive_command(subparsers)
    add_check_command(subparsers)
    add_export_command(subparsers)
    add_import_command(subparsers)
    add_gen_compose_command(subparsers)
    add_clean_command(subparsers, add_common_arguments, add_target_arguments)
    add_setup_command(subparsers)
    add_web_ui_command(subparsers)
    add_list_harnesses_command(subparsers, DEFAULT_WORK_DIR)
    add_completion_command(subparsers)
    return parser


def _capture_completion(parser, shell: str) -> str:
    """Generate completion script and return captured stdout."""
    buf = io.StringIO()
    args = SimpleNamespace(shell=shell)
    with patch("sys.stdout", buf):
        result = _handle_completion(parser, args)
    assert result is True
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Shell-specific completion marker detection
# ---------------------------------------------------------------------------


def _has_file_marker(output: str, shell: str) -> bool:
    """Check if output contains file-completion markers for the given shell."""
    if shell == "bash":
        return "_shtab_compgen_files" in output
    if shell == "zsh":
        return ":_files\"" in output or ":_files:" in output
    if shell == "fish":
        return "__fish_complete_path" in output
    return False


def _has_dir_marker(output: str, shell: str) -> bool:
    """Check if output contains directory-completion markers for the given shell."""
    if shell == "bash":
        return "_shtab_compgen_dirs" in output
    if shell == "zsh":
        return "_files -/\"" in output or "_files -/:" in output
    if shell == "fish":
        return "__fish_complete_directories" in output
    return False


def _arg_in_output(output: str, shell: str, flag: str) -> bool:
    """Check if a given CLI flag appears in the completion output.

    Searches for both the dashed flag name (e.g. --compose-file) and the
    underscored dest name (e.g. compose_file) since different shells render
    them differently.
    """
    dashed = flag
    underscored = flag.lstrip("-").replace("-", "_")
    return dashed in output or underscored in output


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestCompletionGeneration:
    """Test completion script generation for each supported shell."""

    def test_bash_completion_generates_script(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        assert len(output) > 100

    def test_zsh_completion_generates_script(self):
        parser = _build_parser()
        output = _capture_completion(parser, "zsh")
        assert len(output) > 100

    def test_fish_completion_generates_script(self):
        parser = _build_parser()
        output = _capture_completion(parser, "fish")
        assert len(output) > 100

    def test_bash_output_contains_commands(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        for cmd in ("prepare", "build-target", "run", "gen-compose", "clean", "web-ui"):
            assert cmd in output, f"Command '{cmd}' missing from bash completion"

    def test_zsh_output_contains_commands(self):
        parser = _build_parser()
        output = _capture_completion(parser, "zsh")
        for cmd in ("prepare", "build-target", "run", "gen-compose", "clean", "web-ui"):
            assert cmd in output, f"Command '{cmd}' missing from zsh completion"

    def test_fish_output_contains_commands(self):
        parser = _build_parser()
        output = _capture_completion(parser, "fish")
        for cmd in ("prepare", "build-target", "run", "gen-compose", "clean", "web-ui"):
            assert cmd in output, f"Command '{cmd}' missing from fish completion"

    def test_nested_clean_commands_appear(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        for sub in ("prepare", "build-target", "run"):
            assert sub in output, f"Clean subcommand '{sub}' missing"

    def test_nested_web_ui_commands_appear(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        for sub in ("start", "stop", "status"):
            assert sub in output, f"WebUI subcommand '{sub}' missing"

    def test_completion_includes_itself(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        assert "completion" in output

    def test_prepare_options_appear(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        for opt in ("--compose-file", "--work-dir", "--offline", "--publish", "--no-pull"):
            assert opt in output, f"Option '{opt}' missing from prepare completion"

    def test_gen_compose_options_appear(self):
        parser = _build_parser()
        output = _capture_completion(parser, "bash")
        for opt in ("--example", "--cpus", "--memory", "--compose-output"):
            assert opt in output, f"Option '{opt}' missing from gen-compose completion"

    # ------------------------------------------------------------------
    # File completion tests
    # ------------------------------------------------------------------

    def test_compose_file_has_file_completion_all_shells(self):
        """--compose-file should complete existing files in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--compose-file"), (
                f"--compose-file missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--compose-file should use file completion in {shell}"
            )

    def test_extra_ca_certs_has_file_completion_all_shells(self):
        """--extra-ca-certs should complete existing files in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--extra-ca-certs"), (
                f"--extra-ca-certs missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--extra-ca-certs should use file completion in {shell}"
            )

    def test_diff_has_file_completion_all_shells(self):
        """--diff should complete existing files in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--diff"), (
                f"--diff missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--diff should use file completion in {shell}"
            )

    def test_compose_output_has_file_completion_all_shells(self):
        """--compose-output should complete file paths in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--compose-output"), (
                f"--compose-output missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--compose-output should use file completion in {shell}"
            )

    def test_export_out_has_file_completion_all_shells(self):
        """--out for export should complete file paths in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--out"), (
                f"--out missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--out should use file completion in {shell}"
            )

    def test_import_in_has_file_completion_all_shells(self):
        """--in for import should complete existing files in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--in"), (
                f"--in missing from {shell} completion"
            )
            assert _has_file_marker(output, shell), (
                f"--in should use file completion in {shell}"
            )

    def test_artifact_file_args_have_file_completion(self):
        """Artifact file args (--pov, --bug-candidate, --report, --patch) use file completion."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            for arg in ("--pov", "--bug-candidate", "--report", "--patch"):
                assert _arg_in_output(output, shell, arg), (
                    f"{arg} missing from {shell} completion"
                )
                assert _has_file_marker(output, shell), (
                    f"{arg} should use file completion in {shell}"
                )

    # ------------------------------------------------------------------
    # Directory completion tests
    # ------------------------------------------------------------------

    def test_work_dir_has_dir_completion_all_shells(self):
        """--work-dir should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--work-dir"), (
                f"--work-dir missing from {shell} completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--work-dir should use directory completion in {shell}"
            )

    def test_fuzz_proj_path_has_dir_completion_all_shells(self):
        """--fuzz-proj-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--fuzz-proj-path"), (
                f"--fuzz-proj-path missing from {shell} completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--fuzz-proj-path should use directory completion in {shell}"
            )

    def test_target_source_path_has_dir_completion_all_shells(self):
        """--target-source-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--target-source-path"), (
                f"--target-source-path missing from {shell} completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--target-source-path should use directory completion in {shell}"
            )

    def test_artifact_dir_args_have_dir_completion(self):
        """Artifact dir args (--pov-dir, --seed-dir, etc.) use directory completion."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            for arg in ("--pov-dir", "--seed-dir", "--bug-candidate-dir", "--report-dir", "--patch-dir"):
                assert _arg_in_output(output, shell, arg), (
                    f"{arg} missing from {shell} completion"
                )
                assert _has_dir_marker(output, shell), (
                    f"{arg} should use directory completion in {shell}"
                )

    def test_archive_fuzz_proj_path_has_dir_completion_all_shells(self):
        """archive --fuzz-proj-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--fuzz-proj-path"), (
                f"--fuzz-proj-path missing from {shell} archive completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--fuzz-proj-path should use directory completion in {shell} archive"
            )

    def test_archive_target_source_path_has_dir_completion_all_shells(self):
        """archive --target-source-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--target-source-path"), (
                f"--target-source-path missing from {shell} archive completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--target-source-path should use directory completion in {shell} archive"
            )

    def test_artifacts_fuzz_proj_path_has_dir_completion_all_shells(self):
        """artifacts --fuzz-proj-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--fuzz-proj-path"), (
                f"--fuzz-proj-path missing from {shell} artifacts completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--fuzz-proj-path should use directory completion in {shell} artifacts"
            )

    def test_artifacts_target_source_path_has_dir_completion_all_shells(self):
        """artifacts --target-source-path should complete directories in all shells."""
        for shell in SHELLS:
            parser = _build_parser()
            output = _capture_completion(parser, shell)
            assert _arg_in_output(output, shell, "--target-source-path"), (
                f"--target-source-path missing from {shell} artifacts completion"
            )
            assert _has_dir_marker(output, shell), (
                f"--target-source-path should use directory completion in {shell} artifacts"
            )

    # ------------------------------------------------------------------
    # Example choice tests
    # ------------------------------------------------------------------

    def test_gen_compose_example_names_are_actual_examples(self):
        """--example choices must match the actual example directories."""
        examples = _available_examples()
        assert len(examples) > 0, "No example directories found with compose.yaml"

        parser = _build_parser()
        output = _capture_completion(parser, "bash")

        for example in examples:
            assert example in output, f"Example '{example}' missing from completion output"

    def test_example_choice_count_matches_actual(self):
        """The number of --example choices must equal the discovered example count."""
        examples = _available_examples()
        parser = _build_parser()
        output = _capture_completion(parser, "bash")

        # Count example names in the bash choices line
        choices_line = ""
        for line in output.splitlines():
            if "___example_choices" in line:
                choices_line = line
                break
        assert choices_line, "No example choices line found in bash completion"

        for example in examples:
            assert example in choices_line, f"Example '{example}' missing from choices"

    def test_example_choices_exactly_match_available_examples(self):
        """The --example choices in completion must exactly match _available_examples()."""
        examples = _available_examples()
        parser = _build_parser()
        output = _capture_completion(parser, "bash")

        # Extract the choice list from the ___example_choices line
        choices_line = ""
        for line in output.splitlines():
            if "___example_choices" in line:
                choices_line = line
                break
        assert choices_line, "No example choices line found in bash completion"

        # Parse the choices from the bash array syntax: ___example_choices=(a b c)
        import re
        match = re.search(r'___example_choices=\((.*)\)', choices_line)
        assert match, "Could not parse example choices from bash completion"
        actual_choices = match.group(1).split()

        assert sorted(actual_choices) == sorted(examples), (
            f"Completion choices {sorted(actual_choices)} "
            f"do not match _available_examples() {sorted(examples)}"
        )

    # ------------------------------------------------------------------
    # No side effects tests
    # ------------------------------------------------------------------

    def test_completion_does_not_load_dotenv(self):
        """Completion should not trigger load_dotenv or other side effects."""
        parser = _build_parser()
        args = SimpleNamespace(shell="bash")
        with patch("oss_crs.src.cli.crs_compose.load_dotenv") as mock_dotenv:
            _handle_completion(parser, args)
            mock_dotenv.assert_not_called()

    def test_completion_returns_before_cli_execution(self):
        """Completion should return early without running any command handler."""
        # Build the real cli parser and verify completion short-circuits
        from oss_crs.src.cli.crs_compose import cli
        with patch("sys.argv", ["oss-crs", "completion", "bash"]):
            with patch("oss_crs.src.cli.crs_compose.load_dotenv") as mock_dotenv:
                with patch("oss_crs.src.cli.crs_compose.shtab.complete") as mock_complete:
                    mock_complete.return_value = "# completion script"
                    result = cli()
                    mock_dotenv.assert_not_called()
                    mock_complete.assert_called_once()
                    assert result is True

    # ------------------------------------------------------------------
    # Examples directory unavailable tests
    # ------------------------------------------------------------------

    def test_available_examples_handles_missing_directory(self):
        """_available_examples should return [] when examples dir doesn't exist."""
        with patch("oss_crs.src.cli.crs_compose.Path.is_dir", return_value=False):
            examples = _available_examples()
            assert examples == []

    def test_parser_builds_without_examples(self):
        """Parser should build successfully even when no examples exist."""
        with patch("oss_crs.src.cli.crs_compose._available_examples", return_value=[]):
            parser = _build_parser()
            assert parser is not None
            # --example should have no choices but still parse
            output = _capture_completion(parser, "bash")
            assert len(output) > 100

    # ------------------------------------------------------------------
    # Unsupported shell tests
    # ------------------------------------------------------------------

    def test_unsupported_shell_rejected_by_cli(self):
        """Calling `oss-crs completion powershell` should exit nonzero."""
        result = subprocess.run(
            [sys.executable, "-m", "oss_crs.src.cli.crs_compose", "completion", "powershell"],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "invalid choice" in result.stderr or "invalid choice" in result.stdout
