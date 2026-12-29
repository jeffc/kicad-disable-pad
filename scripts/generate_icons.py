#!/usr/bin/env python3
"""Generate crisp 24x24 light and dark toolbar icons for the Disable/Enable Pad plugin.

Icons are rendered at 4x resolution (96x96) and downsampled with LANCZOS filtering
so diagonal lines, rounded corners, and badge outlines stay smooth and legible in
KiCad's 24x24 toolbar buttons.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

# Render at 4x target size for clean anti-aliased edges when downsampling.
RENDER_SIZE = 96
TARGET_SIZE = 24
SUPERSAMPLE_SCALE = RENDER_SIZE // TARGET_SIZE


def _draw_smd_pad(draw: ImageDraw.ImageDraw, is_dark_theme: bool) -> None:
    """Draw a rounded rectangular SMD pad with subtle metallic bevel and rim."""
    pad_bounds = (12, 18, 76, 74)
    corner_radius = 12

    if is_dark_theme:
        border_color = (255, 220, 140, 255)
        fill_color = (214, 152, 62, 255)
        highlight_color = (242, 188, 98, 255)
    else:
        border_color = (128, 72, 18, 255)
        fill_color = (204, 132, 42, 255)
        highlight_color = (232, 168, 78, 255)

    # Subtle outer drop shadow / stroke for separation from either toolbar background.
    draw.rounded_rectangle(
        pad_bounds,
        radius=corner_radius,
        fill=fill_color,
        outline=border_color,
        width=5,
    )

    # Inner highlight band near the top edge to read clearly as a raised copper pad.
    inner_highlight_bounds = (19, 25, 69, 44)
    draw.rounded_rectangle(
        inner_highlight_bounds,
        radius=6,
        fill=highlight_color,
    )

    # Small dark-toned center anchor dot suggesting a KiCad SMD pad center.
    anchor_color = (90, 50, 15, 220) if not is_dark_theme else (120, 74, 22, 220)
    draw.ellipse((39, 41, 49, 51), fill=anchor_color)


def _draw_disable_badge(draw: ImageDraw.ImageDraw, is_dark_theme: bool) -> None:
    """Overlay a diagonal slash across the pad and a high-contrast red X badge."""
    outline_color = (28, 28, 32, 255) if is_dark_theme else (255, 255, 255, 255)
    slash_color = (242, 82, 74, 255) if is_dark_theme else (210, 42, 34, 255)

    # Bold diagonal strike across the copper pad with a contrasting halo.
    draw.line((12, 78, 76, 14), fill=outline_color, width=18)
    draw.line((12, 78, 76, 14), fill=slash_color, width=10)

    # Circular red badge in the lower-right corner containing a crisp white X.
    badge_bounds = (46, 46, 90, 90)
    draw.ellipse(badge_bounds, fill=slash_color, outline=outline_color, width=5)
    x_color = (255, 255, 255, 255)
    draw.line((59, 59, 77, 77), fill=x_color, width=7)
    draw.line((77, 59, 59, 77), fill=x_color, width=7)


def _draw_enable_badge(draw: ImageDraw.ImageDraw, is_dark_theme: bool) -> None:
    """Overlay a high-contrast green checkmark badge onto the copper pad."""
    outline_color = (28, 28, 32, 255) if is_dark_theme else (255, 255, 255, 255)
    check_bg_color = (56, 194, 96, 255) if is_dark_theme else (32, 152, 68, 255)

    # Circular green badge in the lower-right corner containing a bold checkmark.
    badge_bounds = (44, 44, 90, 90)
    draw.ellipse(badge_bounds, fill=check_bg_color, outline=outline_color, width=5)

    check_color = (255, 255, 255, 255)
    check_points = [(55, 68), (64, 77), (80, 57)]
    draw.line(check_points, fill=check_color, width=8, joint="curve")


def render_icon(mode: str, is_dark_theme: bool, output_path: Path) -> None:
    """Render a single 24x24 RGBA PNG icon and write it to output_path."""
    canvas = Image.new("RGBA", (RENDER_SIZE, RENDER_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    _draw_smd_pad(draw, is_dark_theme=is_dark_theme)
    if mode == "disable":
        _draw_disable_badge(draw, is_dark_theme=is_dark_theme)
    elif mode == "enable":
        _draw_enable_badge(draw, is_dark_theme=is_dark_theme)
    else:
        raise ValueError(f"Unsupported icon mode: {mode!r}")

    resized = canvas.resize((TARGET_SIZE, TARGET_SIZE), Image.Resampling.LANCZOS)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    resized.save(output_path, format="PNG")


def main() -> None:
    """Generate all four plugin toolbar icons inside disable_pad/icons/."""
    repo_root = Path(__file__).resolve().parent.parent
    icons_dir = repo_root / "disable_pad" / "icons"

    icon_specs = [
        ("disable", False, icons_dir / "disable_pad_light.png"),
        ("disable", True, icons_dir / "disable_pad_dark.png"),
        ("enable", False, icons_dir / "enable_pad_light.png"),
        ("enable", True, icons_dir / "enable_pad_dark.png"),
    ]
    for mode, is_dark_theme, output_path in icon_specs:
        render_icon(mode=mode, is_dark_theme=is_dark_theme, output_path=output_path)
        print(f"Generated {output_path} ({TARGET_SIZE}x{TARGET_SIZE} RGBA, scale={SUPERSAMPLE_SCALE}x)")


if __name__ == "__main__":
    main()
