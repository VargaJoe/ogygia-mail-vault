"""Regenerate the committed social card with optional Playwright and local Edge.

Normal website builds copy the PNG and need neither Python nor a browser.
"""
import base64
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "website" / "assets" / "ogygia-social-preview.png"


def data_url(path: Path, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def main() -> None:
    logo = data_url(ROOT / "ogygia/static/brand/ogygia-lockup.svg", "image/svg+xml")
    font = data_url(ROOT / "docs/branding/fonts/Outfit.ttf", "font/ttf")
    html = f"""<!doctype html><html><head><style>
      @font-face {{font-family:Outfit;src:url('{font}');font-weight:100 900}}
      * {{box-sizing:border-box}}
      html,body {{margin:0;width:1200px;height:630px;overflow:hidden}}
      body {{background:radial-gradient(ellipse at 80% 0%,#182b59 0,transparent 65%),#0b1020;
             color:#d5def0;font-family:Outfit,sans-serif}}
      main {{position:absolute;inset:36px;border:1px solid #29395c;border-radius:28px;
             display:flex;flex-direction:column;align-items:center;justify-content:center;gap:46px}}
      img {{display:block;width:920px;height:auto}}
      p {{margin:0;font-size:38px;font-weight:400;letter-spacing:1px}}
      .accent {{position:absolute;bottom:0;left:160px;right:160px;height:4px;
                background:linear-gradient(90deg,transparent,#5c8cff,transparent)}}
    </style></head><body><main><img src="{logo}" alt="Ogygia Mail Vault">
    <p>Your mail. Your own place.</p><div class="accent"></div></main></body></html>"""
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 630}, device_scale_factor=1)
            page.set_content(html)
            page.evaluate("document.fonts.ready")
            page.locator("img").evaluate("image => image.decode()")
            page.screenshot(path=str(OUTPUT), type="png", animations="disabled")
        finally:
            browser.close()
    print(f"Generated {OUTPUT.relative_to(ROOT)} (1200 x 630).")


if __name__ == "__main__":
    main()
