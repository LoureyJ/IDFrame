"""Non-destructive alpha-mask edits with bounded, stroke-level undo history."""

import math

from PIL import Image, ImageChops, ImageDraw, ImageFilter


class MaskDocument:
    """Keep portrait colors immutable while editing opacity in source coordinates."""

    def __init__(self, cutout, history_limit_bytes=64 * 1024 * 1024):
        """Copy the source and establish a bounded history of changed alpha regions."""
        self._source = cutout.convert("RGBA").copy()
        self._alpha = self._source.getchannel("A")
        self._before = None
        self._undo = []
        self._redo = []
        self.history_limit_bytes = max(0, int(history_limit_bytes))

    @property
    def can_undo(self):
        """Report whether a completed stroke remains in undo history."""
        return bool(self._undo)

    @property
    def can_redo(self):
        """Report whether an undone stroke can be reapplied."""
        return bool(self._redo)

    @property
    def history_bytes(self):
        """Count retained before/after alpha bytes across both history directions."""
        return sum(
            before.width * before.height * 2 for _, before, _ in self._undo + self._redo
        )

    def image(self, bounds=None):
        """Return independent cutout pixels, optionally restricted to a changed region."""
        result = self._source.copy() if bounds is None else self._source.crop(bounds)
        result.putalpha(self._alpha if bounds is None else self._alpha.crop(bounds))
        return result

    def begin_stroke(self):
        """Snapshot only alpha once, allowing many pointer samples to form one step."""
        if self._before is None:
            self._before = self._alpha.copy()

    def erase_segment(self, start, end, diameter, brush_style="soft_rounded"):
        """Erase a clipped segment with the selected rounded or pixel-hard brush."""
        return self._paint_segment(
            start, end, diameter, restore=False, brush_style=brush_style
        )

    def restore_segment(self, start, end, diameter, brush_style="soft_rounded"):
        """Restore original pixels through the selected brush, including removed areas."""
        return self._paint_segment(
            start, end, diameter, restore=True, brush_style=brush_style
        )

    def _paint_segment(self, start, end, diameter, *, restore, brush_style):
        """Apply a feathered round or crisp round Fireworks-inspired mask stroke."""
        if brush_style not in {"soft_rounded", "pixel_hard"}:
            raise ValueError("Unsupported cleanup brush style")
        values = (*start, *end, diameter)
        if not all(math.isfinite(value) for value in values) or diameter <= 0:
            raise ValueError("Brush coordinates must be finite and size positive")
        radius = diameter / 2
        width, height = self._alpha.size
        # A clearly visible feather (kept within the drawn circle) distinguishes
        # Soft Rounded from the fully opaque Pixel Hard brush at normal zoom.
        soft_edge = max(1.0, diameter * 0.14) if brush_style == "soft_rounded" else 0
        padding = math.ceil(soft_edge * 3 + 2)
        bounds = (
            max(0, math.floor(min(start[0], end[0]) - radius - padding)),
            max(0, math.floor(min(start[1], end[1]) - radius - padding)),
            min(width, math.ceil(max(start[0], end[0]) + radius + padding + 1)),
            min(height, math.ceil(max(start[1], end[1]) + radius + padding + 1)),
        )
        left, top, right, bottom = bounds
        if right <= left or bottom <= top:
            return
        self.begin_stroke()
        scale = 4
        shape = Image.new("L", ((right - left) * scale, (bottom - top) * scale))
        draw = ImageDraw.Draw(shape)
        points = [((x - left) * scale, (y - top) * scale) for x, y in (start, end)]
        brush_width = max(1, round(diameter * scale))
        draw.line(points, fill=255, width=brush_width)
        scaled_radius = radius * scale
        for x, y in points:
            draw.ellipse(
                (x - scaled_radius, y - scaled_radius,
                 x + scaled_radius, y + scaled_radius),
                fill=255,
            )
        brush = shape
        if brush_style == "soft_rounded":
            brush = brush.filter(ImageFilter.GaussianBlur(soft_edge * scale))
            peak = max(1, brush.getextrema()[1])
            brush = brush.point(lambda value: min(255, round(value * 255 / peak)))
            core = Image.new("L", shape.size)
            core_draw = ImageDraw.Draw(core)
            core_radius = max(0, radius - soft_edge) * scale
            core_width = max(1, round((diameter - 2 * soft_edge) * scale))
            core_draw.line(points, fill=255, width=core_width)
            for x, y in points:
                core_draw.ellipse(
                    (x - core_radius, y - core_radius,
                     x + core_radius, y + core_radius), fill=255
                )
            brush = ImageChops.lighter(brush, core)
        # Keep both styles inside the same round brush boundary shown by the cursor.
        brush = ImageChops.multiply(brush, shape)
        brush = brush.resize((right - left, bottom - top), Image.Resampling.BOX)
        current = self._alpha.crop(bounds)
        patch = (
            Image.composite(Image.new("L", current.size, 255), current, brush)
            if restore
            else ImageChops.multiply(current, ImageChops.invert(brush))
        )
        self._alpha.paste(patch, (left, top))
        return bounds

    def clone_segment(self, source, source_origin, destination_start, destination_end,
                      diameter, brush_style="soft_rounded"):
        """Paint a sampled source patch into the portrait using the selected round brush."""
        if brush_style not in {"soft_rounded", "pixel_hard"}:
            raise ValueError("Unsupported cleanup brush style")
        start = destination_start
        end = destination_end
        radius = diameter / 2
        width, height = self._alpha.size
        soft_edge = max(1.0, diameter * 0.14) if brush_style == "soft_rounded" else 0
        padding = math.ceil(soft_edge * 3 + 2)
        bounds = (
            max(0, math.floor(min(start[0], end[0]) - radius - padding)),
            max(0, math.floor(min(start[1], end[1]) - radius - padding)),
            min(width, math.ceil(max(start[0], end[0]) + radius + padding + 1)),
            min(height, math.ceil(max(start[1], end[1]) + radius + padding + 1)),
        )
        left, top, right, bottom = bounds
        if right <= left or bottom <= top:
            return None
        scale = 4
        shape = Image.new("L", ((right - left) * scale, (bottom - top) * scale))
        draw = ImageDraw.Draw(shape)
        points = [((x - left) * scale, (y - top) * scale) for x, y in (start, end)]
        brush_width = max(1, round(diameter * scale))
        draw.line(points, fill=255, width=brush_width)
        scaled_radius = radius * scale
        for x, y in points:
            draw.ellipse((x - scaled_radius, y - scaled_radius,
                          x + scaled_radius, y + scaled_radius), fill=255)
        brush = shape
        if brush_style == "soft_rounded":
            brush = shape.filter(ImageFilter.GaussianBlur(soft_edge * scale))
            peak = max(1, brush.getextrema()[1])
            brush = brush.point(lambda value: min(255, round(value * 255 / peak)))
            core = Image.new("L", shape.size)
            core_draw = ImageDraw.Draw(core)
            core_radius = max(0, radius - soft_edge) * scale
            core_width = max(1, round((diameter - 2 * soft_edge) * scale))
            core_draw.line(points, fill=255, width=core_width)
            for x, y in points:
                core_draw.ellipse(
                    (x - core_radius, y - core_radius,
                     x + core_radius, y + core_radius), fill=255
                )
            brush = ImageChops.lighter(brush, core)
            brush = ImageChops.multiply(brush, shape)
        brush = brush.resize((right - left, bottom - top), Image.Resampling.BOX)
        source_x = round(source_origin[0] + left - destination_start[0])
        source_y = round(source_origin[1] + top - destination_start[1])
        sampled = Image.new("RGBA", (right - left, bottom - top))
        source_box = (
            max(0, source_x), max(0, source_y),
            min(source.width, source_x + right - left),
            min(source.height, source_y + bottom - top),
        )
        if source_box[2] > source_box[0] and source_box[3] > source_box[1]:
            sampled.paste(source.crop(source_box),
                          (source_box[0] - source_x, source_box[1] - source_y))
        current = self.image(bounds)
        before = current.copy()
        blended = Image.composite(sampled, current, brush)
        self._source.paste(blended.convert("RGB"), (left, top))
        self._alpha.paste(blended.getchannel("A"), (left, top))
        return bounds, before

    def replace_region(self, bounds, image):
        """Restore an exact full-color and alpha patch for clone-stamp undo or redo."""
        left, top, right, bottom = bounds
        patch = image.convert("RGBA")
        self._source.paste(patch.convert("RGB"), (left, top))
        self._alpha.paste(patch.getchannel("A"), (left, top))

    def end_stroke(self):
        """Retain a changed stroke and report whether it created an undo action."""
        if self._before is None:
            return False
        bounds = ImageChops.difference(self._before, self._alpha).getbbox()
        if bounds is not None:
            self._undo.append(
                (bounds, self._before.crop(bounds), self._alpha.crop(bounds))
            )
            self._redo.clear()
            while self._undo and self.history_bytes > self.history_limit_bytes:
                self._undo.pop(0)
        self._before = None
        return bounds is not None

    def discard_redo(self):
        """Discard alpha redo steps after another kind of edit is added."""
        self._redo.clear()

    def undo(self):
        """Restore exact pre-stroke alpha without changing portrait RGB pixels."""
        self.end_stroke()
        if self._undo:
            entry = self._undo.pop()
            self._alpha.paste(entry[1], entry[0][:2])
            self._redo.append(entry)
            return entry[0]

    def redo(self):
        """Reapply exact post-stroke alpha from the most recent undone operation."""
        self.end_stroke()
        if self._redo:
            entry = self._redo.pop()
            self._alpha.paste(entry[2], entry[0][:2])
            self._undo.append(entry)
            return entry[0]
