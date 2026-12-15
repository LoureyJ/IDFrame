"""Exercise the Clone Stamp's sampling and pointer-drag interaction."""

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from mask_document import MaskDocument
from qt_editor import EraserView


class CloneStampInteractionTests(unittest.TestCase):
    """Verify that a sampled source can be painted and edited reversibly."""

    @classmethod
    def setUpClass(cls):
        """Create Qt once using its headless platform plugin for CI and local runs."""
        cls.app = QApplication.instance() or QApplication([])

    def test_click_source_then_drag_paints_clone(self):
        """The initial click sets a source; later drag paints and supports undo/redo."""
        source = Image.new("RGBA", (100, 80), (0, 0, 255, 255))
        source.paste((255, 0, 0, 255), (5, 5, 16, 16))
        document = MaskDocument(source)
        view = EraserView(document)
        view.resize(200, 150)
        view.show()
        self.app.processEvents()
        view.scale_factor = 1.0
        view.pan = QPointF()
        view._auto_fit = False
        view.diameter = 16
        view.brush_mode = "clone"
        view.brush_style = "pixel_hard"

        # The centered 100 × 80 image begins at viewport coordinate (50, 35).
        QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=QPoint(60, 45))
        self.assertIsNotNone(view.clone_source)
        QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(110, 75))
        QTest.mouseMove(view, QPoint(112, 75), 10)
        QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(112, 75))

        self.assertEqual(document.image().getpixel((60, 40)), (255, 0, 0, 255))
        changed = document.image().tobytes()
        view.undo()
        self.assertEqual(document.image().getpixel((60, 40)), (0, 0, 255, 255))
        view.redo()
        self.assertEqual(document.image().tobytes(), changed)
        view.close()


if __name__ == "__main__":
    unittest.main()
