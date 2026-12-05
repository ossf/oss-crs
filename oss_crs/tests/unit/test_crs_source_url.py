# SPDX-License-Identifier: MIT
"""Tests for init_crs_repo when a CRS entry's ``source.url`` changes.

The CRS checkout lives at ``crs_src/<entry name>``, keyed by name only, so an
existing checkout may still point at a previous URL. These tests cover that the
checkout is re-pointed at the configured URL online, that ``--offline`` refuses
a mismatched checkout, and that unchanged URLs keep the old behavior.

The end-to-end tests use two real local repositories (A and B) and run real
git, mirroring the reproduction in the issue.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from oss_crs.src.crs import init_crs_repo
from oss_crs.src.ui import TaskResult

GIT_CONFIG = [
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.com",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "init.defaultBranch=main",
    "-c",
    "protocol.file.allow=always",
]


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *GIT_CONFIG, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_repo(path: Path, content: str) -> str:
    """Create a one-commit repository on branch main and return its HEAD."""
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "README").write_text(content)
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", content)
    return _git(path, "rev-parse", "HEAD")


def _clone(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(dest.parent, "clone", "-q", "--branch", "main", url, str(dest))


def _origin(dest: Path) -> str:
    return _git(dest, "remote", "get-url", "origin")


def _head(dest: Path) -> str:
    return _git(dest, "rev-parse", "HEAD")


class _RecordingProgress:
    """MultiTaskProgress double that records task names without running them."""

    def __init__(self, names: list[str], tasks=None, **kwargs):
        names.extend(name for name, _ in (tasks or []))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def run_added_tasks(self, *args, **kwargs):
        return TaskResult(success=True)


@pytest.fixture
def scheduled():
    names: list[str] = []
    with patch(
        "oss_crs.src.crs.MultiTaskProgress",
        lambda tasks=None, **kw: _RecordingProgress(names, tasks, **kw),
    ):
        yield names


@pytest.fixture
def checkout_of_a(tmp_path: Path) -> Path:
    """An existing CRS checkout cloned from repository A."""
    _make_repo(tmp_path / "repo-a", "A")
    dest = tmp_path / "crs_src" / "my-crs"
    _clone(str(tmp_path / "repo-a"), dest)
    return dest


# --- which git tasks are scheduled ---------------------------------------------


def test_changed_url_re_points_origin_before_fetch(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    init_crs_repo(
        name="my-crs",
        repo_url=str(tmp_path / "repo-b"),
        branch="main",
        dest_path=checkout_of_a,
    )

    assert scheduled == ["Git Set Remote URL", "Git Fetch", "Git Reset"]


def test_unchanged_url_does_not_touch_origin(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    init_crs_repo(
        name="my-crs",
        repo_url=str(tmp_path / "repo-a"),
        branch="main",
        dest_path=checkout_of_a,
    )

    assert scheduled == ["Git Fetch", "Git Reset"]


@pytest.mark.parametrize(
    ("origin", "configured"),
    [
        ("https://github.com/org/crs.git", "https://github.com/org/crs"),
        ("https://github.com/org/crs", "https://github.com/org/crs.git"),
        ("https://github.com/org/crs/", "https://github.com/org/crs"),
        ("https://github.com/org/crs.git/", "https://github.com/org/crs"),
    ],
)
def test_equivalent_url_spellings_are_not_a_change(
    checkout_of_a: Path, scheduled: list[str], origin: str, configured: str
) -> None:
    _git(checkout_of_a, "remote", "set-url", "origin", origin)

    init_crs_repo(
        name="my-crs",
        repo_url=configured,
        branch="main",
        dest_path=checkout_of_a,
    )

    assert scheduled == ["Git Fetch", "Git Reset"]


def test_offline_with_changed_url_fails_without_running_git(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    repo_a = str(tmp_path / "repo-a")
    repo_b = str(tmp_path / "repo-b")

    result = init_crs_repo(
        name="my-crs",
        repo_url=repo_b,
        branch="main",
        dest_path=checkout_of_a,
        offline=True,
    )

    assert result.success is False
    assert scheduled == []
    assert result.error is not None
    assert repo_a in result.error
    assert repo_b in result.error
    assert "--offline" in result.error


def test_offline_with_unchanged_url_only_resets(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    result = init_crs_repo(
        name="my-crs",
        repo_url=str(tmp_path / "repo-a"),
        branch="main",
        dest_path=checkout_of_a,
        offline=True,
    )

    assert result.success is True
    assert scheduled == ["Git Reset"]


def test_checkout_without_origin_keeps_previous_behavior(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    _git(checkout_of_a, "remote", "remove", "origin")

    init_crs_repo(
        name="my-crs",
        repo_url=str(tmp_path / "repo-b"),
        branch="main",
        dest_path=checkout_of_a,
    )

    assert scheduled == ["Git Fetch", "Git Reset"]


def test_skip_if_exists_leaves_checkout_untouched(
    tmp_path: Path, checkout_of_a: Path, scheduled: list[str]
) -> None:
    result = init_crs_repo(
        name="my-crs",
        repo_url=str(tmp_path / "repo-b"),
        branch="main",
        dest_path=checkout_of_a,
        skip_if_exists=True,
    )

    assert result.success is True
    assert scheduled == []
    assert _origin(checkout_of_a) == str(tmp_path / "repo-a")


# --- end to end with real git ----------------------------------------------------


def test_prepare_after_url_change_uses_new_repository(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _make_repo(repo_a, "A")
    head_b = _make_repo(repo_b, "B")
    dest = tmp_path / "crs_src" / "my-crs"

    first = init_crs_repo("my-crs", str(repo_a), "main", dest)
    assert first.success is True

    second = init_crs_repo("my-crs", str(repo_b), "main", dest)

    assert second.success is True
    assert _origin(dest) == str(repo_b)
    assert _head(dest) == head_b
    assert (dest / "README").read_text() == "B"


def test_prepare_with_unchanged_url_picks_up_new_commits(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo-a"
    _make_repo(repo_a, "A")
    dest = tmp_path / "crs_src" / "my-crs"
    assert init_crs_repo("my-crs", str(repo_a), "main", dest).success is True

    (repo_a / "README").write_text("A2")
    _git(repo_a, "commit", "-q", "-am", "A2")
    head_a2 = _head(repo_a)

    assert init_crs_repo("my-crs", str(repo_a), "main", dest).success is True
    assert _origin(dest) == str(repo_a)
    assert _head(dest) == head_a2


def test_offline_after_url_change_keeps_old_checkout(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    head_a = _make_repo(repo_a, "A")
    _make_repo(repo_b, "B")
    dest = tmp_path / "crs_src" / "my-crs"
    assert init_crs_repo("my-crs", str(repo_a), "main", dest).success is True

    result = init_crs_repo("my-crs", str(repo_b), "main", dest, offline=True)

    assert result.success is False
    assert _origin(dest) == str(repo_a)
    assert _head(dest) == head_a
