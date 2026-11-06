"""Generate ScriptPlayground's app icon (assets/icon.ico + icon.png + static/icon.svg).

Run after changing the design below:

    python -X utf8 scripts/make_icon.py

The design is drawn with Pillow primitives at 1024px, then downscaled into a
multi-size Windows .ico (16-256 px) plus PNG and a matching vector SVG.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
STATIC = ROOT / "static"

BRAND = (139, 92, 246)      # violet-500: ScriptPlayground purple
BRAND_DARK = (109, 40, 217) # violet-700 for the gradient edge
WHITE = (255, 255, 255, 255)

SIZE = 1024
CORNER = 220  # squircle-ish rounding, matches the Discord app style


def _rounded_gradient_base() -> Image.Image:
    """Blurple rounded square with a subtle vertical two-tone gradient."""
    strip = Image.new("RGB", (1, SIZE))
    top, bottom = BRAND, BRAND_DARK
    for y in range(SIZE):
        t = y / (SIZE - 1)
        color = tuple(round(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        strip.putpixel((0, y), color)
    gradient = strip.resize((SIZE, SIZE))
    mask = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=CORNER, fill=255)
    base = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    base.paste(gradient, (0, 0), mask)
    return base


def draw_icon(small: bool = False) -> Image.Image:
    """The ScriptPlayground mark: a chat bubble wrapping a code glyph `</>`.

    Bold strokes and no decorative detail: the mark must survive 16x16.
    ``small`` fattens every stroke for the 16/24px ICO frames, where the
    master's proportions blur. Swap the drawing to redesign, then re-run.
    """
    image = _rounded_gradient_base()
    draw = ImageDraw.Draw(image)

    if small:
        # 16/24px variant: same silhouette, ~1.5x stroke weight, larger glyph.
        draw.rounded_rectangle([138, 220, 886, 760], radius=150, outline=WHITE, width=104)
        draw.polygon([(300, 748), (300, 916), (464, 748)], fill=WHITE)
        stroke = 96
        left = [(368, 416), (262, 500), (368, 584)]
        right = [(656, 416), (762, 500), (656, 584)]
        slash = [(556, 384), (468, 612)]
    else:
        draw.rounded_rectangle([118, 190, 906, 778], radius=150, outline=WHITE, width=72)
        draw.polygon([(286, 762), (286, 936), (462, 762)], fill=WHITE)
        stroke = 64
        left = [(340, 402), (238, 496), (340, 590)]
        right = [(684, 402), (786, 496), (684, 590)]
        slash = [(568, 366), (462, 622)]

    for points in (left, right):
        draw.line(points, fill=WHITE, width=stroke, joint="curve")
    for point in (left[0], left[2], right[0], right[2]):
        radius = stroke // 2
        x, y = point
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=WHITE)
    draw.line(slash, fill=WHITE, width=stroke)

    return image


def main() -> None:
    ASSETS.mkdir(exist_ok=True)
    STATIC.mkdir(exist_ok=True)
    master = draw_icon()
    small = draw_icon(small=True)

    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    frames = {size: (small if size <= 24 else master).resize((size, size), Image.LANCZOS)
              for size, _ in ico_sizes}
    frames[256].save(
        ASSETS / "icon.ico", format="ICO", sizes=ico_sizes,
        append_images=[frames[s] for s, _ in ico_sizes[:-1]],
    )
    master.resize((512, 512), Image.LANCZOS).save(ASSETS / "icon.png", format="PNG")
    master.resize((64, 64), Image.LANCZOS).save(STATIC / "icon.png", format="PNG")

    (ASSETS / "icon.svg").write_text(SVG, encoding="utf-8")
    print("wrote assets/icon.ico (16-256px), assets/icon.png, assets/icon.svg, static/icon.png")


SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 1024 1024">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#8B5CF6"/>
      <stop offset="1" stop-color="#6D28D9"/>
    </linearGradient>
  </defs>
  <rect width="1024" height="1024" rx="220" fill="url(#g)"/>
  <rect x="118" y="190" width="788" height="588" rx="150" fill="none" stroke="#fff" stroke-width="72"/>
  <path d="M286 762 L286 936 L462 762 Z" fill="#fff"/>
  <g stroke="#fff" stroke-width="64" fill="none" stroke-linecap="round" stroke-linejoin="round">
    <path d="M340 402 L238 496 L340 590"/>
    <path d="M684 402 L786 496 L684 590"/>
    <path d="M568 366 L462 622"/>
  </g>
</svg>
"""


if __name__ == "__main__":
    main()
