# SPDX-License-Identifier: MIT
"""Image identity of targets built with --target-source-path."""

from pathlib import Path

import git
import pytest

from oss_crs.src.target import Target


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    (path / "Dockerfile").write_text("FROM base\n")
    (path / "build.sh").write_text("first\n")
    return path


@pytest.fixture()
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    with git.Repo.init(path) as repo:
        (path / "main.c").write_text("int main;\n")
        repo.index.add(["main.c"])
        author = git.Actor("test", "test@example.com")
        repo.index.commit("initial", author=author, committer=author)
    return path


def _image(tmp_path: Path, project: Path, source: Path, **kwargs) -> str:
    return Target(tmp_path / "work", project, source, **kwargs).get_docker_image_name()


@pytest.mark.parametrize("dirty", [False, True])
@pytest.mark.parametrize("changed", ["Dockerfile", "build.sh"])
def test_project_change_changes_image(
    tmp_path: Path, project: Path, source: Path, changed: str, dirty: bool
) -> None:
    if dirty:
        (source / "new.c").write_text("int added;\n")
    before = _image(tmp_path, project, source)
    assert _image(tmp_path, project, source) == before

    (project / changed).write_text("second\n")
    assert _image(tmp_path, project, source) != before


def test_source_change_changes_image(
    tmp_path: Path, project: Path, source: Path
) -> None:
    before = _image(tmp_path, project, source)

    (source / "main.c").write_text("int changed;\n")
    assert _image(tmp_path, project, source) != before


def test_source_only_image_ignores_project(
    tmp_path: Path, project: Path, source: Path
) -> None:
    before = _image(tmp_path, project, source, source_only=True)

    (project / "build.sh").write_text("second\n")
    assert _image(tmp_path, project, source, source_only=True) == before
