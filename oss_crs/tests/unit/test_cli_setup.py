# SPDX-License-Identifier: MIT
"""Tests for the setup command."""

from unittest.mock import Mock

import pytest

from oss_crs.src.cli import setup as module
from oss_crs.src.cli.setup import SetupRunner


@pytest.fixture()
def runner_for(monkeypatch: pytest.MonkeyPatch):
    def make(*, yes: bool) -> SetupRunner:
        # SetupRunner silences the shared logger when yes is set.
        monkeypatch.setattr(module, "configure_logging", lambda quiet: None)
        monkeypatch.setattr(SetupRunner, "_run_cgroup_setup", lambda *_args: True)
        return SetupRunner(yes=yes)

    return make


def test_yes_does_not_prompt(runner_for, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = Mock(side_effect=AssertionError("prompted in non-interactive mode"))
    for name in ("confirm", "checkbox", "text"):
        monkeypatch.setattr(module.questionary, name, prompt)

    assert runner_for(yes=True).run() is True
    prompt.assert_not_called()


def test_interactive_setup_offers_llm_proxy(
    runner_for, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_proxy_setup = Mock()
    monkeypatch.setattr(SetupRunner, "_run_llm_proxy_setup", llm_proxy_setup)

    assert runner_for(yes=False).run() is True
    llm_proxy_setup.assert_called_once()
