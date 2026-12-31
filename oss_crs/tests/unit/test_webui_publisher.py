# SPDX-License-Identifier: MIT
"""Tests for the webui-publisher spend-report reader.

The publisher is a standalone sidecar image, so it is loaded from its file
path rather than imported as a package.
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PUB_DIR = REPO_ROOT / "oss-crs-infra" / "webui-publisher"


@pytest.fixture()
def publisher() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "webui_publisher_main", PUB_DIR / "main.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module


def _write_report(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload))
    return path


def test_read_cost_new_schema(publisher: ModuleType, tmp_path: Path) -> None:
    report = _write_report(
        tmp_path / "spend.json",
        {
            "totals": {
                "credits_used": 1.5,
                "prompt_tokens": 100,
                "completion_tokens": 50,
            },
            "crs": {
                "crs-a": {
                    "credits_used": 1.5,
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                }
            },
        },
    )
    cost = publisher.read_cost(report)
    assert cost is not None
    assert cost["total"] == 1.5
    assert cost["per_crs"] == {"crs-a": 1.5}
    assert cost["prompt_tokens"] == 100
    assert cost["completion_tokens"] == 50
    assert "total_tokens" not in cost
    assert cost["per_crs_tokens"] == {
        "crs-a": {"prompt_tokens": 100, "completion_tokens": 50}
    }


def test_read_cost_old_schema_defaults_tokens(
    publisher: ModuleType, tmp_path: Path
) -> None:
    report = _write_report(
        tmp_path / "spend.json",
        {"totals": {"credits_used": 2.0}, "crs": {"a": {"credits_used": 2.0}}},
    )
    cost = publisher.read_cost(report)
    assert cost is not None
    assert cost["total"] == 2.0
    assert cost["prompt_tokens"] == 0
    assert cost["completion_tokens"] == 0
    assert cost["per_crs_tokens"] == {"a": {"prompt_tokens": 0, "completion_tokens": 0}}


def test_read_cost_sums_totals_when_missing(
    publisher: ModuleType, tmp_path: Path
) -> None:
    report = _write_report(
        tmp_path / "spend.json",
        {
            "totals": {"credits_used": 3.0},
            "crs": {
                "a": {
                    "credits_used": 1.0,
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                },
                "b": {
                    "credits_used": 2.0,
                    "prompt_tokens": 20,
                    "completion_tokens": 6,
                },
            },
        },
    )
    cost = publisher.read_cost(report)
    assert cost is not None
    assert cost["prompt_tokens"] == 30
    assert cost["completion_tokens"] == 10
    assert cost["prompt_tokens"] + cost["completion_tokens"] == 40


def test_read_cost_missing_or_corrupt(publisher: ModuleType, tmp_path: Path) -> None:
    assert publisher.read_cost(tmp_path / "absent.json") is None
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    assert publisher.read_cost(corrupt) is None
    # Default path (/spend/litellm-spend-report.json) is absent outside containers.
    assert publisher.read_cost() is None


# Stands in for a libFuzzer harness built with coverage: it writes the names of
# the seeds it ran as its profile, unless one of them makes it crash.
_FAKE_HARNESS = """#!{python}
import os, sys
seeds = [a for a in sys.argv[1:] if not a.startswith("-")]
if any(open(s).read() == "crash" for s in seeds):
    os._exit(77)
profile = os.environ["LLVM_PROFILE_FILE"].replace("%p", str(os.getpid()))
with open(profile, "w") as f:
    f.write("\\n".join(os.path.basename(s) for s in seeds))
"""


@pytest.mark.parametrize("failing", [[], ["s0"], ["s3", "s4", "s9"]])
def test_replay_corpus_keeps_coverage_of_other_seeds(
    publisher: ModuleType, tmp_path: Path, failing: list[str]
) -> None:
    harness = tmp_path / "harness"
    harness.write_text(_FAKE_HARNESS.format(python=sys.executable))
    harness.chmod(0o755)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    names = {f"s{i}" for i in range(10)}
    for name in names:
        (corpus / name).write_text("crash" if name in failing else "ok")

    # The second round skips the seeds that failed, so it needs one process
    for round_name in ("first", "second"):
        profiles = tmp_path / round_name
        profiles.mkdir()
        publisher._replay_corpus(harness, corpus, profiles)
        files = list(profiles.glob("cov.*.profraw"))
        replayed = [name for f in files for name in f.read_text().split()]
        assert sorted(replayed) == sorted(names - set(failing))
    assert len(files) == 1
    assert publisher._failing_seeds == set(failing)
