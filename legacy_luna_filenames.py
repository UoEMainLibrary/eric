"""Canonical filename handling for legacy LUNA reproduction identifiers."""

import re


IMAGE_EXTENSION_RE = re.compile(r"\.(?:tiff?|jpe?g|png|jp2)$", re.IGNORECASE)
LUNA_REPRO_MARKER_RE = re.compile(r"([cd])(?:-\d+)?$", re.IGNORECASE)


def canonical_legacy_luna_filename(value):
    """Add the known EDC extension to an extensionless LUNA repro ID.

    LUNA ``...c`` identifiers are TIFFs in EDC; ``...d`` identifiers are
    JPEGs. Values without either marker are left untouched because guessing an
    extension for those would be unsafe.
    """
    filename = (value or "").strip()
    if not filename or IMAGE_EXTENSION_RE.search(filename):
        return filename

    marker = LUNA_REPRO_MARKER_RE.search(filename)
    if not marker:
        return filename
    extension = "tif" if marker.group(1).lower() == "c" else "jpg"
    return f"{filename}.{extension}"
