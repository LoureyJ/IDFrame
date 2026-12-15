"""Focused checks for non-destructive brightness and sharpening adjustments."""

import unittest

from PIL import Image, ImageDraw

from portrait import adjust_cutout, frame_portrait


class PortraitAdjustmentTests(unittest.TestCase):
    """Verify sharpening changes visible subject pixels without changing alpha."""

    def test_sharpen_changes_subject_detail_and_preserves_alpha(self):
        """A sharpness value creates measurable edge detail in preview/export pixels."""
        source = Image.new("RGBA", (256, 256), (120, 120, 120, 255))
        draw = ImageDraw.Draw(source)
        for x in range(24, 232, 16):
            draw.rectangle((x, 32, x + 7, 224), fill=(40, 40, 40, 255))
        unchanged = adjust_cutout(source, sharpen=0)
        sharpened = adjust_cutout(source, sharpen=100)
        self.assertNotEqual(unchanged.convert("RGB").tobytes(), sharpened.convert("RGB").tobytes())
        self.assertEqual(unchanged.getchannel("A").tobytes(), sharpened.getchannel("A").tobytes())
        plain_export = frame_portrait(source, size=(256, 256), sharpen=0)
        sharp_export = frame_portrait(source, size=(256, 256), sharpen=100)
        self.assertNotEqual(plain_export.tobytes(), sharp_export.tobytes())


if __name__ == "__main__":
    unittest.main()
