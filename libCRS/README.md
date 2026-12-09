# libCRS

A Python CLI library installed in every CRS container. It provides a uniform interface for CRS containers to interact with the OSS-CRS infrastructure - managing build outputs, exchanging data (seeds, PoVs, patches), sharing files between containers, communicating with builder sidecars, and resolving service endpoints.

## Installation

```dockerfile
COPY --from=libcrs . /opt/libCRS
RUN /opt/libCRS/install.sh
```

By default (no flags, or `--all`) this installs both the CLI and the Python library. Use `--cli` or `--python` to install only one:

```dockerfile
RUN /opt/libCRS/install.sh --cli     # CLI entry point only
RUN /opt/libCRS/install.sh --python  # importable Python library only
```

### Offline install (`oss-crs-deps`)

`install.sh` needs network access (it downloads `uv` and Python packages). For
fully offline builds, use the `oss-crs-deps` image — built once during
`oss-crs prepare` — instead:

For the `libCRS` CLI (self-contained Nix closure):

```dockerfile
COPY --from=oss-crs-deps /nix/store /nix/store
COPY --from=oss-crs-deps /usr/local/bin/libCRS /usr/local/bin/libCRS
```

For the `libCRS` Python API (offline wheelhouse, compatible with any Python >= 3.10 interpreter):

```dockerfile
COPY --from=oss-crs-deps /wheelhouse /tmp/libcrs-wheelhouse
RUN pip install --no-index --find-links=/tmp/libcrs-wheelhouse libcrs \
 && rm -rf /tmp/libcrs-wheelhouse
```

See [Offline install via `oss-crs-deps`](../docs/design/libCRS.md) for details.

## Commands

| Category | Commands |
|---|---|
| Build output | `submit-build-output`, `download-build-output`, `download-source`, `skip-build-output` |
| Data exchange | `register-submit-dir`, `register-fetch-dir`, `submit`, `fetch` |
| Shared filesystem | `register-shared-dir` |
| Log persistence | `register-log-dir` |
| Builder sidecar | `apply-patch-build`, `run-pov`, `apply-patch-test` |
| Service discovery | `get-service-domain` |
| MCP tools | `mcp list`, `mcp describe`, `mcp call` |

## Documentation

- [Full CLI reference and design](../docs/design/libCRS.md)
- [MCP server configuration](../docs/config/mcp.md) - expose tool servers through the internal LiteLLM gateway
- [CRS Development Guide](../docs/crs-development-guide.md) - how to use libCRS in your CRS
- [Builder README](../builder/README.md) - builder sidecar API details
