#!/usr/bin/env python3
"""Render the app icon and the extension icons from their SVG sources.

    Resources/AppIcon.svg     -> Resources/AppIcon.icns, Resources/icon_1024.png
    extension/icons/icon.svg  -> extension/icons/icon{16,32,48,128}.png

The results are checked in; run this only after changing a source:
    python3 scripts/make_icon.py
Needs cairosvg (with the cairo library) and iconutil (macOS).
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import cairosvg

ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ROOT / "Resources"
EXTENSION = ROOT / "extension" / "icons"


def render(source: Path, target: Path, size: int) -> None:
    cairosvg.svg2png(url=str(source), write_to=str(target), output_width=size, output_height=size)


def main() -> None:
    app = RESOURCES / "AppIcon.svg"
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "AppIcon.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            render(app, iconset / f"icon_{size}x{size}.png", size)
            render(app, iconset / f"icon_{size}x{size}@2x.png", size * 2)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(RESOURCES / "AppIcon.icns")], check=True)
    render(app, RESOURCES / "icon_1024.png", 1024)
    for size in (16, 32, 48, 128):
        render(EXTENSION / "icon.svg", EXTENSION / f"icon{size}.png", size)


if __name__ == "__main__":
    main()
