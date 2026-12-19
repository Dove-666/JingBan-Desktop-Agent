"""Export the approved launcher artwork for Windows and Android."""
from pathlib import Path
import shutil

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "assets/branding/whale-maid-smile.png"
TARGET = ROOT / "assets/branding/windows/whale-maid.ico"
ANDROID = ROOT / "android/app/src/main/res/drawable-nodpi/whale_icon_art.png"
SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)


def export_icons(source: Path, windows: Path, android: Path) -> None:
    with Image.open(source) as original:
        if original.width != original.height or original.width < max(SIZES):
            raise ValueError("Expected square launcher artwork of at least 256 pixels")
        artwork = original.convert("RGBA")
        if artwork.getchannel("A").getextrema() != (255, 255):
            raise ValueError("The approved yellow launcher tile must be opaque")
    # Windows ICO needs its own mask. Match the rounded tile in the selection
    # preview. Android applies the launcher's mask to the original PNG.
    side = artwork.width
    mask = Image.new("L", artwork.size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, side - 1, side - 1), radius=round(side * 0.23), fill=255)
    artwork.putalpha(mask)
    windows.parent.mkdir(parents=True, exist_ok=True)
    artwork.save(windows, format="ICO", sizes=[(size, size) for size in SIZES])
    with Image.open(windows) as icon:
        if icon.ico.sizes() != {(size, size) for size in SIZES}:
            raise RuntimeError("ICO export lost a requested resolution")
        for size in SIZES:
            alpha = icon.ico.getimage((size, size)).getchannel("A")
            if alpha.getpixel((0, 0)) > 8 or alpha.getpixel((size // 2, size // 2)) != 255:
                raise RuntimeError(f"Invalid Windows launcher mask at {size}px")
    android.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, android)


def main():
    export_icons(SOURCE, TARGET, ANDROID)
    print(f"Exported {len(SIZES)} Windows icon sizes and the original Android drawable")


if __name__ == "__main__":
    main()
