"""Separate Qt alpha cleanup editor with source-space erase/restore and history."""

from PySide6.QtCore import Qt, QPointF, QRectF, Signal, QEvent, QTimer
from PySide6.QtGui import QPainter, QColor, QPen, QShortcut, QKeySequence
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
)
from PIL import ImageChops

from mask_document import MaskDocument
from portrait import adjust_cutout, MIN_BRIGHTNESS, MAX_BRIGHTNESS, MAX_SHARPEN
from qt_preview import image_to_qt


class EraserView(QWidget):
    """Paint cached pixels and translate pointer actions to original alpha coordinates."""

    history_changed = Signal()
    clone_sampled = Signal()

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
        self.clone_source = None
        self.clone_origin = None
        self.clone_offset = None
        self._clone_before = None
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

    def _refresh_patch(self, bounds, *, source_changed=False):
        """Replace only changed cached pixels, including fully transparent erasures."""
        if bounds is None:
            return
        if self._adjust_timer.isActive() or self._adjustment_active:
            self._adjustment_generation += 1
            self._adjustment_pending = True
            if not self._adjust_timer.isActive():
                self._adjust_timer.start()
            return
        if source_changed:
            patch = adjust_cutout(
                self.document.image(bounds),
                brightness=self.brightness,
                sharpen=self.sharpen,
            )
            self.adjusted_source.paste(patch, bounds[:2])
        else:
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

    def invalidate_adjustment_render(self):
        """Ignore queued image work after this editor closes."""
        self._render_closed = True
        self._adjustment_generation += 1
        self._adjustment_pending = False
        self._adjust_timer.stop()

    @property
    def can_undo(self):
        """Report whether a mask or clone-stamp operation can be undone."""
        return bool(self._undo_actions)

    @property
    def can_redo(self):
        """Report whether an undone mask or clone-stamp operation can be reapplied."""
        return bool(self._redo_actions)

    def set_clone_sample(self, point):
        """Capture a source patch and reset the aligned clone offset."""
        self.clone_source = self.document.image()
        self.clone_origin = (point.x(), point.y())
        self.clone_offset = None
        self.clone_sampled.emit()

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
            if self.brush_mode == "clone":
                if self.clone_source is None or self.clone_origin is None:
                    continue
                if self._clone_before is None:
                    self._clone_before = self.document.image()
                offset = self.clone_offset
                source_start = (
                    first.x() + offset[0],
                    first.y() + offset[1],
                )
                bounds = self.document.clone_segment(
                    self.clone_source, source_start,
                    (first.x(), first.y()), (last.x(), last.y()),
                    self.diameter, self.brush_style,
                )
                self._refresh_patch(bounds[0] if bounds else None, source_changed=True)
                continue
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
        if self._clone_before is not None:
            after = self.document.image()
            difference = ImageChops.difference(
                self._clone_before, after
            ).convert("RGB").getbbox()
            if difference:
                self._undo_actions.append((
                    "clone", difference, self._clone_before.crop(difference),
                    after.crop(difference),
                ))
                self._redo_actions.clear()
                self.document.discard_redo()
                self._adjustment_generation += 1
                self._adjustment_pending = True
                self._adjust_timer.start()
            self._clone_before = None
        self._previous = None
        self.history_changed.emit()

    def undo(self):
        """Undo the latest mask stroke or clone-stamp edit."""
        self.finish_stroke()
        if self._undo_actions:
            action = self._undo_actions.pop()
            if action[0] == "clone":
                self.document.replace_region(action[1], action[2])
                self.set_adjustments(self.brightness, self.sharpen)
            else:
                self._refresh_patch(self.document.undo())
            self._redo_actions.append(action)
            self.update()
        self.history_changed.emit()

    def redo(self):
        """Redo the latest undone mask or clone-stamp edit."""
        self.finish_stroke()
        if self._redo_actions:
            action = self._redo_actions.pop()
            if action[0] == "clone":
                self.document.replace_region(action[1], action[3])
                self.set_adjustments(self.brightness, self.sharpen)
            else:
                self._refresh_patch(self.document.redo())
            self._undo_actions.append(action)
            self.update()
        self.history_changed.emit()

    def composited_image(self):
        """Return the edited image with clone pixels committed to the document."""
        self.finish_stroke()
        return self.document.image()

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
        if (
            self._pointer is not None
            and self._pan_start is None
        ):
            radius = self.diameter * self.scale_factor / 2
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("white"), 3))
            painter.drawEllipse(self._pointer, radius, radius)
            color = (
                "#15803d" if self.brush_mode == "restore"
                else "#b45309" if self.brush_mode == "clone"
                else "#17243b"
            )
            painter.setPen(QPen(QColor(color), 1))
            painter.drawEllipse(self._pointer, radius, radius)
            if self.brush_mode == "clone" and self.clone_offset is not None:
                destination = self.view_to_source(self._pointer)
                source_pointer = self.source_to_view(
                    QPointF(
                        destination.x() + self.clone_offset[0],
                        destination.y() + self.clone_offset[1],
                    )
                )
                if bounds.contains(source_pointer):
                    painter.setPen(QPen(QColor("#0ea5e9"), 1))
                    painter.drawLine(
                        QPointF(source_pointer.x() - 7, source_pointer.y()),
                        QPointF(source_pointer.x() + 7, source_pointer.y()),
                    )
                    painter.drawLine(
                        QPointF(source_pointer.x(), source_pointer.y() - 7),
                        QPointF(source_pointer.x(), source_pointer.y() + 7),
                    )

    def mousePressEvent(self, event):
        """Paint with left-click or pan with Ctrl+left-drag using a hand cursor."""
        self.setFocus()
        control_held = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if event.button() == Qt.MouseButton.LeftButton and control_held:
            self._pan_start = event.position(), QPointF(self.pan)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            source_point = self.view_to_source(event.position())
            if self.brush_mode == "clone" and (
                self.clone_source is None
                or event.modifiers() & Qt.KeyboardModifier.AltModifier
            ):
                if (
                    0 <= source_point.x() < self.pixels.width()
                    and 0 <= source_point.y() < self.pixels.height()
                ):
                    self.set_clone_sample(source_point)
            else:
                if self.brush_mode == "clone":
                    self.finish_stroke()
                    destination = self.view_to_source(event.position())
                    if self.clone_offset is None:
                        self.clone_offset = (
                            self.clone_origin[0] - destination.x(),
                            self.clone_origin[1] - destination.y(),
                        )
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
                if self.brush_mode == "clone"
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
        """Create a portrait editor with a dock-style cleanup and clone-stamp palette."""
        super().__init__(parent)
        self.setWindowTitle("IDFrame — Edit portrait")
        self.setWindowModality(Qt.WindowModality.WindowModal)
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
        self.clone_button = QPushButton("Clone Stamp")
        self.tool_group = QButtonGroup(self)
        for button in (self.erase_button, self.restore_button, self.clone_button):
            button.setCheckable(True)
            self.tool_group.addButton(button)
            controls.addWidget(button)
        self.erase_button.setChecked(True)
        self.erase_button.clicked.connect(lambda: self.set_tool_mode("erase"))
        self.restore_button.clicked.connect(lambda: self.set_tool_mode("restore"))
        self.clone_button.clicked.connect(lambda: self.set_tool_mode("clone"))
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

        self.clone_status_label = QLabel(
            "Click the photo to choose a source. Alt-click later to change it."
        )
        self.clone_status_label.setWordWrap(True)
        controls.addWidget(self.clone_status_label)
        self.clone_status_label.hide()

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
            "Clone Stamp: click a source, then drag to clone. Alt-click changes the source. Ctrl+drag pans; wheel zooms."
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
        self.view.clone_sampled.connect(
            lambda: self.clone_status_label.setText(
                "Source set. Drag to clone; Alt-click to resample."
            )
        )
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
        """Select a cleanup tool while preserving brush size and style."""
        if mode not in {"erase", "restore", "clone"}:
            raise ValueError("Unsupported edit tool")
        self.view.finish_stroke()
        self.view.brush_mode = mode
        self.erase_button.setChecked(mode == "erase")
        self.restore_button.setChecked(mode == "restore")
        self.clone_button.setChecked(mode == "clone")
        self.brush_controls.setVisible(True)
        self.brush_style_combo.setVisible(True)
        self.clone_status_label.setVisible(mode == "clone")
        self.view.setCursor(
            Qt.CursorShape.PointingHandCursor
            if mode == "clone"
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

    def set_brush_style(self, index):
        """Select a feathered-round or crisp-round erase/restore brush style."""
        self.view.finish_stroke()
        self.view.brush_style = self.brush_style_combo.itemData(index)
        self.view.update()

    def _update_history(self):
        """Enable Undo and Redo only while reversible edits are available."""
        self.undo_button.setEnabled(self.view.can_undo)
        self.redo_button.setEnabled(self.view.can_redo)

    def edited_image(self):
        """Return the cutout with clone-stamp corrections."""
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
