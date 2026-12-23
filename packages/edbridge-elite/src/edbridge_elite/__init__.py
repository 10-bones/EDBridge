"""Official Elite Dangerous Bridge Pack entry point."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from edbridge.core.interfaces import BridgePlugin


def get_pack_dir() -> Path:
    """Return the root directory containing ``bridge-pack.yaml``."""
    return Path(__file__).resolve().parent / "pack"


def get_plugins() -> list[BridgePlugin]:
    """Return fresh instances of the 4 Elite Dangerous Bridge Pack plugins."""
    from edbridge.core.packs import LoadedPack, load_pack_manifest, load_pack_plugin_classes

    pack_dir = get_pack_dir()
    loaded = LoadedPack(
        manifest=load_pack_manifest(pack_dir),
        root_dir=pack_dir,
        source="entrypoint",
    )
    return [cls() for cls in load_pack_plugin_classes(loaded)]
