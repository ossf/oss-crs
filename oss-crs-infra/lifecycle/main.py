# SPDX-License-Identifier: MIT
"""Lifecycle sidecar: signals when all watched CRS containers have exited.

Monitors Docker container events for a set of Compose services and writes
a ready signal to the exchange directory once every watched service has
stopped.  This lets an ensemble CRS know that no more artifacts will arrive.

NOTE: This implementation relies heavily on the Docker Engine API (container
events via /var/run/docker.sock).  To support other platforms (e.g. Kubernetes),
the monitoring logic can be rewritten against their native APIs (e.g. Pod watch)
and selected at runtime via an environment variable such as LIFECYCLE_BACKEND.
"""

import json
import logging
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

import docker

EXCHANGE_ROOT = Path("/OSS_CRS_EXCHANGE_DIR")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [lifecycle] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("lifecycle")


def _write_ready(exit_info: dict) -> None:
    """Atomically write the ready signal file to the exchange status directory."""
    status_dir = EXCHANGE_ROOT / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    ready_path = status_dir / "ready"
    payload = json.dumps(exit_info, indent=2) + "\n"
    fd, tmp_path = tempfile.mkstemp(dir=str(status_dir), prefix=".ready.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, ready_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    log.info("wrote ready signal to %s", ready_path)


def _close_event_stream(stream) -> None:
    """Close a Docker event stream if supported, ignoring shutdown-race errors."""
    close = getattr(stream, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def main() -> None:
    compose_project = os.environ.get("COMPOSE_PROJECT", "")
    watch_raw = os.environ.get("WATCH_SERVICES", "")

    if not compose_project:
        log.error("COMPOSE_PROJECT not set")
        sys.exit(1)

    watch_services = {s.strip() for s in watch_raw.split(",") if s.strip()}
    if not watch_services:
        log.info("WATCH_SERVICES is empty, nothing to watch — exiting")
        return

    log.info(
        "watching %d service(s): %s",
        len(watch_services),
        ", ".join(sorted(watch_services)),
    )

    client = docker.from_env()

    remaining = set(watch_services)
    exit_info: dict[str, dict] = {}

    shutdown_requested = False
    event_stream = None

    def _shutdown(signum, _frame):
        nonlocal shutdown_requested
        log.info("received signal %d, shutting down", signum)
        shutdown_requested = True
        if event_stream is not None:
            _close_event_stream(event_stream)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # Record timestamp before checking current state to avoid race condition:
    # any container that exits between this timestamp and the event listener
    # will be caught by the `since` parameter on the event stream.
    start_time = int(time.time())

    # Check already-exited containers
    try:
        containers = client.containers.list(
            all=True,
            filters={
                "label": f"com.docker.compose.project={compose_project}",
            },
        )
        for container in containers:
            service = container.labels.get("com.docker.compose.service", "")
            if service in remaining and container.status in ("exited", "dead"):
                exit_code = container.attrs.get("State", {}).get("ExitCode", -1)
                exit_info[service] = {
                    "exit_code": exit_code,
                    "status": container.status,
                }
                remaining.discard(service)
                log.info("service %s already exited (code=%s)", service, exit_code)
    except Exception:
        log.exception("failed to list containers, will rely on events")

    if not remaining:
        log.info("all watched services already exited")
        _write_ready(exit_info)
        return

    log.info(
        "waiting for %d service(s): %s",
        len(remaining),
        ", ".join(sorted(remaining)),
    )

    if shutdown_requested:
        log.warning(
            "exiting before listening with %d service(s) still running: %s",
            len(remaining),
            ", ".join(sorted(remaining)),
        )
        return

    # Listen for container die events
    try:
        event_stream = client.events(
            decode=True,
            since=start_time,
            filters={
                "event": "die",
                "label": f"com.docker.compose.project={compose_project}",
            },
        )
        if shutdown_requested:
            return
        for event in event_stream:
            if shutdown_requested:
                break

            attrs = event.get("Actor", {}).get("Attributes", {})
            service = attrs.get("com.docker.compose.service", "")
            if service in remaining:
                raw_code = attrs.get("exitCode", "unknown")
                exit_code = int(raw_code) if str(raw_code).isdigit() else -1
                exit_info[service] = {
                    "exit_code": exit_code,
                    "status": "exited",
                }
                remaining.discard(service)
                log.info(
                    "service %s exited (code=%s), %d remaining",
                    service,
                    exit_code,
                    len(remaining),
                )

                if not remaining:
                    break
    except Exception:
        if shutdown_requested:
            log.info("event stream closed during shutdown")
        else:
            log.exception("event stream error")
    finally:
        if event_stream is not None:
            _close_event_stream(event_stream)
            event_stream = None

    if not remaining:
        _write_ready(exit_info)
    else:
        log.warning(
            "exiting with %d service(s) still running: %s",
            len(remaining),
            ", ".join(sorted(remaining)),
        )


if __name__ == "__main__":
    main()
