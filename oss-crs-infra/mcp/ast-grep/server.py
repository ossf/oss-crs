# SPDX-License-Identifier: MIT
"""Hardened ast-grep MCP server for OSS-CRS sidecars.

Exposes structural AST search and syntax-tree inspection tools over
``/OSS_CRS_TARGET_SOURCE`` via both MCP HTTP+SSE (``GET /sse`` +
``POST /messages``) and Streamable HTTP (``POST /mcp``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "oss-crs-ast-grep", "version": "0.1.0"}

DEFAULT_SOURCE_ROOT = "/OSS_CRS_TARGET_SOURCE"
SUBPROCESS_TIMEOUT = int(os.environ.get("AST_GREP_TIMEOUT", "30"))
DEFAULT_MAX_RESULTS = 50
MAX_RESULTS_CAP = 200
MAX_OUTPUT_CHARS = 64_000
SSE_KEEPALIVE_SECONDS = 15.0

TOOLS: list[dict[str, Any]] = [
    {
        "name": "find_code",
        "description": (
            "Search target source files using an ast-grep structural AST pattern "
            "(e.g. 'memcpy($DST, $SRC, $LEN)')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "ast-grep structural pattern to match.",
                },
                "language": {
                    "type": "string",
                    "description": "Optional target language (e.g. c, cpp, java, python, rust, go).",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory under /OSS_CRS_TARGET_SOURCE (default: root).",
                    "default": DEFAULT_SOURCE_ROOT,
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of matches to return (1-200).",
                    "default": DEFAULT_MAX_RESULTS,
                    "minimum": 1,
                    "maximum": MAX_RESULTS_CAP,
                },
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "find_code_by_rule",
        "description": (
            "Search target source files using an ast-grep YAML rule with relational "
            "constraints (rule, language, inside, has, not, follows)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "yaml": {
                    "type": "string",
                    "description": "ast-grep YAML rule document containing at least 'rule' and 'language'.",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory under /OSS_CRS_TARGET_SOURCE (default: root).",
                    "default": DEFAULT_SOURCE_ROOT,
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of matches to return (1-200).",
                    "default": DEFAULT_MAX_RESULTS,
                    "minimum": 1,
                    "maximum": MAX_RESULTS_CAP,
                },
            },
            "required": ["yaml"],
        },
    },
    {
        "name": "dump_syntax_tree",
        "description": (
            "Inspect how ast-grep / Tree-sitter parses a code snippet so you can "
            "write exact structural patterns and YAML rules."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Code snippet to parse.",
                },
                "language": {
                    "type": "string",
                    "description": "Language of the snippet (e.g. c, cpp, java, python).",
                },
                "format": {
                    "type": "string",
                    "enum": ["cst", "ast", "pattern"],
                    "default": "cst",
                    "description": "Tree dump format: cst, ast, or pattern.",
                },
            },
            "required": ["code", "language"],
        },
    },
]

app = FastAPI(title="oss-crs-ast-grep MCP Server")
_sessions: dict[str, asyncio.Queue[dict[str, Any]]] = {}


def get_source_root() -> Path:
    """Return the resolved target source root directory."""
    return Path(os.environ.get("OSS_CRS_TARGET_SOURCE", DEFAULT_SOURCE_ROOT)).resolve()


def _sg_binary() -> str:
    return shutil.which("ast-grep") or shutil.which("sg") or "ast-grep"


def _resolve_target_path(raw_path: str | None) -> Path:
    """Resolve and confine a user-supplied path inside ``OSS_CRS_TARGET_SOURCE``."""
    source_root = get_source_root()
    cleaned = (raw_path or "").strip()

    if not cleaned or cleaned in (".", DEFAULT_SOURCE_ROOT):
        candidate = source_root
    elif cleaned.startswith(f"{DEFAULT_SOURCE_ROOT}/"):
        rel = cleaned[len(DEFAULT_SOURCE_ROOT) + 1 :]
        candidate = source_root / rel
    elif Path(cleaned).is_absolute():
        candidate = Path(cleaned)
    else:
        candidate = source_root / cleaned

    resolved = candidate.resolve()
    if not resolved.is_relative_to(source_root):
        raise ValueError(f"Path {raw_path!r} escapes target source root {source_root}")
    if not resolved.exists():
        raise ValueError(f"Path does not exist under target source: {raw_path!r}")
    return resolved


def _clamp_max_results(value: Any) -> int:
    if value is None:
        return DEFAULT_MAX_RESULTS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"max_results must be an integer, got {type(value).__name__}")
    return max(1, min(value, MAX_RESULTS_CAP))


def _truncate_text(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n... [output truncated]"


def _run_sg(
    args: list[str],
    *,
    cwd: Path,
    timeout: int = SUBPROCESS_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_sg_binary(), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _format_matches(stdout: str, source_root: Path, max_results: int) -> str:
    matches: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            matches.append(item)

    if not matches:
        return "No matches found."

    total = len(matches)
    shown = matches[:max_results]
    lines: list[str] = [f"Found {total} match(es) (showing {len(shown)}):"]
    for match in shown:
        file_raw = str(match.get("file", ""))
        try:
            rel_file = str(Path(file_raw).resolve().relative_to(source_root))
        except (OSError, ValueError):
            rel_file = file_raw
        start_line = (
            match.get("range", {}).get("start", {}).get("line", 0) + 1
            if isinstance(match.get("range"), dict)
            else 1
        )
        end_line = (
            match.get("range", {}).get("end", {}).get("line", 0) + 1
            if isinstance(match.get("range"), dict)
            else start_line
        )
        snippet = str(match.get("text", "")).rstrip()
        lines.append(f"\n--- {rel_file}:{start_line}-{end_line} ---\n{snippet}")

        meta = match.get("metaVariables")
        if isinstance(meta, dict):
            single = meta.get("single")
            if isinstance(single, dict) and single:
                vars_fmt = ", ".join(
                    f"${k}={v.get('text', '')!r}"
                    for k, v in single.items()
                    if isinstance(v, dict)
                )
                if vars_fmt:
                    lines.append(f"metavars: {vars_fmt}")
    return _truncate_text("\n".join(lines))


def _tool_find_code(args: dict[str, Any]) -> str:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("'pattern' must be a non-empty string")
    language = args.get("language")
    if language is not None and not isinstance(language, str):
        raise ValueError("'language' must be a string")
    max_results = _clamp_max_results(args.get("max_results"))
    source_root = get_source_root()
    target = _resolve_target_path(args.get("path"))

    cmd = ["run", "--pattern", pattern, "--json=stream"]
    if language and language.strip():
        cmd.extend(["--lang", language.strip()])
    cmd.extend(["--", str(target)])

    proc = _run_sg(cmd, cwd=source_root)
    if proc.returncode not in (0, 1) or (proc.returncode == 1 and proc.stderr.strip()):
        err = (
            proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        )
        raise RuntimeError(f"ast-grep failed: {err}")
    return _format_matches(proc.stdout, source_root, max_results)


def _tool_find_code_by_rule(args: dict[str, Any]) -> str:
    raw_yaml = args.get("yaml")
    if not isinstance(raw_yaml, str) or not raw_yaml.strip():
        raise ValueError("'yaml' must be a non-empty YAML rule string")
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML rule: {exc}") from exc
    if not isinstance(parsed, dict) or "rule" not in parsed or "language" not in parsed:
        raise ValueError("YAML rule must be a mapping containing 'rule' and 'language'")

    if "id" not in parsed:
        parsed["id"] = "inline-rule"
    normalized_yaml = yaml.safe_dump(parsed, sort_keys=False)

    max_results = _clamp_max_results(args.get("max_results"))
    source_root = get_source_root()
    target = _resolve_target_path(args.get("path"))

    cmd = [
        "scan",
        "--inline-rules",
        normalized_yaml,
        "--json=stream",
        "--",
        str(target),
    ]
    proc = _run_sg(cmd, cwd=source_root)
    if proc.returncode not in (0, 1) or (proc.returncode == 1 and proc.stderr.strip()):
        err = (
            proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        )
        raise RuntimeError(f"ast-grep scan failed: {err}")
    return _format_matches(proc.stdout, source_root, max_results)


def _tool_dump_syntax_tree(args: dict[str, Any]) -> str:
    code = args.get("code")
    language = args.get("language")
    fmt = args.get("format", "cst")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("'code' must be a non-empty string")
    if not isinstance(language, str) or not language.strip():
        raise ValueError("'language' must be a non-empty string")
    if fmt not in ("cst", "ast", "pattern"):
        raise ValueError("'format' must be one of 'cst', 'ast', or 'pattern'")

    with tempfile.TemporaryDirectory() as empty_dir:
        cmd = [
            "run",
            "--pattern",
            code,
            "--lang",
            language.strip(),
            f"--debug-query={fmt}",
        ]
        proc = _run_sg(cmd, cwd=Path(empty_dir))

    combined = "\n".join(
        part for part in (proc.stdout.strip(), proc.stderr.strip()) if part
    )
    if proc.returncode not in (0, 1) and not combined:
        raise RuntimeError(f"ast-grep debug-query failed with exit {proc.returncode}")
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"ast-grep debug-query failed: {combined}")
    return _truncate_text(combined or "(empty syntax tree)")


def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute an MCP tool synchronously and return an MCP CallToolResult."""
    dispatch = {
        "find_code": _tool_find_code,
        "find_code_by_rule": _tool_find_code_by_rule,
        "dump_syntax_tree": _tool_dump_syntax_tree,
    }
    handler = dispatch.get(name)
    if handler is None:
        return {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        }
    try:
        output = handler(arguments)
        return {"content": [{"type": "text", "text": output}], "isError": False}
    except subprocess.TimeoutExpired:
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"ast-grep timed out after {SUBPROCESS_TIMEOUT}s",
                }
            ],
            "isError": True,
        }
    except (ValueError, RuntimeError, OSError) as exc:
        return {
            "content": [{"type": "text", "text": str(exc)}],
            "isError": True,
        }


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


