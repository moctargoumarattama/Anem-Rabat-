"""Générateur de QR codes PNG nets et mis en cache pour le Studio Affiches ANEM Rabat."""

from __future__ import annotations

from functools import lru_cache
import io
import re

import segno

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


@lru_cache(maxsize=64)
def generate_qr_png_bytes(url: str, dark: str = "#0A291F") -> bytes:
    """Retourne un QR code PNG net et scannable (même origine, 0 dépendance externe)."""
    clean = url.strip()[:500]
    safe_dark = dark if _HEX_COLOR_RE.match(dark) else "#0A291F"
    qr = segno.make(clean, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=9, border=2, dark=safe_dark, light="#FFFFFF")
    return buf.getvalue()
