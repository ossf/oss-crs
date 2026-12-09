# SPDX-License-Identifier: MIT
"""Unit tests for pure-Python copy helpers in libCRS.common."""

import os
import pytest

from libCRS.common import rsync_copy, rsync_copy_files


def test_rsync_copy_single_file_and_overwrites_atomically(tmp_path):
    src = tmp_path / "src.bin"
    dst = tmp_path / "nested" / "dst.bin"
    src.write_bytes(b"hello-v1")
    os.chmod(src, 0o750)

    rsync_copy(src, dst)
    assert dst.read_bytes() == b"hello-v1"
    assert (dst.stat().st_mode & 0o777) == 0o750

    src.write_bytes(b"hello-v2")
    rsync_copy(src, dst)
    assert dst.read_bytes() == b"hello-v2"
    # No leftover temp files in destination directory
    assert [p.name for p in dst.parent.iterdir()] == ["dst.bin"]


def test_rsync_copy_directory_recursive_with_symlinks(tmp_path):
    src = tmp_path / "src_dir"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("alpha")
    (src / "sub" / "b.txt").write_text("beta")
    (src / "link_to_a").symlink_to("a.txt")
    (src / "dir_link").symlink_to("sub")

    dst = tmp_path / "dst_dir"
    rsync_copy(src, dst)

    assert (dst / "a.txt").read_text() == "alpha"
    assert (dst / "sub" / "b.txt").read_text() == "beta"
    assert (dst / "link_to_a").is_symlink()
    assert os.readlink(dst / "link_to_a") == "a.txt"
    assert (dst / "dir_link").is_symlink()
    assert os.readlink(dst / "dir_link") == "sub"


def test_rsync_copy_missing_source_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        rsync_copy(tmp_path / "missing", tmp_path / "dst")


def test_rsync_copy_files_batch_and_empty(tmp_path):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_dir.mkdir()
    (src_dir / "one").write_text("1")
    (src_dir / "two").write_text("2")
    (src_dir / "ignored").write_text("3")

    rsync_copy_files(src_dir, [], dst_dir)
    assert not dst_dir.exists()

    rsync_copy_files(src_dir, ["one", "two"], dst_dir)
    assert (dst_dir / "one").read_text() == "1"
    assert (dst_dir / "two").read_text() == "2"
    assert not (dst_dir / "ignored").exists()
