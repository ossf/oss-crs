# SPDX-License-Identifier: MIT
from enum import Enum
import os
import hashlib
import shutil
import tempfile
from pathlib import Path


class EnvType(str, Enum):
    LOCAL = "local"


def get_env(key: str, allow_none: bool = False) -> str:
    # Error if key does not exist in environment
    value = os.environ.get(key)
    if value is None:
        if allow_none:
            return ""
        raise KeyError(f"Environment variable '{key}' not found")
    return value


_OSS_CRS_RUN_ENV_TYPE = None


def get_run_env_type() -> EnvType:
    """Lazy-load OSS_CRS_RUN_ENV_TYPE (not available during Docker build)."""
    global _OSS_CRS_RUN_ENV_TYPE
    if _OSS_CRS_RUN_ENV_TYPE is None:
        _OSS_CRS_RUN_ENV_TYPE = EnvType(get_env("OSS_CRS_RUN_ENV_TYPE"))
    return _OSS_CRS_RUN_ENV_TYPE


def _copy_entry_atomic(src: Path, dst: Path) -> None:
    """Copy a single file or symlink to dst using a temp file + atomic replace."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        target = os.readlink(src)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=dst.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.unlink()
            os.symlink(target, tmp_path)
            os.replace(tmp_path, dst)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return

    with src.open("rb") as src_f:
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=dst.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
                dst_f.flush()
            shutil.copystat(src, tmp_path)
            os.replace(tmp_path, dst)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


def rsync_copy(src: Path, dst: Path) -> None:
    """Copy a file, symlink, or directory recursively using pure Python."""
    if not src.exists() and not src.is_symlink():
        raise FileNotFoundError(f"Source path does not exist: {src}")

    if src.is_dir() and not src.is_symlink():
        dst.mkdir(parents=True, exist_ok=True)
        copied_dirs: list[tuple[Path, Path]] = []
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            src_dir = Path(dirpath)
            rel = src_dir.relative_to(src)
            target_dir = dst / rel
            target_dir.mkdir(parents=True, exist_ok=True)
            copied_dirs.append((src_dir, target_dir))
            for d in list(dirnames):
                src_sub = src_dir / d
                if src_sub.is_symlink():
                    _copy_entry_atomic(src_sub, target_dir / d)
                    dirnames.remove(d)
            for f in filenames:
                _copy_entry_atomic(src_dir / f, target_dir / f)
        for src_dir, target_dir in reversed(copied_dirs):
            shutil.copystat(src_dir, target_dir)
    else:
        _copy_entry_atomic(src, dst)


def rsync_copy_files(src_dir: Path, names: list[str], dst_dir: Path) -> None:
    """Copy direct child files from src_dir to dst_dir using pure Python."""
    if not names:
        return

    dst_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        _copy_entry_atomic(src_dir / name, dst_dir / name)


def is_data_file(path: Path) -> bool:
    """Check if a path is a regular data file (not a directory, not a dotfile)."""
    return path.is_file() and not path.name.startswith(".")


def file_hash(path: Path) -> str:
    """Compute the MD5 checksum of a file."""
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()
