"""Shared print presets for preview, naming and selectable-resolution export."""

from dataclasses import dataclass

DEFAULT_DPI = 300
SUPPORTED_DPI = (300, 600)
DPI = (DEFAULT_DPI, DEFAULT_DPI)


@dataclass(frozen=True)
class PhotoSize:
    """Describe one physical print format and its portable filename suffix."""

    label: str
    short_label: str
    mm: tuple[float, float]
    suffix: str

    def pixels_at(self, dpi=DEFAULT_DPI):
        """Return whole-pixel dimensions for this print size at the requested DPI."""
        if dpi not in SUPPORTED_DPI:
            raise ValueError(f"Unsupported export resolution: {dpi}")
        return tuple(round(mm / 25.4 * dpi) for mm in self.mm)

    @property
    def pixels(self):
        """Return the default 300-DPI pixel dimensions for this print size."""
        return self.pixels_at()

    def description_at(self, dpi=DEFAULT_DPI):
        """Describe the print size, raster dimensions and selected export resolution."""
        width, height = self.pixels_at(dpi)
        return f"{self.label} · {width} × {height} pixels · {dpi} pixels/inch · White PNG"

    @property
    def description(self):
        """Describe this print size using the default resolution."""
        return self.description_at()


PHOTO_SIZES = {
    "2x2": PhotoSize("2 × 2 inches", "2×2", (50.8, 50.8), "2x2"),
    "1x1": PhotoSize("1 × 1 inch", "1×1", (25.4, 25.4), "1x1"),
    "passport": PhotoSize(
        "Philippine passport · 35 × 45 mm", "Passport", (35.0, 45.0), "Passport_35x45mm"
    ),
}
