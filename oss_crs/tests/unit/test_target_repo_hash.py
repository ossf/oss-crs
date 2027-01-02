# SPDX-License-Identifier: MIT
"""Unit tests for Target.get_repo_hash() with --target-source-path.

Covers user-provided source directories that are not git work trees (plain
directories, git repositories with no commits, subdirectories of a repository)
alongside the existing git behavior, which must stay unchanged so image tags
and build caches remain valid.
"""

import os
import subprocess
from pathlib import Path

import git
import pytest

from oss_crs.src.target import Target

HASH_LEN = 12


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "init.defaultBranch=main",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _write_tree(root: Path) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "main.c").write_text("int main(void) { return 0; }\n")
    (root / "src" / "lib.c").write_text("int lib(void) { return 1; }\n")


def _target(tmp_path: Path, source: Path | None) -> Target:
    proj = tmp_path / "projects" / "demo"
    if not proj.exists():
        proj.mkdir(parents=True)
        (proj / "Dockerfile").write_text("FROM alpine\n")
    return Target(tmp_path / "work", proj, source)


def _is_hex_hash(value: str) -> bool:
    return len(value) == HASH_LEN and all(c in "0123456789abcdef" for c in value)


# --- non-git source directories -------------------------------------------------


def test_plain_directory_does_not_crash(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)

    repo_hash = _target(tmp_path, source).get_repo_hash()

    assert _is_hex_hash(repo_hash)


def test_plain_directory_hash_is_deterministic(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)

    first = _target(tmp_path, source).get_repo_hash()
    second = _target(tmp_path, source).get_repo_hash()

    assert first == second


def test_plain_directory_hash_changes_with_content(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)
    before = _target(tmp_path, source).get_repo_hash()

    (source / "main.c").write_text("int main(void) { return 1; }\n")
    after = _target(tmp_path, source).get_repo_hash()

    assert before != after


def test_plain_directory_hash_changes_when_file_added(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)
    before = _target(tmp_path, source).get_repo_hash()

    (source / "src" / "extra.h").write_text("#define X 1\n")
    after = _target(tmp_path, source).get_repo_hash()

    assert before != after


def test_plain_directory_hash_changes_when_file_renamed(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)
    before = _target(tmp_path, source).get_repo_hash()

    (source / "src" / "lib.c").rename(source / "src" / "lib2.c")
    after = _target(tmp_path, source).get_repo_hash()

    assert before != after


def test_plain_directory_hash_changes_with_file_mode(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)
    os.chmod(source / "main.c", 0o644)
    before = _target(tmp_path, source).get_repo_hash()

    os.chmod(source / "main.c", 0o755)
    after = _target(tmp_path, source).get_repo_hash()

    assert before != after


def test_git_repo_without_commits_does_not_crash(tmp_path: Path) -> None:
    source = tmp_path / "empty-repo"
    _write_tree(source)
    _git(source, "init", "-q")

    repo_hash = _target(tmp_path, source).get_repo_hash()

    assert _is_hex_hash(repo_hash)


def test_git_repo_without_commits_ignores_git_metadata(tmp_path: Path) -> None:
    # The .git directory is skipped, so an uncommitted repo hashes the same as
    # an identical plain directory.
    plain = tmp_path / "plain-src"
    _write_tree(plain)
    empty_repo = tmp_path / "empty-repo"
    _write_tree(empty_repo)
    _git(empty_repo, "init", "-q")
    for name in ("main.c", "src/lib.c"):
        os.chmod(plain / name, 0o644)
        os.chmod(empty_repo / name, 0o644)

    assert (
        _target(tmp_path, plain).get_repo_hash()
        == _target(tmp_path, empty_repo).get_repo_hash()
    )


def test_subdirectory_of_git_repo_does_not_crash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    repo_hash = _target(tmp_path, repo / "src").get_repo_hash()

    assert _is_hex_hash(repo_hash)


def test_missing_source_path_still_raises(tmp_path: Path) -> None:
    target = _target(tmp_path, tmp_path / "does-not-exist")

    with pytest.raises(git.NoSuchPathError):
        target.get_repo_hash()


def test_non_git_fallback_logs_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)

    _target(tmp_path, source).get_repo_hash()

    out = " ".join(capsys.readouterr().out.split())  # undo console line wrapping
    assert "not a git repository" in out
    assert "hashing its contents" in out


# --- existing git behavior is unchanged ----------------------------------------


def test_clean_git_repo_uses_commit_hash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")

    assert _target(tmp_path, repo).get_repo_hash() == head[:HASH_LEN]


def test_dirty_git_repo_is_not_commit_hash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")

    (repo / "main.c").write_text("int main(void) { return 2; }\n")
    repo_hash = _target(tmp_path, repo).get_repo_hash()

    assert _is_hex_hash(repo_hash)
    assert repo_hash != head[:HASH_LEN]


def test_git_repo_does_not_log_fallback_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _write_tree(repo)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    _target(tmp_path, repo).get_repo_hash()

    assert "not a git repository" not in capsys.readouterr().out


def test_repo_hash_is_cached(tmp_path: Path) -> None:
    source = tmp_path / "plain-src"
    _write_tree(source)
    target = _target(tmp_path, source)

    first = target.get_repo_hash()
    (source / "main.c").write_text("changed\n")

    assert target.get_repo_hash() == first


# --- project hash (no --target-source-path) is unchanged ------------------------


def test_project_hash_value_is_unchanged(tmp_path: Path) -> None:
    # Pinned against the implementation before the directory-hash helper was
    # shared, so existing image tags for projects without a source path stay
    # valid.
    proj = tmp_path / "projects" / "demo"
    (proj / "sub").mkdir(parents=True)
    (proj / "Dockerfile").write_text("FROM alpine\n")
    (proj / "build.sh").write_text("#!/bin/sh\necho hi\n")
    (proj / "sub" / "data.bin").write_bytes(bytes(range(256)))
    (proj / "link").symlink_to("Dockerfile")
    os.chmod(proj / "Dockerfile", 0o644)
    os.chmod(proj / "build.sh", 0o755)
    os.chmod(proj / "sub" / "data.bin", 0o644)

    assert Target(tmp_path / "work", proj, None).get_repo_hash() == "a4b17958a676"
