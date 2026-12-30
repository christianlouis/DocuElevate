#!/usr/bin/env python3
"""Draw the logos of the storage services for the iPhone app from the ones of the web interface.

The app has no SVG support, so it uses pictures. Run this after a change to ``frontend/templates/next/_brands.html``
(needs Playwright; ``CHROMIUM`` names another browser file) and list a new logo in ``mobile/src/components/ServiceLogo.tsx``.
"""

import os
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "mobile" / "assets" / "services"
SIZE = 24  # points; the app draws them at this size or smaller


def logos() -> dict[str, str]:
    """Return the SVG of every service with a logo, by its key."""
    templates = Environment(loader=FileSystemLoader(ROOT / "frontend" / "templates"), autoescape=True)
    module = templates.get_template("next/_brands.html").module
    drawn = {key: re.search(r"<svg.*</svg>", str(module.brand(key)), re.S) for key in module.BRANDS}
    return {key: found.group() for key, found in drawn.items() if found}


def main() -> None:
    """Write every logo in the three sizes React Native picks from."""
    from playwright.sync_api import sync_playwright

    TARGET.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
        for scale in (1, 2, 3):
            page = browser.new_page(viewport={"width": SIZE, "height": SIZE}, device_scale_factor=scale)
            for key, svg in logos().items():
                page.set_content(
                    f"<style>*{{margin:0}}svg{{display:block;width:{SIZE}px;height:{SIZE}px}}</style>{svg}"
                )
                name = f"{key}.png" if scale == 1 else f"{key}@{scale}x.png"
                page.screenshot(path=str(TARGET / name), omit_background=True)
        browser.close()


if __name__ == "__main__":
    main()
