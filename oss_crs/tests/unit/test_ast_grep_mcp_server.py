# SPDX-License-Identifier: MIT
"""Unit tests for the built-in ast_grep MCP registry entry and server."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from oss_crs.src.config.mcp import load_mcp_servers, mcp_source_dir_for_image

REPO_ROOT = Path(__file__).resolve().parents[3]
SERVER_PATH = REPO_ROOT / "oss-crs-infra" / "mcp" / "ast-grep" / "server.py"


def _load_server_module():
    spec = importlib.util.spec_from_file_location(
        "oss_crs_ast_grep_server", SERVER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestAstGrepRegistryIntegration:
    def test_load_ast_grep_from_default_registry(self) -> None:
        servers = load_mcp_servers(["ast_grep"])
        assert len(servers) == 1
        srv = servers[0]
        assert srv.name == "ast_grep"
        assert srv.image == "oss-crs-mcp/ast-grep:latest"
        assert srv.url == "http://ast_grep:3101/sse"
        assert srv.transport == "sse"
        assert srv.requires_source is True

        source_dir = mcp_source_dir_for_image(srv.image, REPO_ROOT / "oss-crs-infra")
        assert source_dir == REPO_ROOT / "oss-crs-infra" / "mcp" / "ast-grep"
        assert (source_dir / "Dockerfile").is_file()


class TestPathContainment:
    def test_resolves_container_and_relative_paths(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        src = tmp_path / "target"
        (src / "sub").mkdir(parents=True)
        target_file = src / "sub" / "main.c"
        target_file.write_text("int main(void) { return 0; }\n", encoding="utf-8")
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(src))

        assert srv._resolve_target_path("/OSS_CRS_TARGET_SOURCE") == src.resolve()
        assert srv._resolve_target_path(".") == src.resolve()
        assert (
            srv._resolve_target_path("/OSS_CRS_TARGET_SOURCE/sub/main.c")
            == target_file.resolve()
        )
        assert srv._resolve_target_path("sub/main.c") == target_file.resolve()

    def test_rejects_traversal_and_symlink_escape(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        src = tmp_path / "target"
        src.mkdir()
        outside = tmp_path / "secret.txt"
        outside.write_text("secret", encoding="utf-8")
        (src / "escape.txt").symlink_to(outside)
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(src))

        for bad in (
            "../../etc/passwd",
            "/etc/passwd",
            "/OSS_CRS_TARGET_SOURCE/../secret.txt",
            "escape.txt",
        ):
            res = srv.execute_tool("find_code", {"pattern": "foo()", "path": bad})
            assert res["isError"] is True
            assert "escapes target source root" in res["content"][0]["text"]


class TestAstGrepTools:
    def test_find_code_formats_matches_and_uses_separator(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        src = tmp_path / "repo"
        src.mkdir()
        sample = src / "parser.c"
        sample.write_text("memcpy(dst, src, n);\n", encoding="utf-8")
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(src))

        recorded: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            recorded.append(cmd)
            payload = {
                "file": str(sample),
                "range": {
                    "start": {"line": 0, "column": 0},
                    "end": {"line": 0, "column": 19},
                },
                "text": "memcpy(dst, src, n)",
                "metaVariables": {"single": {"DST": {"text": "dst"}}},
            }
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(payload) + "\n", stderr=""
            )

        monkeypatch.setattr(srv.subprocess, "run", fake_run)
        res = srv.execute_tool(
            "find_code",
            {
                "pattern": "memcpy($DST, $SRC, $LEN)",
                "language": "c",
                "path": "/OSS_CRS_TARGET_SOURCE",
            },
        )
        assert res["isError"] is False
        text = res["content"][0]["text"]
        assert "Found 1 match(es)" in text
        assert "parser.c:1-1" in text
        assert "$DST='dst'" in text
        assert "--" in recorded[0]
        assert recorded[0][-1] == str(src.resolve())

    def test_find_code_empty_matches_on_exit_1(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(tmp_path))
        monkeypatch.setattr(
            srv.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""),
        )
        res = srv.execute_tool("find_code", {"pattern": "never_called()"})
        assert res["isError"] is False
        assert res["content"][0]["text"] == "No matches found."

    def test_find_code_by_rule_validates_yaml_and_injects_id(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(tmp_path))

        bad = srv.execute_tool("find_code_by_rule", {"yaml": "language: c\n"})
        assert bad["isError"] is True
        assert "rule" in bad["content"][0]["text"]

        recorded: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            recorded.append(cmd)
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        monkeypatch.setattr(srv.subprocess, "run", fake_run)
        ok = srv.execute_tool(
            "find_code_by_rule",
            {"yaml": "language: c\nrule:\n  pattern: gets($BUF)\n"},
        )
        assert ok["isError"] is False
        idx = recorded[0].index("--inline-rules")
        assert "id: inline-rule" in recorded[0][idx + 1]

    def test_timeout_returns_clean_tool_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        srv = _load_server_module()
        monkeypatch.setenv("OSS_CRS_TARGET_SOURCE", str(tmp_path))

        def raise_timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="ast-grep", timeout=30)

        monkeypatch.setattr(srv.subprocess, "run", raise_timeout)
        res = srv.execute_tool("find_code", {"pattern": "foo()"})
        assert res["isError"] is True
        assert "timed out" in res["content"][0]["text"]

    def test_dump_syntax_tree_runs_in_empty_dir(self, monkeypatch) -> None:
        srv = _load_server_module()
        recorded: list[tuple[list[str], str]] = []

        def fake_run(cmd, **kwargs):
            recorded.append((cmd, kwargs["cwd"]))
            return SimpleNamespace(returncode=0, stdout="", stderr="call_expression\n")

        monkeypatch.setattr(srv.subprocess, "run", fake_run)
        res = srv.execute_tool(
            "dump_syntax_tree", {"code": "foo(1)", "language": "c", "format": "cst"}
        )
        assert res["isError"] is False
        assert "call_expression" in res["content"][0]["text"]
        assert "--debug-query=cst" in recorded[0][0]


class TestMcpProtocolAndTransports:
    def test_health_and_streamable_http_lifecycle(self) -> None:
        srv = _load_server_module()
        client = TestClient(srv.app)

        assert client.get("/health").json() == {"status": "ok"}

        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            headers={"Host": "crs_bug_finding_claude_code_ast_grep:3101"},
        )
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == "2025-03-26"

        notif = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif.status_code == 202

        tools = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert tools.status_code == 200
        names = [t["name"] for t in tools.json()["result"]["tools"]]
        assert names == ["find_code", "find_code_by_rule", "dump_syntax_tree"]

        unknown_method = client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "resources/list"}
        )
        assert unknown_method.json()["error"]["code"] == -32601

        unknown_tool = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "nope", "arguments": {}},
            },
        )
        assert unknown_tool.json()["result"]["isError"] is True
