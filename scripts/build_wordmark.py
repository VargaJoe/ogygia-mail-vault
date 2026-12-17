"""Regenerate the outlined Ogygia lockup; optional fontTools, no runtime fonts."""
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

ROOT = Path(__file__).resolve().parents[1]
BRAND = ROOT / "ogygia" / "static" / "brand"
FONT = ROOT / "docs" / "branding" / "fonts" / "Outfit.ttf"


def outlines(text: str, weight: int, tracking: float = 0) -> tuple[str, float]:
    font = instantiateVariableFont(TTFont(FONT), {"wght": weight})
    glyphs, cmap = font.getGlyphSet(), font.getBestCmap()
    pen, offset = SVGPathPen(glyphs), 0.0
    for character in text:
        glyph = glyphs[cmap[ord(character)]]
        glyph.draw(TransformPen(pen, (1, 0, 0, 1, offset, 0)))
        offset += glyph.width + tracking
    return pen.getCommands(), offset - tracking


def main() -> None:
    mark = (BRAND / "ogygia-mark.svg").read_text(encoding="utf-8")
    inner = mark.split(">", 1)[1].rsplit("</svg>", 1)[0]
    title, title_width = outlines("Ogygia", 700)
    subtitle, subtitle_width = outlines("MAIL VAULT", 400, tracking=160)
    title_scale = 588 / title_width
    subtitle_scale = 252 / subtitle_width
    # Match the approved board: folded O, geometric wordmark, right-aligned strapline.
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 900 256" fill="none">
  <title>Ogygia Mail Vault</title>
  <desc>Approved folded O and envelope mark with outlined Ogygia / MAIL VAULT wordmark.</desc>
  <g transform="scale(.5)">{inner}</g>
  <path fill="#FFFFFF" transform="translate(294 173) scale({title_scale:.8f} {-title_scale:.8f})" d="{title}"/>
  <path fill="#98ABC9" transform="translate(630 252) scale({subtitle_scale:.8f} {-subtitle_scale:.8f})" d="{subtitle}"/>
</svg>
'''
    (BRAND / "ogygia-lockup.svg").write_text(svg, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
