"""Reference non-gaming DevOps & Service Ops Bridge Pack entry point."""

from __future__ import annotations

from pathlib import Path


def get_pack_dir() -> Path:
    """Return the root directory containing ``bridge-pack.yaml``."""
    return Path(__file__).resolve().parent / "pack"
