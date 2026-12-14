"""Generate all required Microsoft Store / MSIX PNG visual assets from assets/icon.png."""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

BG_COLOR = (11, 17, 32, 255)  # #0b1120 (matches theme_color & SplashScreen)


def _render_centered_canvas(
    icon: Image.Image,
    width: int,
    height: int,
    *,
    fill_rgba: tuple[int, int, int, int] | None,
    icon_ratio: float,
) -> Image.Image:
    canvas = Image.new("RGBA", (width, height), fill_rgba or (0, 0, 0, 0))
    target_dim = max(4, int(round(min(width, height) * icon_ratio)))
    resized = icon.resize((target_dim, target_dim), Image.Resampling.LANCZOS)
    x = (width - target_dim) // 2
    y = (height - target_dim) // 2
    canvas.alpha_composite(resized, (x, y))
    return canvas


def generate_assets(source_icon: Path, out_dir: Path) -> list[Path]:
    """Create StoreLogo, Square44x44, Square150x150, Wide310x150, Square310x310, and SplashScreen PNGs."""
    icon = Image.open(source_icon).convert("RGBA")
    # Also draw crisp supersampled 512x512 master if source is <= 256 so 600x600 assets stay sharp
    if icon.width < 512:
        icon = icon.resize((512, 512), Image.Resampling.LANCZOS)

    out_dir.mkdir(parents=True, exist_ok=True)
    generated: list[Path] = []

    def _save(name: str, w: int, h: int, *, fill: tuple[int, int, int, int] | None, ratio: float) -> None:
        img = _render_centered_canvas(icon, w, h, fill_rgba=fill, icon_ratio=ratio)
        dest = out_dir / name
        img.save(dest, format="PNG")
        generated.append(dest)

    scales = (100, 125, 150, 200, 400)

    # StoreLogo (50x50 base)
    _save("StoreLogo.png", 50, 50, fill=None, ratio=0.92)
    for sc in scales:
        d = int(round(50 * sc / 100.0))
        _save(f"StoreLogo.scale-{sc}.png", d, d, fill=None, ratio=0.92)

    # Square44x44Logo (scale variants + targetsize + unplated taskbar icons)
    _save("Square44x44Logo.png", 44, 44, fill=None, ratio=0.90)
    for sc in scales:
        d = int(round(44 * sc / 100.0))
        _save(f"Square44x44Logo.scale-{sc}.png", d, d, fill=None, ratio=0.90)
    for ts in (16, 24, 32, 48, 256):
        _save(f"Square44x44Logo.targetsize-{ts}.png", ts, ts, fill=None, ratio=0.90)
        _save(
            f"Square44x44Logo.targetsize-{ts}_altform-unplated.png",
            ts,
            ts,
            fill=None,
            ratio=0.92,
        )

    # Square150x150Logo (Medium tile)
    _save("Square150x150Logo.png", 150, 150, fill=None, ratio=0.68)
    for sc in scales:
        d = int(round(150 * sc / 100.0))
        _save(f"Square150x150Logo.scale-{sc}.png", d, d, fill=None, ratio=0.68)

    # Wide310x150Logo
    _save("Wide310x150Logo.png", 310, 150, fill=None, ratio=0.68)
    for sc in scales:
        w = int(round(310 * sc / 100.0))
        h = int(round(150 * sc / 100.0))
        _save(f"Wide310x150Logo.scale-{sc}.png", w, h, fill=None, ratio=0.68)

    # Square310x310Logo (Large tile)
    _save("Square310x310Logo.png", 310, 310, fill=None, ratio=0.56)
    for sc in (100, 200):
        d = int(round(310 * sc / 100.0))
        _save(f"Square310x310Logo.scale-{sc}.png", d, d, fill=None, ratio=0.56)

    # SplashScreen (620x300 base)
    _save("SplashScreen.png", 620, 300, fill=None, ratio=0.54)
    for sc in (100, 125, 150, 200):
        w = int(round(620 * sc / 100.0))
        h = int(round(300 * sc / 100.0))
        _save(f"SplashScreen.scale-{sc}.png", w, h, fill=None, ratio=0.54)

    return generated


def sync_app_icons(source_icon: Path, project_root: Path) -> dict[str, Path]:
    """Generate multi-size assets/icon.ico and UI logo PNGs from source_icon."""
    icon = Image.open(source_icon).convert("RGBA")
    out: dict[str, Path] = {}

    ico_path = project_root / "assets" / "icon.ico"
    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    base_256 = icon.resize((256, 256), Image.Resampling.LANCZOS)
    base_256.save(ico_path, format="ICO", sizes=ico_sizes)
    out["ico"] = ico_path

    for rel, dim in (
        ("static/admin/logo.png", 96),
        ("static/viewer/logo.png", 128),
    ):
        dest = project_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        icon.resize((dim, dim), Image.Resampling.LANCZOS).save(dest, format="PNG")
        out[rel] = dest

    return out


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Generate Microsoft Store MSIX image assets and app icons")
    parser.add_argument(
        "--source",
        type=Path,
        default=project_root / "assets" / "icon.png",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent / "Assets",
    )
    parser.add_argument(
        "--sync-all",
        action="store_true",
        help="Also regenerate assets/icon.ico and static UI logo PNGs from --source",
    )
    args = parser.parse_args()
    if args.sync_all:
        synced = sync_app_icons(args.source, project_root)
        print(f"Synced app icons: {', '.join(str(p) for p in synced.values())}")
    created = generate_assets(args.source, args.out)
    print(f"Generated {len(created)} MSIX asset PNGs in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
