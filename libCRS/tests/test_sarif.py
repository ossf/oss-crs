# SPDX-License-Identifier: MIT
import json
from pathlib import Path

import pytest

from libCRS.sarif import (
    BugCandidate,
    BugLocation,
    parse_sarif_dir,
    parse_sarif_file,
    validate_sarif,
)


def _valid_sarif_doc(**result_overrides) -> dict:
    result = {
        "ruleId": "CWE-120",
        "level": "error",
        "message": {"text": "Buffer overflow in parse_header"},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": "src/parser.c"},
                    "region": {"startLine": 42, "endLine": 48},
                },
                "logicalLocations": [
                    {"kind": "function", "name": "parse_header"},
                ],
            }
        ],
    }
    result.update(result_overrides)
    return {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {"driver": {"name": "semgrep"}},
                "results": [result],
            }
        ],
    }


def test_validate_sarif_accepts_valid_document():
    assert validate_sarif(_valid_sarif_doc()) == []


def test_validate_sarif_rejects_non_object_root_and_entries():
    assert validate_sarif(["not", "an", "object"]) == [
        "SARIF document must be a JSON object"
    ]

    doc = _valid_sarif_doc()
    doc["runs"].append("bad-run")
    errors = validate_sarif(doc)
    assert "runs[1] must be an object" in errors

    doc2 = _valid_sarif_doc()
    doc2["runs"][0]["results"] = ["bad-result"]
    assert "runs[0].results[0] must be an object" in validate_sarif(doc2)

    doc3 = _valid_sarif_doc(locations=["bad-loc"])
    assert "runs[0].results[0].locations[0] must be an object" in validate_sarif(doc3)


def test_validate_sarif_rejects_empty_artifact_or_region_and_bool_or_nonpositive_line():
    doc_empty_artifact = _valid_sarif_doc(
        locations=[{"physicalLocation": {"artifactLocation": {}}}]
    )
    assert (
        "runs[0].results[0].locations[0].physicalLocation.artifactLocation.uri is required"
        in validate_sarif(doc_empty_artifact)
    )

    doc_empty_region = _valid_sarif_doc(
        locations=[
            {"physicalLocation": {"artifactLocation": {"uri": "a.c"}, "region": {}}}
        ]
    )
    assert (
        "runs[0].results[0].locations[0].physicalLocation.region.startLine must be a positive integer"
        in validate_sarif(doc_empty_region)
    )

    for bad_line in (True, False, 0, -3, "42"):
        doc_bad_line = _valid_sarif_doc(
            locations=[
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": "a.c"},
                        "region": {"startLine": bad_line},
                    }
                }
            ]
        )
        assert (
            "runs[0].results[0].locations[0].physicalLocation.region.startLine must be a positive integer"
            in validate_sarif(doc_bad_line)
        )


def test_validate_sarif_rejects_non_array_locations():
    doc = _valid_sarif_doc(locations="not-a-list")
    assert "runs[0].results[0].locations must be an array" in validate_sarif(doc)


def test_parse_sarif_file_handles_null_optional_fields(tmp_path: Path):
    doc = _valid_sarif_doc(
        ruleId=None,
        level=None,
        locations=[
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": "src/main.py"},
                    "region": {"startLine": 10},
                },
                "logicalLocations": None,
            }
        ],
    )
    path = tmp_path / "finding.sarif"
    path.write_text(json.dumps(doc), encoding="utf-8")

    candidates = parse_sarif_file(path)
    assert candidates == [
        BugCandidate(
            rule_id="",
            level="warning",
            message="Buffer overflow in parse_header",
            locations=[
                BugLocation(
                    file_path="src/main.py",
                    start_line=10,
                    end_line=None,
                    function_name=None,
                )
            ],
        )
    ]

    doc_null_locs = _valid_sarif_doc(locations=None)
    path.write_text(json.dumps(doc_null_locs), encoding="utf-8")
    assert parse_sarif_file(path)[0].locations == []


def test_parse_sarif_file_raises_on_invalid_root(tmp_path: Path):
    path = tmp_path / "bad.sarif"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="SARIF document must be a JSON object"):
        parse_sarif_file(path)


def test_parse_sarif_dir_reads_sarif_and_sarif_json(tmp_path: Path):
    (tmp_path / "a.sarif").write_text(json.dumps(_valid_sarif_doc()), encoding="utf-8")
    (tmp_path / "b.sarif.json").write_text(
        json.dumps(_valid_sarif_doc(ruleId="CWE-787")), encoding="utf-8"
    )
    (tmp_path / "ignored.json").write_text("{}", encoding="utf-8")

    candidates = parse_sarif_dir(tmp_path)
    assert [c.rule_id for c in candidates] == ["CWE-120", "CWE-787"]
