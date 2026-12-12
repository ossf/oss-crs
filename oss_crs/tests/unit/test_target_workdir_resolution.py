# SPDX-License-Identifier: MIT
"""Unit tests for effective WORKDIR resolution in target paths."""

from pathlib import Path

from oss_crs.src.target import Target


def _make_target_with_dockerfile(tmp_path: Path, dockerfile: str) -> Target:
    target = Target.__new__(Target)
    proj = tmp_path / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "Dockerfile").write_text(dockerfile)
    target.proj_path = proj
    return target


def test_resolve_effective_workdir_with_src_chain(tmp_path: Path) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR $SRC\nWORKDIR libxml2\n",
    )
    assert target._resolve_effective_workdir() == "/src/libxml2"


def test_resolve_effective_workdir_with_src_default_when_env_not_provided(
    tmp_path: Path,
) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR $SRC\n",
    )
    assert target._resolve_effective_workdir() == "/src"


def test_resolve_effective_workdir_with_absolute_path(tmp_path: Path) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR /custom/src\n",
    )
    assert target._resolve_effective_workdir() == "/custom/src"


def test_resolve_effective_workdir_with_relative_without_prior(tmp_path: Path) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR repo\n",
    )
    assert target._resolve_effective_workdir() == "/src/repo"


def test_resolve_effective_workdir_without_workdir_defaults_to_src(
    tmp_path: Path,
) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nRUN echo ok\n",
    )
    assert target._resolve_effective_workdir() == "/src"


def test_resolve_effective_workdir_strips_inline_comment(tmp_path: Path) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        'FROM base\nWORKDIR $SRC/curl # WORKDIR is "curl"\n',
    )
    assert target._resolve_effective_workdir() == "/src/curl"


def test_resolve_effective_workdir_expands_env_vars(tmp_path: Path) -> None:
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nENV OSS_FUZZ_ROOT=/src/oss-fuzz\nWORKDIR ${OSS_FUZZ_ROOT}/infra\n",
    )
    assert target._resolve_effective_workdir() == "/src/oss-fuzz/infra"


def test_resolve_effective_workdir_multiple_workdir_absolute_override(
    tmp_path: Path,
) -> None:
    """Later absolute WORKDIR overrides earlier one."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR /a\nWORKDIR /b\n",
    )
    assert target._resolve_effective_workdir() == "/b"


def test_resolve_effective_workdir_relative_appends_to_current(
    tmp_path: Path,
) -> None:
    """Relative WORKDIR appends to current directory."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR /a\nWORKDIR sub\n",
    )
    assert target._resolve_effective_workdir() == "/a/sub"


def test_resolve_effective_workdir_arg_expansion(tmp_path: Path) -> None:
    """ARG with default value should be expanded in WORKDIR."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nARG MY_DIR=/custom\nWORKDIR $MY_DIR\n",
    )
    assert target._resolve_effective_workdir() == "/custom"


def test_resolve_effective_workdir_quoted_value(tmp_path: Path) -> None:
    """Quoted WORKDIR values should have quotes stripped."""
    target = _make_target_with_dockerfile(
        tmp_path,
        'FROM base\nWORKDIR "/app"\n',
    )
    assert target._resolve_effective_workdir() == "/app"


def test_resolve_effective_workdir_single_quoted_value(tmp_path: Path) -> None:
    """Single-quoted WORKDIR values should have quotes stripped."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base\nWORKDIR '/app'\n",
    )
    assert target._resolve_effective_workdir() == "/app"


def test_resolve_effective_workdir_missing_dockerfile_defaults_to_src(
    tmp_path: Path,
) -> None:
    """Missing Dockerfile should default to /src."""
    target = Target.__new__(Target)
    target.proj_path = tmp_path / "nonexistent-proj"
    assert target._resolve_effective_workdir() == "/src"


def test_resolve_effective_workdir_multistage_last_stage_wins(
    tmp_path: Path,
) -> None:
    """In multi-stage builds, WORKDIR from the last stage should be used."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM ubuntu AS builder\nWORKDIR /build\nFROM base\nWORKDIR /src/proj\n",
    )
    assert target._resolve_effective_workdir() == "/src/proj"


def test_resolve_effective_workdir_multistage_no_workdir_in_final_stage(
    tmp_path: Path,
) -> None:
    """Multi-stage: no WORKDIR in final stage resets to /src instead of leaking."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM ubuntu AS builder\nWORKDIR /build\nFROM base\nRUN echo ok\n",
    )
    assert target._resolve_effective_workdir() == "/src"


def test_resolve_effective_workdir_multistage_relative_workdir_resets_to_src(
    tmp_path: Path,
) -> None:
    """Relative WORKDIR in final stage resolves from /src, not prior stage WORKDIR."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM ubuntu AS builder\nWORKDIR /build\nFROM base\nWORKDIR sub\n",
    )
    assert target._resolve_effective_workdir() == "/src/sub"


def test_resolve_effective_workdir_multistage_does_not_leak_env_or_arg(
    tmp_path: Path,
) -> None:
    """Stage-scoped ENV and ARG values must not leak across FROM boundaries."""
    target = _make_target_with_dockerfile(
        tmp_path,
        (
            "FROM ubuntu AS builder\n"
            "ENV STAGE_DIR=/build\n"
            "ARG STAGE_SUB=app\n"
            "WORKDIR $STAGE_DIR/$STAGE_SUB\n"
            "FROM base\n"
            "WORKDIR /out/$STAGE_DIR/$STAGE_SUB\n"
        ),
    )
    resolved = target._resolve_effective_workdir()
    assert "/build" not in resolved
    assert "/app" not in resolved


def test_resolve_effective_workdir_multistage_global_arg_redeclared(
    tmp_path: Path,
) -> None:
    """Global ARG defaults declared before the first FROM are available when re-declared."""
    target = _make_target_with_dockerfile(
        tmp_path,
        (
            "ARG PROJ=myproj\n"
            "FROM ubuntu AS builder\n"
            "WORKDIR /build\n"
            "FROM base\n"
            "ARG PROJ\n"
            "WORKDIR /src/$PROJ\n"
        ),
    )
    assert target._resolve_effective_workdir() == "/src/myproj"


def test_from_previous_stage_keeps_workdir(tmp_path: Path) -> None:
    """FROM <earlier-stage> inherits the parent stage's WORKDIR."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base AS builder\nWORKDIR /build\nFROM builder\nRUN make\n",
    )
    assert target._resolve_effective_workdir() == "/build"


def test_from_previous_stage_relative(tmp_path: Path) -> None:
    """Relative WORKDIR in a stage built FROM <earlier-stage> appends to parent WORKDIR."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base AS builder\nWORKDIR /build\nFROM builder\nWORKDIR sub\n",
    )
    assert target._resolve_effective_workdir() == "/build/sub"


def test_from_previous_stage_env(tmp_path: Path) -> None:
    """ENV variables from an earlier stage are inherited when building FROM <earlier-stage>."""
    target = _make_target_with_dockerfile(
        tmp_path,
        "FROM base AS builder\nENV D=/build\nFROM builder\nWORKDIR $D/x\n",
    )
    assert target._resolve_effective_workdir() == "/build/x"
