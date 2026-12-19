#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(dirname "${BASH_SOURCE[0]}")"
export DEBIAN_FRONTEND=noninteractive

# Parse install mode (default: --all)
INSTALL_CLI=false
INSTALL_PYTHON=false
if [ $# -eq 0 ]; then
  INSTALL_CLI=true
  INSTALL_PYTHON=true
fi
for arg in "$@"; do
  case "$arg" in
    --all)    INSTALL_CLI=true; INSTALL_PYTHON=true ;;
    --cli)    INSTALL_CLI=true ;;
    --python) INSTALL_PYTHON=true ;;
    *)        echo "Unknown option: $arg (expected --all, --cli, --python)" >&2; exit 1 ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi

if [ -f "$HOME/.local/bin/env" ]; then
  # shellcheck source=/dev/null
  source "$HOME/.local/bin/env"
fi
export PATH="$HOME/.local/bin:$PATH"

# Install runtime dependency required by libCRS copy helpers.
apt-get update
apt-get install -y --no-install-recommends rsync

if [ "$INSTALL_CLI" = true ]; then
  # Install as CLI tool (isolated venv for the entry point)
  uv tool install "$SCRIPT_DIR" --force

  if [ ! -x "$HOME/.local/bin/libCRS" ]; then
    echo "libCRS binary missing after uv tool install: $HOME/.local/bin/libCRS" >&2
    exit 1
  fi

  ln -sf "$HOME/.local/bin/libCRS" /usr/local/bin/libCRS
  command -v libCRS >/dev/null
fi

if [ "$INSTALL_PYTHON" = true ]; then
  # Install as importable package for Python API consumers
  # Ubuntu 24.04 marks the system Python as externally managed (PEP 668);
  # this runs in a build container, so installing into it is intended.
  uv pip install --system --break-system-packages "$SCRIPT_DIR"
fi
