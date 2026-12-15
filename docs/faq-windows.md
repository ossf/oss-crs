# Running oss-crs on Windows (WSL2 + Docker Desktop)

`oss-crs` does not run under native Windows Python. `oss_crs/src/target.py`
imports `fcntl`, which only exists on POSIX systems, so `uv run oss-crs --help`
from PowerShell or Git Bash stops with
`ModuleNotFoundError: No module named 'fcntl'`. The unit test suite fails at
collection with the same error.
Use WSL2 instead. The steps below were tested on Windows 11 with WSL 2.6.3,
Ubuntu 26.04 and Docker Desktop 29.1.3 (WSL2 backend).

## 1. Use a WSL2 distribution with Docker Desktop integration

In Docker Desktop, open **Settings > Resources > WSL integration** and enable
your distribution. Inside WSL, check that `docker` talks to Docker Desktop:

```bash
docker info --format '{{.Name}} {{.NCPU}} CPUs {{.MemTotal}} bytes'
# docker-desktop 12 CPUs ...
```

## 2. Install uv inside WSL

A Windows `uv.exe` on your `PATH` is not enough, because the project has to
run under Linux Python:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 3. Clone into the WSL filesystem, not /mnt/c

Clone `oss-crs` and `oss-fuzz` under your WSL home directory (for example
`~/oss-crs`). Do not clone them into a Windows folder reached through `/mnt/c`.
Access to `/mnt/c` goes through a network filesystem and is much slower. A
`git clone` from a OneDrive-synced folder on `/mnt/c` was still running after
several minutes, while a fresh clone from GitHub into `~` finished quickly.
Workdirs under `.oss-crs-workdir` also hold many small files.

```bash
cd ~
git clone https://github.com/ossf/oss-crs.git
cd oss-crs
uv sync --dev
uv run pytest -m "not integration" oss_crs   # unit tests pass here
```

## 4. Fit cpuset and memory to Docker Desktop

Docker Desktop runs containers in its own VM. The CPUs and memory available
are the ones Docker Desktop reports (`docker info`), not the full host. The
example compose files assume large machines, for example `memory: "16G"` per
entry and `cpuset: "4-15"` with `memory: "48G"` in `example/test-local`.
On a laptop, write a smaller compose file whose `cpuset` values exist in the
VM and whose memory caps add up to less than the VM total:

```yaml
run_env: local
docker_registry: local
oss_crs_infra:
  cpuset: "0-1"
  memory: "2G"
crs-libfuzzer:
  cpuset: "2-5"
  memory: "3G"
```

By default WSL2 gets about half of the host RAM. The base images used by
`build-target` (for example `gcr.io/oss-fuzz-base/base-builder`) are large, and
extracting them takes several minutes. If you have RAM to spare, raise the
limit in `%UserProfile%\.wslconfig` (`[wsl2]` section, `memory=...`) and run
`wsl --shutdown` before starting Docker Desktop again.

## 5. Reaching a model server on the Windows host

[LLM Providers](llm-providers.md) uses the `docker0` address `172.17.0.1` to
reach a model server on the same machine. Under Docker Desktop that address
belongs to Docker's VM, not to Windows, and the connection is refused. Use
`host.docker.internal` instead. For example, with Ollama running on Windows:

```bash
docker run --rm curlimages/curl -sS http://host.docker.internal:11434/api/tags   # lists models
docker run --rm curlimages/curl -sS http://172.17.0.1:11434/api/tags             # connection refused
```

In the LiteLLM config, set `api_base: http://host.docker.internal:11434/v1`.
