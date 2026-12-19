"""Check shipped launcher resources without touching any user profile."""
from pathlib import Path
import struct
import unittest
from xml.etree import ElementTree

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage


ROOT = Path(__file__).resolve().parents[1]
ART = ROOT / "assets/branding/whale-maid-smile.png"
RES = ROOT / "android/app/src/main/res"
ANDROID = "{http://schemas.android.com/apk/res/android}"


class LauncherArtworkTests(unittest.TestCase):
    def test_android_entry_points_share_the_approved_opaque_tile(self):
        self.assertEqual(ART.read_bytes(), (RES / "drawable-nodpi/whale_icon_art.png").read_bytes())
        source = QImage(str(ART))
        self.assertFalse(source.isNull())
        self.assertEqual(source.width(), source.height())
        self.assertFalse(source.hasAlphaChannel())
        app = ElementTree.parse(RES.parent / "AndroidManifest.xml").find("application")
        for attr, entry in (("icon", "ic_launcher"), ("roundIcon", "ic_launcher_round")):
            with self.subTest(entry=entry):
                self.assertEqual(app.get(ANDROID + attr), "@mipmap/" + entry)
                icon = ElementTree.parse(RES / "mipmap-anydpi-v26" / (entry + ".xml")).getroot()
                self.assertEqual(icon.tag, "adaptive-icon")
                self.assertEqual(icon.find("foreground").get(ANDROID + "drawable"), "@drawable/ic_aura_foreground")
                self.assertEqual(icon.find("background").get(ANDROID + "drawable"), "@drawable/ic_aura_background")
        layer = ElementTree.parse(RES / "drawable/ic_aura_foreground.xml").getroot()
        self.assertEqual(layer.find("bitmap").get(ANDROID + "src"), "@drawable/whale_icon_art")
        self.assertEqual(layer.find("bitmap").get(ANDROID + "filter"), "true")
        for side in ("Left", "Top", "Right", "Bottom"):
            value = layer.get(ANDROID + "inset" + side)
            self.assertTrue(value.endswith("%"))
            self.assertAlmostEqual(float(value[:-1]) * 108 / 100, 18, places=3)

    def test_windows_ico_contains_all_sizes_and_only_masks_the_corners(self):
        data = (ROOT / "assets/branding/windows/whale-maid.ico").read_bytes()
        sizes = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
        self.assertEqual(struct.unpack_from("<HHH", data), (0, 1, len(sizes)))
        actual = set()
        source = QImage(str(ART))
        for i in range(len(sizes)):
            w, h, _, _, _, depth, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + i * 16)
            self.assertEqual(w, h)
            size = w or 256
            actual.add(size)
            encoded = data[offset:offset + length]
            self.assertEqual(len(encoded), length)
            self.assertEqual(encoded[:8], b"\x89PNG\r\n\x1a\n")
            frame = QImage.fromData(encoded)
            self.assertEqual((frame.width(), frame.height(), depth), (size, size, 32))
            self.assertLessEqual(frame.pixelColor(0, 0).alpha(), 8)
            self.assertEqual(frame.pixelColor(size // 2, size // 2).alpha(), 255)
            if size == 256:
                # Check the unmasked artwork, including the yellow surround.
                expected = source.scaled(size, size, mode=Qt.TransformationMode.SmoothTransformation)
                samples = [(x, y) for x in range(8, size, 8) for y in range(8, size, 8)
                           if 64 <= x < 192 or 64 <= y < 192]
                delta = sum(abs(a - b) for x, y in samples for a, b in zip(
                    frame.pixelColor(x, y).getRgb(), expected.pixelColor(x, y).getRgb()))
                self.assertLess(delta / (len(samples) * 4), 4.0)
        self.assertEqual(actual, set(sizes))
