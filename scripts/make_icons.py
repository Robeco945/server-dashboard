"""Generate the dashboard icon set from one simple design."""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
STATIC.mkdir(exist_ok=True)

BG = "#1f4a42"
CREAM = "#f6f2ea"
SAGE = "#cfe0d7"
ACCENT = "#5eead4"

SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
  <rect width="100" height="100" rx="22" fill="#1f4a42"/>
  <rect x="24" y="24" width="52" height="12" rx="6" fill="#f6f2ea"/>
  <rect x="24" y="44" width="52" height="12" rx="6" fill="#cfe0d7"/>
  <rect x="24" y="64" width="52" height="12" rx="6" fill="#5eead4"/>
  <circle cx="67" cy="30" r="2.6" fill="#1f4a42"/>
  <circle cx="67" cy="50" r="2.6" fill="#1f4a42"/>
  <circle cx="67" cy="70" r="2.6" fill="#1f4a42"/>
</svg>
"""


def render(size: int = 1024, glyph_scale: float = 1.0) -> Image.Image:
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        [0, 0, size - 1, size - 1],
        radius=int(size * 0.22),
        fill=BG,
    )

    def x(value: float) -> float:
        return size / 2 + (size * value / 100 - size / 2) * glyph_scale

    def y(value: float) -> float:
        return size / 2 + (size * value / 100 - size / 2) * glyph_scale

    bars = [
        (24, 24, 76, 36, CREAM),
        (24, 44, 76, 56, SAGE),
        (24, 64, 76, 76, ACCENT),
    ]
    for x1, y1, x2, y2, color in bars:
        draw.rounded_rectangle(
            [x(x1), y(y1), x(x2), y(y2)],
            radius=int((y2 - y1) / 2 * size / 100 * glyph_scale),
            fill=color,
        )
    for cy in (30, 50, 70):
        radius = 2.6 * size / 100 * glyph_scale
        draw.ellipse(
            [x(67) - radius, y(cy) - radius, x(67) + radius, y(cy) + radius],
            fill=BG,
        )
    return image


def main() -> None:
    (STATIC / "icon.svg").write_text(SVG, encoding="utf-8")
    base = render(1024)
    base.resize((512, 512), Image.Resampling.LANCZOS).save(STATIC / "icon-512.png")
    base.resize((192, 192), Image.Resampling.LANCZOS).save(STATIC / "icon-192.png")
    base.resize((180, 180), Image.Resampling.LANCZOS).save(
        STATIC / "apple-touch-icon.png"
    )
    render(1024, glyph_scale=0.8).resize(
        (512, 512), Image.Resampling.LANCZOS
    ).save(STATIC / "icon-maskable-512.png")
    base.save(
        STATIC / "favicon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64)],
    )
    print("Wrote icon.svg, icon-192.png, icon-512.png, icon-maskable-512.png, apple-touch-icon.png, favicon.ico")


if __name__ == "__main__":
    main()
