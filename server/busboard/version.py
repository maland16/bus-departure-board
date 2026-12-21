"""The version this server runs: deploy.sh writes it to VERSION next to the package, from the newest
server-vX.Y.Z tag (tools/version.sh, docs/versioning.md), because the host has no git checkout.
Read once, at startup, so it's the version of the running code."""

from __future__ import annotations

from pathlib import Path

VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def read_version(path: Path = VERSION_FILE) -> str:
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"  # not deployed by deploy.sh, e.g. run from a checkout


VERSION = read_version()
