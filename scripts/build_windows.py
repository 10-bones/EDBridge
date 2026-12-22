"""Build a standalone Windows release zip (EDBridge-win64.zip) using PyInstaller.

Prerequisites:
    1. Build the Web Studio frontend: ``cd web && npm install && npm run build``
    2. Install PyInstaller in your dev venv: ``pip install pyinstaller``
    3. Run: ``python scripts/build_windows.py``

Note on licensing: PyInstaller is GPL-2.0 with the PyInstaller Bootloader
Exception, which explicitly permits distributing bundled executables under MIT.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "src" / "edbridge" / "interfaces" / "http" / "static"
BUILTIN_SKILLS_DIR = ROOT / "src" / "edbridge" / "ai" / "builtin_skills"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
OUT_ZIP = ROOT / "dist" / "EDBridge-win64.zip"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build standalone Windows EDBridge-win64.zip")
    parser.add_argument(
        "--allow-missing-ui",
        action="store_true",
        help=(
            "Allow packaging without a built Web Studio bundle in "
            "src/edbridge/interfaces/http/static/."
        ),
    )
    args = parser.parse_args(argv)

    if not (STATIC_DIR / "index.html").is_file():
        if not args.allow_missing_ui:
            raise SystemExit(
                "ERROR: Web Studio static build not found at "
                f"{STATIC_DIR / 'index.html'}. Run 'npm ci && npm run build' inside web/ first "
                "(or pass --allow-missing-ui for headless dev builds)."
            )
        print("Warning: Web Studio static build not found (--allow-missing-ui set).")

    sep = ";" if os.name == "nt" else ":"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        "edbridge",
        "--collect-submodules",
        "edbridge",
        "--collect-data",
        "tzdata",
    ]
    if STATIC_DIR.is_dir():
        cmd.extend(["--add-data", f"{STATIC_DIR}{sep}edbridge/interfaces/http/static"])
    if BUILTIN_SKILLS_DIR.is_dir():
        cmd.extend(["--add-data", f"{BUILTIN_SKILLS_DIR}{sep}edbridge/ai/builtin_skills"])
    cmd.append(str(ROOT / "src" / "edbridge" / "launcher.py"))

    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=ROOT, check=True)

    # Also build EDBridge_EDMC.zip
    edmc_script = ROOT / "scripts" / "package_edmc.py"
    subprocess.run([sys.executable, str(edmc_script)], cwd=ROOT, check=True)

    bundle_dir = DIST_DIR / "edbridge"
    for extra in ("config.example.yaml", ".env.example", "LICENSE", "README.md"):
        src = ROOT / extra
        if src.is_file():
            shutil.copy2(src, bundle_dir / extra)
    (bundle_dir / "plugins").mkdir(exist_ok=True)
    packs_dest = bundle_dir / "packs"
    packs_dest.mkdir(exist_ok=True)
    elite_pack_src = ROOT / "packages" / "edbridge-elite" / "src" / "edbridge_elite" / "pack"
    if elite_pack_src.is_dir():
        elite_pack_dest = packs_dest / "elite_dangerous"
        if elite_pack_dest.exists():
            shutil.rmtree(elite_pack_dest)
        shutil.copytree(
            elite_pack_src,
            elite_pack_dest,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    edmc_zip = ROOT / "EDBridge.zip"
    if edmc_zip.is_file():
        shutil.copy2(edmc_zip, bundle_dir / "EDBridge_EDMC.zip")

    with zipfile.ZipFile(OUT_ZIP, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Ensure empty extension directories exist in the archive
        for empty_dir in ("EDBridge/plugins/", "EDBridge/packs/"):
            zf.writestr(zipfile.ZipInfo(empty_dir), "")
        for path in sorted(bundle_dir.rglob("*")):
            if path.is_file():
                arcname = (Path("EDBridge") / path.relative_to(bundle_dir)).as_posix()
                zf.write(path, arcname)

    print(f"Release archive ready: {OUT_ZIP}")


if __name__ == "__main__":
    main()
