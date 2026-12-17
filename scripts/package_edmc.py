"""Build a clean, distributable EDBridge.zip archive for EDMarketConnector."""

from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "edmc_plugin" / "EDBridge"
OUT_ZIP = ROOT / "EDBridge.zip"

EXCLUDE_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".log"}


def build_zip(out_path: Path = OUT_ZIP) -> Path:
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(SRC_DIR.rglob("*")):
            if path.is_dir():
                continue
            if any(part in EXCLUDE_NAMES for part in path.parts):
                continue
            if path.suffix in EXCLUDE_SUFFIXES:
                continue
            arcname = Path("EDBridge") / path.relative_to(SRC_DIR)
            zf.write(path, arcname)
        license_file = ROOT / "LICENSE"
        if license_file.is_file():
            zf.write(license_file, Path("EDBridge") / "LICENSE")
    return out_path


if __name__ == "__main__":
    result = build_zip()
    print(f"Created {result}")
