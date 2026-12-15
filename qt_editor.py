"""Separate Qt alpha cleanup editor with source-space erase/restore and history."""

from datetime import date

from PySide6.QtCore import Qt, QPointF, QRectF, Signal, QEvent, QTimer
from PySide6.QtGui import QPainter, QColor, QPen, QShortcut, QKeySequence, QImage
from PySide6.QtWidgets import (
    QDialog,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QSlider,
    QLabel,
    QComboBox,
    QDialogButtonBox,
    QApplication,
    QButtonGroup,
    QFrame,
    QScrollArea,
    QLineEdit,
    QFileDialog,
    QColorDialog,
)

from mask_document import MaskDocument
from portrait import adjust_cutout, MIN_BRIGHTNESS, MAX_BRIGHTNESS, MAX_SHARPEN
from qt_preview import image_to_qt, qt_to_image


class EraserView(QWidget):
    """Paint cached pixels and translate pointer actions to original alpha coordinates."""

    history_changed = Signal()
    stamp_requested = Signal(QPointF)

    def __init__(self, document, jobs=None, parent=None):
        """Create a private editable image cache and independent viewing transform."""
        super().__init__(parent)
        self.document = document
        self.jobs = jobs
        self.brightness = 1.0
        self.sharpen = 0
        self.adjusted_source = adjust_cutout(document.image())
        self.pixels = image_to_qt(self.adjusted_source)
        self.scale_factor = 1.0
        self.pan = QPointF()
        self.diameter = max(
            1, min(40, min(self.pixels.width(), self.pixels.height()) / 5)
        )
        self._auto_fit = True
        self._pointer = None
        self._previous = None
        self._pan_start = None
        self._control = False
        self.brush_mode = "erase"
        self.brush_style = "soft_rounded"
        self.stamps = []
        self._undo_actions = []
        self._redo_actions = []
        self._adjustment_generation = 0
        self._adjustment_active = False
        self._adjustment_pending = False
        self._render_closed = False
        self._adjust_timer = QTimer(self)
        self._adjust_timer.setSingleShot(True)
        self._adjust_timer.setInterval(60)
        self._adjust_timer.timeout.connect(self._render_adjusted_source)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(200, 150)
        self.setCursor(Qt.CursorShape.CrossCursor)
        QApplication.instance().installEventFilter(self)

    def fit_image(self):
        """Fit the full portrait without changing mask pixels or edit history."""
        self.scale_factor = max(
            0.001,
            min(
                (self.width() - 24) / self.pixels.width(),
                (self.height() - 24) / self.pixels.height(),
            ),
        )
        self.pan = QPointF()
        self._auto_fit = True
        self.update()

    def resizeEvent(self, event):
        """Refit cached pixels only while the user has not chosen a custom view."""
        if self._auto_fit:
            self.fit_image()
        self.update()

    def _anchor(self):
        """Locate the top-left image corner in viewport coordinates."""
        return (
            QPointF(
                (self.width() - self.pixels.width() * self.scale_factor) / 2,
                (self.height() - self.pixels.height() * self.scale_factor) / 2,
            )
            + self.pan
        )

    def source_to_view(self, point):
        """Map a source pixel to the current zoomed and panned viewport."""
        return self._anchor() + point * self.scale_factor

    def view_to_source(self, point):
        """Invert the exact paint transform so erasing follows the displayed cursor."""
        return (point - self._anchor()) / self.scale_factor

    def _refresh_patch(self, bounds):
        """Replace only changed cached pixels, including fully transparent erasures."""
        if bounds is None:
            return
        if self._adjust_timer.isActive() or self._adjustment_active:
            self._adjustment_generation += 1
            self._adjustment_pending = True
            if not self._adjust_timer.isActive():
                self._adjust_timer.start()
            return
        patch = self.adjusted_source.crop(bounds)
        patch.putalpha(self.document.image(bounds).getchannel("A"))
        patch = image_to_qt(patch)
        painter = QPainter(self.pixels)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.drawImage(QPointF(bounds[0], bounds[1]), patch)
        painter.end()
        self.update()

    def set_adjustments(self, brightness, sharpen, *, immediate=False):
        """Refresh the display treatment without baking it into editable source pixels."""
        self.brightness = brightness
        self.sharpen = sharpen
        self._adjustment_generation += 1
        self._adjustment_pending = True
        if immediate:
            self._adjust_timer.stop()
            self._render_adjusted_source()
        else:
            self._adjust_timer.start()

    def _render_adjusted_source(self):
        """Prepare at most one adjusted preview at a time and keep only the latest request."""
        if self._render_closed or self._adjustment_active or not self._adjustment_pending:
            return
        self._adjustment_pending = False
        self._adjustment_active = True
        generation = self._adjustment_generation
        source = self.document.image()
        brightness, sharpen = self.brightness, self.sharpen

        def prepare():
            """Adjust a private source snapshot away from the interface thread."""
            return adjust_cutout(source, brightness=brightness, sharpen=sharpen)

        def ready(value, error):
            """Apply only current render results and schedule the latest queued values."""
            self._adjustment_active = False
            if self._render_closed:
                return
            if generation == self._adjustment_generation and error is None:
                self.adjusted_source = value
                self.pixels = image_to_qt(value)
                self._refresh_stamp_previews()
                self.update()
            elif generation != self._adjustment_generation:
                self._adjustment_pending = True
            if self._adjustment_pending:
                self._adjust_timer.start()

        if self.jobs is None:
            try:
                ready(prepare(), None)
            except Exception as error:
                ready(None, error)
        else:
            self.jobs.submit(prepare, ready)

    def _adjust_stamp(self, stamp):
        """Render one compact stamp preview with the current lighting settings."""
        stamp["display"] = image_to_qt(
            adjust_cutout(
                qt_to_image(stamp["image"]),
                brightness=self.brightness,
                sharpen=self.sharpen,
            )
        )

    def _refresh_stamp_previews(self):
        """Update each small stamp layer after brightness or sharpening changes."""
        for stamp in self.stamps:
            self._adjust_stamp(stamp)

    def invalidate_adjustment_render(self):
        """Ignore queued image work after this editor closes."""
        self._render_closed = True
        self._adjustment_generation += 1
        self._adjustment_pending = False
        self._adjust_timer.stop()

    @property
    def can_undo(self):
        """Report whether the latest mask stroke or stamp placement can be undone."""
        return bool(self._undo_actions)

    @property
    def can_redo(self):
        """Report whether an undone mask stroke or stamp can be reapplied."""
        return bool(self._redo_actions)

    def add_stamp(self, stamp_image, center):
        """Place a configured stamp at source coordinates and add one undo step."""
        self.finish_stroke()
        stamp = {
            "image": stamp_image.copy(),
            "display": stamp_image.copy(),
            "center": (center.x(), center.y()),
        }
        self._adjust_stamp(stamp)
        self.stamps.append(stamp)
        self._undo_actions.append(("stamp", stamp))
        self._redo_actions.clear()
        self.document.discard_redo()
        self.update()
        self.history_changed.emit()

    def paint_at(self, start, end, *, source_coordinates=False):
        """Apply an interpolated brush segment at either viewport or source coordinates."""
        if not source_coordinates:
            start, end = self.view_to_source(start), self.view_to_source(end)
        # Bound each supersampled brush allocation even after a large pointer jump.
        delta = end - start
        steps = max(
            1, int(max(abs(delta.x()), abs(delta.y())) / max(32, self.diameter * 2)) + 1
        )
        for step in range(steps):
            first, last = start + delta * (step / steps), start + delta * (
                (step + 1) / steps
            )
            operation = (
                self.document.restore_segment
                if self.brush_mode == "restore"
                else self.document.erase_segment
            )
            bounds = operation(
                (first.x(), first.y()), (last.x(), last.y()), self.diameter,
                self.brush_style,
            )
            self._refresh_patch(bounds)

    # Installed frozen runtimes call this name in their editor smoke check.
    erase_at = paint_at

    def finish_stroke(self):
        """Commit one pointer gesture as one reversible edit operation."""
        if self.document.end_stroke():
            self._undo_actions.append(("mask", None))
            self._redo_actions.clear()
        self._previous = None
        self.history_changed.emit()

    def undo(self):
        """Undo the latest brush stroke or stamp placement and refresh controls."""
        self.finish_stroke()
        if self._undo_actions:
            action = self._undo_actions.pop()
            if action[0] == "stamp":
                self.stamps.remove(action[1])
            else:
                self._refresh_patch(self.document.undo())
            self._redo_actions.append(action)
            self.update()
        self.history_changed.emit()

    def redo(self):
        """Redo the latest undone brush stroke or stamp placement."""
        self.finish_stroke()
        if self._redo_actions:
            action = self._redo_actions.pop()
            if action[0] == "stamp":
                self.stamps.append(action[1])
                self._adjust_stamp(action[1])
            else:
                self._refresh_patch(self.document.redo())
            self._undo_actions.append(action)
            self.update()
        self.history_changed.emit()

    def composited_image(self):
        """Return edited alpha pixels with all placed stamp layers composited above them."""
        result = self.document.image()
        for stamp in self.stamps:
            overlay = qt_to_image(stamp["image"])
            left = round(stamp["center"][0] - overlay.width / 2)
            top = round(stamp["center"][1] - overlay.height / 2)
            source_left, source_top = max(0, -left), max(0, -top)
            source_right = min(overlay.width, result.width - left)
            source_bottom = min(overlay.height, result.height - top)
            if source_right <= source_left or source_bottom <= source_top:
                continue
            clipped = overlay.crop(
                (source_left, source_top, source_right, source_bottom)
            )
            result.alpha_composite(
                clipped, dest=(max(0, left), max(0, top))
            )
        return result

    def paintEvent(self, event):
        """Scale existing cached pixels through Qt and overlay the actual brush diameter."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.fillRect(self.rect(), self.palette().alternateBase())
        anchor = self._anchor()
        bounds = QRectF(
            anchor.x(),
            anchor.y(),
            self.pixels.width() * self.scale_factor,
            self.pixels.height() * self.scale_factor,
        )
        painter.fillRect(bounds, QColor("white"))
        painter.drawImage(bounds, self.pixels)
        for stamp in self.stamps:
            stamp_image = stamp["display"]
            x = stamp["center"][0] - stamp_image.width() / 2
            y = stamp["center"][1] - stamp_image.height() / 2
            top_left = self.source_to_view(QPointF(x, y))
            target = QRectF(
                top_left.x(),
                top_left.y(),
                stamp_image.width() * self.scale_factor,
                stamp_image.height() * self.scale_factor,
            )
            painter.drawImage(target, stamp_image)
        if (
            self._pointer is not None
            and self._pan_start is None
            and self.brush_mode != "stamp"
        ):
            radius = self.diameter * self.scale_factor / 2
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("white"), 3))
            painter.drawEllipse(self._pointer, radius, radius)
            color = "#15803d" if self.brush_mode == "restore" else "#17243b"
            painter.setPen(QPen(QColor(color), 1))
            painter.drawEllipse(self._pointer, radius, radius)

    def mousePressEvent(self, event):
        """Paint with left-click or pan with Ctrl+left-drag using a hand cursor."""
        self.setFocus()
        control_held = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if event.button() == Qt.MouseButton.LeftButton and control_held:
            self._pan_start = event.position(), QPointF(self.pan)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            source_point = self.view_to_source(event.position())
            if self.brush_mode == "stamp":
                if (
                    0 <= source_point.x() < self.pixels.width()
                    and 0 <= source_point.y() < self.pixels.height()
                ):
                    self.stamp_requested.emit(source_point)
            else:
                self._previous = event.position()
                self.paint_at(self._previous, self._previous)
        else:
            event.ignore()

    def mouseMoveEvent(self, event):
        """Keep the pointer preview live and interpolate each stroke or pan delta."""
        self._pointer = event.position()
        if self._pan_start is not None:
            start, origin = self._pan_start
            self.pan = origin + event.position() - start
            self._auto_fit = False
        elif self._previous is not None:
            self.paint_at(self._previous, event.position())
            self._previous = event.position()
        self.update()

    def mouseReleaseEvent(self, event):
        """Finish the current edit gesture without creating history for panning."""
        if event.button() == Qt.MouseButton.LeftButton:
            if self._previous is not None:
                self.finish_stroke()
            self._pan_start = None
            self._set_pointer_cursor()
        self.update()

    def _set_pointer_cursor(self):
        """Show an open hand while Ctrl is held, otherwise show the brush cursor."""
        cursor = (
            Qt.CursorShape.OpenHandCursor
            if self._control
            else (
                Qt.CursorShape.PointingHandCursor
                if self.brush_mode == "stamp"
                else Qt.CursorShape.CrossCursor
            )
        )
        self.setCursor(cursor)

    def leaveEvent(self, event):
        """Hide the brush circle when the pointer leaves the editor viewport."""
        self._pointer = None
        self.update()

    def enterEvent(self, event):
        """Use the hand cursor immediately if Ctrl was already held on entry."""
        self._control = bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier
        )
        if self._pan_start is None:
            self._set_pointer_cursor()
        super().enterEvent(event)

    def eventFilter(self, watched, event):
        """Track Ctrl globally within the app so the hand cursor changes on key-down."""
        if event.type() in {QEvent.Type.KeyPress, QEvent.Type.KeyRelease}:
            if event.key() == Qt.Key.Key_Control:
                self._control = event.type() == QEvent.Type.KeyPress
                if self._pan_start is None:
                    self._set_pointer_cursor()
        return super().eventFilter(watched, event)

    def wheelEvent(self, event):
        """Zoom around the pointer while keeping its source pixel anchored."""
        self.finish_stroke()
        source = self.view_to_source(event.position())
        multiplier = 1.15 ** (event.angleDelta().y() / 120)
        self.scale_factor = max(0.01, min(32.0, self.scale_factor * multiplier))
        self.pan += event.position() - self.source_to_view(source)
        self._auto_fit = False
        self.update()
        event.accept()

    def keyPressEvent(self, event):
        """Show the hand cursor while Ctrl is held for a temporary pan gesture."""
        if event.key() == Qt.Key.Key_Control:
            self._control = True
            if self._pan_start is None:
                self._set_pointer_cursor()
            event.accept()
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        """Restore the brush cursor after Ctrl is released."""
        if event.key() == Qt.Key.Key_Control:
            self._control = False
            if self._pan_start is None:
                self._set_pointer_cursor()
            event.accept()
        else:
            super().keyReleaseEvent(event)


class CleanupEditor(QDialog):
    """Own an isolated editing session that is committed only through Apply."""

    def __init__(
        self, cutout, parent=None, *, brightness=1.0, sharpen=0, jobs=None
    ):
        """Create a portrait editor with a dock-style tool palette and stamp controls."""
        super().__init__(parent)
        self.setWindowTitle("IDFrame — Edit portrait")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.stamp_color = QColor("#ba2334")
        self.stamp_image_path = ""
        available = QApplication.primaryScreen().availableGeometry()
        width, height = available.width() - 16, available.height() - 40
        self.setMinimumSize(min(650, width), min(440, height))
        self.resize(min(1000, width), min(740, height))
        self.document = MaskDocument(cutout)
        self.view = EraserView(self.document, jobs, self)
        layout = QVBoxLayout(self)
        workspace = QHBoxLayout()
        palette_frame = QFrame()
        palette_frame.setProperty("card", True)
        palette_frame.setFixedWidth(252)
        palette_layout = QVBoxLayout(palette_frame)
        palette_layout.setContentsMargins(8, 8, 8, 8)
        palette_layout.addWidget(QLabel("Edit Tools"))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        palette_contents = QWidget()
        controls = QVBoxLayout(palette_contents)
        controls.setContentsMargins(0, 0, 4, 0)
        controls.setSpacing(7)

        self.erase_button = QPushButton("Erase")
        self.restore_button = QPushButton("Restore")
        self.stamp_button = QPushButton("Rubber Stamp")
        self.tool_group = QButtonGroup(self)
        for button in (self.erase_button, self.restore_button, self.stamp_button):
            button.setCheckable(True)
            self.tool_group.addButton(button)
            controls.addWidget(button)
        self.erase_button.setChecked(True)
        self.erase_button.clicked.connect(lambda: self.set_tool_mode("erase"))
        self.restore_button.clicked.connect(lambda: self.set_tool_mode("restore"))
        self.stamp_button.clicked.connect(lambda: self.set_tool_mode("stamp"))
        self.restore_button.setToolTip(
            "Paint back original photo pixels, including AI-removed areas"
        )

        self.brush_controls = QWidget()
        brush_layout = QVBoxLayout(self.brush_controls)
        brush_layout.setContentsMargins(0, 0, 0, 0)
        brush_layout.addWidget(QLabel("Brush style"))
        self.brush_style_combo = QComboBox()
        self.brush_style_combo.addItem("Soft Rounded", "soft_rounded")
        self.brush_style_combo.addItem("Pixel Hard", "pixel_hard")
        self.brush_style_combo.setToolTip(
            "Soft Rounded: feathered circular strokes. Pixel Hard: crisp circular "
            "strokes without feathering, inspired by Macromedia Fireworks 8."
        )
        brush_layout.addWidget(self.brush_style_combo)
        brush_layout.addWidget(QLabel("Brush size"))
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(1, max(10, min(500, max(cutout.size) // 4)))
        self.size_slider.setValue(round(self.view.diameter))
        self.size_slider.setAccessibleName("Brush diameter in source pixels")
        self.size_label = QLabel()
        brush_layout.addWidget(self.size_slider)
        brush_layout.addWidget(self.size_label)
        controls.addWidget(self.brush_controls)
        controls.addWidget(QLabel("Lighting"))

        self.brightness_slider, self.brightness_label = self._make_slider(
            controls,
            "Brightness",
            round(MIN_BRIGHTNESS * 100),
            round(MAX_BRIGHTNESS * 100),
            round(brightness * 100),
        )
        self.sharpen_slider, self.sharpen_label = self._make_slider(
            controls, "Sharpen", 0, MAX_SHARPEN, round(sharpen)
        )
        self.brightness_slider.setToolTip("100% is neutral brightness.")
        self.sharpen_slider.setToolTip("0% is no sharpening.")
        self.reset_lighting_button = QPushButton("Reset lighting")
        self.reset_lighting_button.clicked.connect(self.reset_lighting)
        controls.addWidget(self.reset_lighting_button)

        self.stamp_controls = QWidget()
        stamp_layout = QVBoxLayout(self.stamp_controls)
        stamp_layout.setContentsMargins(0, 0, 0, 0)
        stamp_layout.addWidget(QLabel("Stamp settings"))
        self.stamp_type_combo = QComboBox()
        for title, key in (
            ("Text", "text"),
            ("Seal", "seal"),
            ("Date", "date"),
            ("Stamp image", "image"),
        ):
            self.stamp_type_combo.addItem(title, key)
        stamp_layout.addWidget(self.stamp_type_combo)
        self.stamp_text = QLineEdit("APPROVED")
        self.stamp_text.setPlaceholderText("Stamp text")
        self.stamp_text.setAccessibleName("Stamp text")
        self.stamp_text.setMaxLength(36)
        stamp_layout.addWidget(self.stamp_text)
        self.stamp_image_button = QPushButton("Choose stamp image…")
        self.stamp_image_button.clicked.connect(self.choose_stamp_image)
        stamp_layout.addWidget(self.stamp_image_button)
        self.stamp_size_slider, self.stamp_size_label = self._make_slider(
            stamp_layout,
            "Stamp size",
            24,
            max(24, min(600, max(cutout.size) // 2)),
            min(160, max(24, min(600, max(cutout.size) // 2))),
        )
        self.stamp_color_button = QPushButton("Stamp color: dark red")
        self.stamp_color_button.setStyleSheet(
            "background-color: #ba2334; color: white; border-radius: 8px; padding: 6px;"
        )
        self.stamp_color_button.clicked.connect(self.choose_stamp_color)
        stamp_layout.addWidget(self.stamp_color_button)
        self.opacity_slider, self.opacity_label = self._make_slider(
            stamp_layout, "Opacity", 5, 100, 100
        )
        self.stamp_status_label = QLabel("Choose a stamp, then click the photo to place it.")
        self.stamp_status_label.setWordWrap(True)
        stamp_layout.addWidget(self.stamp_status_label)
        controls.addWidget(self.stamp_controls)
        self.stamp_controls.hide()
        self._update_stamp_fields()

        self.undo_button, self.redo_button = QPushButton("Undo"), QPushButton("Redo")
        self.undo_button.clicked.connect(self.view.undo)
        self.redo_button.clicked.connect(self.view.redo)
        controls.addWidget(self.undo_button)
        controls.addWidget(self.redo_button)
        fit = QPushButton("Fit")
        fit.clicked.connect(self.view.fit_image)
        controls.addWidget(fit)
        controls.addStretch(1)
        scroll.setWidget(palette_contents)
        palette_layout.addWidget(scroll, 1)

        workspace.addWidget(palette_frame)
        workspace.addWidget(self.view, 1)
        layout.addLayout(workspace, 1)
        instructions = QLabel(
            "Click Rubber Stamp, choose a stamp, then click the photo. Ctrl+drag pans; wheel zooms."
        )
        instructions.setWordWrap(True)
        layout.addWidget(instructions)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Apply
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(
            self.accept
        )
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.size_slider.valueChanged.connect(self.set_brush_size)
        self.brush_style_combo.currentIndexChanged.connect(self.set_brush_style)
        self.brightness_slider.valueChanged.connect(self.update_lighting)
        self.sharpen_slider.valueChanged.connect(self.update_lighting)
        self.stamp_type_combo.currentIndexChanged.connect(self._update_stamp_fields)
        self.stamp_size_slider.valueChanged.connect(self._update_stamp_labels)
        self.opacity_slider.valueChanged.connect(self._update_stamp_labels)
        self.view.stamp_requested.connect(self.place_stamp_at)
        self.view.history_changed.connect(self._update_history)
        self.shortcuts = []
        for sequence, action in (
            ("Ctrl+Z", self.view.undo),
            ("Ctrl+Y", self.view.redo),
            ("Ctrl+Shift+Z", self.view.redo),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(action)
            self.shortcuts.append(shortcut)
        self.set_brush_size(self.size_slider.value())
        self.brightness_label.setText(f"{self.brightness_slider.value()}%")
        self.sharpen_label.setText(f"{self.sharpen_slider.value()}%")
        self._update_stamp_labels()
        self.view.set_adjustments(
            self.brightness_slider.value() / 100,
            self.sharpen_slider.value(),
            immediate=True,
        )
        self._update_history()

    def _make_slider(self, layout, title, minimum, maximum, initial):
        """Add a compact labeled slider row to the Edit palette."""
        layout.addWidget(QLabel(title))
        row = QHBoxLayout()
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum, maximum)
        slider.setValue(initial)
        slider.setAccessibleName(title)
        value = QLabel()
        value.setMinimumWidth(42)
        row.addWidget(slider, 1)
        row.addWidget(value)
        layout.addLayout(row)
        return slider, value

    def set_brush_size(self, value):
        """Set diameter in original pixels and immediately redraw the brush indicator."""
        self.view.diameter = value
        self.size_label.setText(str(value) + " px")
        self.view.update()

    def set_tool_mode(self, mode):
        """Select the palette tool while preserving shared brush and stamp settings."""
        if mode not in {"erase", "restore", "stamp"}:
            raise ValueError("Unsupported edit tool")
        self.view.finish_stroke()
        self.view.brush_mode = mode
        self.erase_button.setChecked(mode == "erase")
        self.restore_button.setChecked(mode == "restore")
        self.stamp_button.setChecked(mode == "stamp")
        self.brush_controls.setVisible(mode != "stamp")
        self.brush_style_combo.setVisible(mode != "stamp")
        self.stamp_controls.setVisible(mode == "stamp")
        self.view.setCursor(
            Qt.CursorShape.PointingHandCursor
            if mode == "stamp"
            else Qt.CursorShape.CrossCursor
        )
        self.view.update()

    def update_lighting(self):
        """Refresh the editor preview while keeping brightness and sharpening non-destructive."""
        self.brightness_label.setText(f"{self.brightness_slider.value()}%")
        self.sharpen_label.setText(f"{self.sharpen_slider.value()}%")
        self.view.set_adjustments(
            self.brightness_slider.value() / 100,
            self.sharpen_slider.value(),
        )

    def reset_lighting(self):
        """Return brightness and sharpening to their neutral values."""
        self.brightness_slider.setValue(100)
        self.sharpen_slider.setValue(0)

    def _update_stamp_labels(self, *_):
        """Show the active stamp dimensions and transparency in the palette."""
        self.stamp_size_label.setText(f"{self.stamp_size_slider.value()} px")
        self.opacity_label.setText(f"{self.opacity_slider.value()}%")

    def _update_stamp_fields(self, *_):
        """Show text, date, color, or image controls relevant to the chosen stamp kind."""
        kind = self.stamp_type_combo.currentData()
        self.stamp_text.setEnabled(kind in {"text", "seal"})
        self.stamp_image_button.setEnabled(kind == "image")
        self.stamp_color_button.setEnabled(kind != "image")

    def choose_stamp_image(self):
        """Select a local image file to use as the configurable stamp artwork."""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose stamp image",
            "",
            "Image files (*.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if path:
            self.stamp_image_path = path
            self.stamp_image_button.setText("Stamp image selected")

    def choose_stamp_color(self):
        """Choose a color for generated text and seal stamps."""
        color = QColorDialog.getColor(self.stamp_color, self, "Stamp color")
        if color.isValid():
            self.stamp_color = color
            self.stamp_color_button.setText(f"Stamp color: {color.name()}")
            self.stamp_color_button.setStyleSheet(
                f"background-color: {color.name()}; color: white; "
                "border-radius: 8px; padding: 6px;"
            )

    def _build_stamp_image(self):
        """Render the selected text, date, seal, or image with the chosen size and opacity."""
        kind = self.stamp_type_combo.currentData()
        size = self.stamp_size_slider.value()
        opacity = self.opacity_slider.value() / 100
        color = self.stamp_color
        if kind == "image":
            if not self.stamp_image_path:
                self.stamp_status_label.setText("Choose a stamp image first.")
                return None
            source = QImage(self.stamp_image_path)
            if source.isNull():
                self.stamp_status_label.setText("The selected stamp image could not be read.")
                return None
            source = source.scaled(
                size,
                size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            image = QImage(source.size(), QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            painter.setOpacity(opacity)
            painter.drawImage(0, 0, source)
            painter.end()
            return image

        seal = kind == "seal"
        side = max(48, size)
        width = side if seal else max(side, int(side * 2.2))
        height = side if seal else max(36, int(side * 0.5))
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(opacity)
        pen = QPen(color)
        pen.setWidth(max(1, round(side / 48)))
        painter.setPen(pen)
        if seal:
            painter.drawEllipse(2, 2, width - 4, height - 4)
            painter.drawEllipse(8, 8, width - 16, height - 16)
            text = self.stamp_text.text().strip() or "SEAL"
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(max(9, int(side * 0.11)))
            painter.setFont(font)
            painter.drawText(
                QRectF(side * 0.16, side * 0.32, side * 0.68, side * 0.36),
                int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
                text,
            )
        else:
            text = date.today().isoformat() if kind == "date" else self.stamp_text.text()
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(max(10, int(height * 0.48)))
            painter.setFont(font)
            painter.drawText(
                QRectF(4, 2, width - 8, height - 4),
                int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
                text or "STAMP",
            )
        painter.end()
        return image

    def place_stamp_at(self, source_point):
        """Place the configured stamp centered on the clicked source-image point."""
        stamp = self._build_stamp_image()
        if stamp is None:
            return
        self.view.add_stamp(stamp, source_point)
        self.stamp_status_label.setText("Stamp placed. Click again to add another.")

    def set_brush_style(self, index):
        """Select a feathered-round or crisp-round erase/restore brush style."""
        self.view.finish_stroke()
        self.view.brush_style = self.brush_style_combo.itemData(index)
        self.view.update()

    def _update_history(self):
        """Enable Undo and Redo only when a brush stroke or stamp action exists."""
        self.undo_button.setEnabled(self.view.can_undo)
        self.redo_button.setEnabled(self.view.can_redo)

    def edited_image(self):
        """Return the cutout with placed stamp layers composited into its pixels."""
        return self.view.composited_image()

    def accept(self):
        """Finish any active stroke before committing this editor session."""
        self.view.finish_stroke()
        super().accept()

    def reject(self):
        """Discard the editing session and detach any pending preview render."""
        self.view.invalidate_adjustment_render()
        super().reject()

    def done(self, result):
        """Stop accepting preview results after Apply or Cancel closes the window."""
        self.view.invalidate_adjustment_render()
        super().done(result)