async def handle_jsonrpc_message(msg: Any) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request or notification."""
    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request")

    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Missing method")
    if not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "params must be an object")

    # Notifications have no 'id' (or start with notifications/) and expect no reply.
    if req_id is None or method.startswith("notifications/"):
        return None

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(arguments, dict):
            return _jsonrpc_error(
                req_id,
                -32602,
                "tools/call requires string 'name' and object 'arguments'",
            )
        result = await asyncio.to_thread(execute_tool, tool_name, arguments)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe."""
    return {"status": "ok"}


@app.get("/sse")
async def sse_endpoint(request: Request) -> StreamingResponse:
    """MCP 2024-11-05 HTTP+SSE transport stream."""
    session_id = uuid.uuid4().hex
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    _sessions[session_id] = queue

    async def event_stream() -> AsyncIterator[str]:
        try:
            yield f"event: endpoint\ndata: /messages?session_id={session_id}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(
                        queue.get(), timeout=SSE_KEEPALIVE_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: message\ndata: {json.dumps(msg)}\n\n"
        finally:
            _sessions.pop(session_id, None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/messages")
async def messages_endpoint(
    request: Request,
    session_id: str = Query(...),
) -> Response:
    """Receive JSON-RPC messages for an active SSE session."""
    queue = _sessions.get(session_id)
    if queue is None:
        raise HTTPException(status_code=404, detail="Unknown or expired SSE session")
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc

    if isinstance(payload, list):
        for item in payload:
            reply = await handle_jsonrpc_message(item)
            if reply is not None:
                await queue.put(reply)
    else:
        reply = await handle_jsonrpc_message(payload)
        if reply is not None:
            await queue.put(reply)
    return Response(status_code=202, content="Accepted")


@app.post("/mcp")
async def streamable_http_endpoint(request: Request) -> Response:
    """MCP 2025-03-26 Streamable HTTP endpoint."""
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc

    if isinstance(payload, list):
        replies: list[dict[str, Any]] = []
        for item in payload:
            reply = await handle_jsonrpc_message(item)
            if reply is not None:
                replies.append(reply)
        if not replies:
            return Response(status_code=202)
        return JSONResponse(replies)

    reply = await handle_jsonrpc_message(payload)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


if __name__ == "__main__":
    host = os.environ.get("MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("MCP_PORT", "3101"))
    uvicorn.run(app, host=host, port=port, log_level="info")
