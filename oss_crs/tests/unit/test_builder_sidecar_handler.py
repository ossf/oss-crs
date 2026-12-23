# SPDX-License-Identifier: MIT
"""Tests for the patch step of oss_crs_handler.sh when WORKDIR is inside a git clone."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HANDLER = (
    Path(__file__).resolve().parents[3]
    / "oss-crs-infra"
    / "builder-sidecar"
    / "oss_crs_handler.sh"
)
GIT = shutil.which("git")
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(not (GIT and BASH), reason="needs git and bash")


def _modify(path: str, new: str = "2") -> str:
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1 @@\n-1\n+{new}\n"
    )


def _add(path: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+new\n"
    )


@pytest.fixture
def clone(tmp_path):
    root = tmp_path / "clone"
    (root / "sub" / "dir").mkdir(parents=True)
    (root / "lib").mkdir()
    (root / "sub" / "dir" / "m.c").write_bytes(b"1\n")
    (root / "lib" / "n.c").write_bytes(b"1\n")
    subprocess.run([GIT, "init", "-q", str(root)], check=True)
    return root


def _run(clone: Path, workdir: str, patch_text: str) -> subprocess.CompletedProcess:
    tmp = clone.parent
    response = tmp / "response"
    response.mkdir()
    patch_file = tmp / "patch.diff"
    patch_file.write_bytes(patch_text.encode())
    # The image has git at /usr/bin/git; the machine running the tests may not.
    handler = tmp / "handler.sh"
    script = HANDLER.read_text().replace("GIT=/usr/bin/git\n", "GIT=git\n")
    handler.write_bytes(script.encode())
    return subprocess.run(
        [BASH, handler.as_posix(), patch_file.as_posix(), response.as_posix()],
        cwd=clone / workdir,
        env={**os.environ, "HOME": tmp.as_posix(), "OSS_CRS_BUILD_CMD": "true"},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("workdir", ["sub/dir", "."])
def test_patch_relative_to_workdir(clone, workdir):
    path = "m.c" if workdir == "sub/dir" else "sub/dir/m.c"
    new = Path(path).with_name("new.c").as_posix()
    result = _run(clone, workdir, _modify(path) + _add(new))
    assert result.returncode == 0, result.stderr
    assert (clone / "sub/dir/m.c").read_text() == "2\n"
    assert (clone / "sub/dir/new.c").read_text() == "new\n"


def test_patch_relative_to_clone_root(clone):
    """Files outside WORKDIR are patched too, and new files land in the right place."""
    patch = _modify("sub/dir/m.c") + _modify("lib/n.c") + _add("sub/dir/new.c")
    result = _run(clone, "sub/dir", patch)
    assert result.returncode == 0, result.stderr
    assert (clone / "sub/dir/m.c").read_text() == "2\n"
    assert (clone / "lib/n.c").read_text() == "2\n"
    assert (clone / "sub/dir/new.c").read_text() == "new\n"


def test_new_file_relative_to_clone_root(clone):
    result = _run(clone, "sub/dir", _add("sub/dir/new.c"))
    assert result.returncode == 0, result.stderr
    assert (clone / "sub/dir/new.c").read_text() == "new\n"
    assert not (clone / "sub/dir/sub").exists()


def test_only_new_files_relative_to_clone_root(clone):
    """New files apply anywhere, so the paths must decide where the patch goes."""
    result = _run(clone, "sub/dir", _add("lib/q.c") + _add("sub/dir/new.c"))
    assert result.returncode == 0, result.stderr
    assert (clone / "lib/q.c").read_text() == "new\n"
    assert (clone / "sub/dir/new.c").read_text() == "new\n"
    assert not (clone / "sub/dir/lib").exists()


def test_patch_that_cannot_apply_is_an_error(clone):
    result = _run(clone, "sub/dir", _modify("missing.c"))
    assert result.returncode == 1
    assert "all patch methods failed" in result.stderr
