# SPDX-License-Identifier: MIT
"""Regression tests for ossf/oss-crs#583: publish_final_snapshot preserves per_crs artifact counts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oss_crs.src import webui


def _make_fake_compose(tmp_path: Path, spend_summary: dict):
    spend_file = tmp_path / "spend.json"
    spend_file.write_text("{}", encoding="utf-8")

    submit_dir = tmp_path / "submit"
    (submit_dir / "povs").mkdir(parents=True, exist_ok=True)
    (submit_dir / "povs" / "crash_1").write_bytes(b"boom")

    class FakeWorkDir:
        def get_submit_dir(self, *args, **kwargs) -> Path:
            return submit_dir

        def get_exchange_dir(self, *args, **kwargs) -> Path:
            return tmp_path / "exchange"

        def get_litellm_spend_report_file(self, *args, **kwargs) -> Path:
            return spend_file

        def count_data_files(self, p: Path) -> int:
            return len([x for x in p.iterdir() if x.is_file()]) if p.exists() else 0

    return SimpleNamespace(
        work_dir=FakeWorkDir(),
        crs_list=[SimpleNamespace(name="crs-demo", resource=None)],
        _read_litellm_spend_summary=lambda run_id, san: spend_summary,
    )


def test_publish_final_snapshot_preserves_artifact_counts_when_spend_exists(
    tmp_path: Path,
) -> None:
    fake_compose = _make_fake_compose(
        tmp_path,
        {
            "totals": {
                "credits_used": 1.25,
                "prompt_tokens": 100,
                "completion_tokens": 50,
            },
            "crs": {
                "crs-demo": {
                    "credits_used": 1.25,
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                }
            },
        },
    )
    fake_target = SimpleNamespace(name="mock-target", target_harness="mock")
    captured: dict = {}

    def fake_post(url, json=None, timeout=5):
        captured["payload"] = json

    with patch.object(webui.requests, "post", side_effect=fake_post):
        webui.publish_final_snapshot(fake_compose, fake_target, "run-1", "address")

    payload = captured["payload"]
    assert payload["per_crs"]["crs-demo"]["povs"] == 1
    assert payload["cost"]["per_crs"]["crs-demo"] == 1.25
    assert payload["cost"]["per_crs_tokens"]["crs-demo"]["prompt_tokens"] == 100


def test_publish_final_snapshot_handles_null_spend_crs(tmp_path: Path) -> None:
    fake_compose = _make_fake_compose(tmp_path, {"totals": None, "crs": None})
    fake_target = SimpleNamespace(name="mock-target", target_harness="mock")
    captured: dict = {}

    def fake_post(url, json=None, timeout=5):
        captured["payload"] = json

    with patch.object(webui.requests, "post", side_effect=fake_post):
        webui.publish_final_snapshot(fake_compose, fake_target, "run-1", "address")

    payload = captured["payload"]
    assert payload["per_crs"]["crs-demo"]["povs"] == 1
    assert payload["cost"]["per_crs"] == {}
