"""
Generates the installable app's icons and iPhone launch screens from the Vasco logo (react-app/public/favicon.svg),
with a headless Chrome or Edge (sound muted). Run once after changing the logo; the PNGs are committed.

    python -I scripts/make_pwa_icons.py [--browser PATH]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(ROOT, "react-app", "public")
OUT_DIR = os.path.join(PUBLIC, "icons")
BACKGROUND = "#06060b"
# Same order and sizes as backend/pwa.py STARTUP_IMAGES (CSS width, CSS height, pixel ratio).
STARTUP_IMAGES = [(390, 844, 3), (375, 812, 3), (393, 852, 3), (430, 932, 3), (375, 667, 2)]

CANDIDATES = [
    os.getenv("BROWSER_PATH", ""),
    shutil.which("google-chrome") or "", shutil.which("chromium") or "", shutil.which("chromium-browser") or "",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_browser(explicit: str = "") -> str:
    for path in [explicit, *CANDIDATES]:
        if path and os.path.isfile(path):
            return path
    sys.exit("No Chrome/Edge found (use --browser or BROWSER_PATH).")


def targets():
    """(file name, width, height, logo size in px). Icons are full-bleed: iOS paints transparency black."""
    items = [("icon-192.png", 192, 192, round(192 * 0.60)), ("icon-512.png", 512, 512, round(512 * 0.60)),
             ("apple-touch-icon.png", 180, 180, round(180 * 0.60)),
             ("icon-maskable-512.png", 512, 512, round(512 * 0.45))]  # inside the 80 % safe circle
    for w, h, dpr in STARTUP_IMAGES:
        W, H = w * dpr, h * dpr
        items.append((f"splash-{W}x{H}.png", W, H, round(W * 0.28)))
    return items


def render(browser: str, svg: str, width: int, height: int, logo: int, out: str, profile: str) -> None:
    page = (f"<!doctype html><html><head><meta charset='utf-8'><style>"
            f"html,body{{margin:0;width:{width}px;height:{height}px;background:{BACKGROUND};overflow:hidden}}"
            f"body{{display:flex;align-items:center;justify-content:center}}"
            f"svg{{width:{logo}px;height:{logo}px;display:block}}</style></head><body>{svg}</body></html>")
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
        f.write(page)
        html_path = f.name
    try:
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--mute-audio", "--hide-scrollbars",
                        "--force-device-scale-factor=1", f"--window-size={width},{height}",
                        f"--user-data-dir={profile}", f"--screenshot={out}", "file:///" + html_path.replace("\\", "/")],
                       check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        os.unlink(html_path)
    with Image.open(out) as img:
        if img.size != (width, height):
            raise SystemExit(f"{out}: got {img.size}, expected {(width, height)}")
        rgb = img.convert("RGB")
    rgb.save(out, optimize=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", default="")
    args = parser.parse_args()
    browser = find_browser(args.browser)
    with open(os.path.join(PUBLIC, "favicon.svg"), encoding="utf-8") as f:
        svg = f.read()
    os.makedirs(OUT_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory() as profile:
        for name, width, height, logo in targets():
            out = os.path.join(OUT_DIR, name)
            render(browser, svg, width, height, logo, out, profile)
            print(out)


if __name__ == "__main__":
    main()
