"""Presentation helpers for package mail only; no external image loads."""

import base64
import binascii
from email import policy as email_policy
from email.message import MIMEPart
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from django.core.mail import EmailMultiAlternatives
from PIL import Image

from .auth import DomainError

DEFAULT_SUBJECT = "Unterlagen {company} – {period} – Paket {version}"
DEFAULT_BODY = "Guten Tag,\n\nanbei die Unterlagen für {company}, {period}.\n{notes}\n"
PROJECT_URL = "https://github.com/pfriedrich84/lazy-accountant"
MONTHS = (
    "Januar",
    "Februar",
    "März",
    "April",
    "Mai",
    "Juni",
    "Juli",
    "August",
    "September",
    "Oktober",
    "November",
    "Dezember",
)
MAX_LOGO_BYTES = 256 * 1024


def format_periods(periods):
    return ", ".join(f"{MONTHS[int(period[5:7]) - 1]} {period[:4]}" for period in periods)


def normalize_logo(value):
    """Store a small, re-encoded PNG, not a user-provided data URL or original file."""
    if value == "":
        return ""
    try:
        if not isinstance(value, str) or len(value) > 4 * ((MAX_LOGO_BYTES + 2) // 3):
            raise ValueError
        raw = base64.b64decode(value, validate=True)
        if len(raw) > MAX_LOGO_BYTES:
            raise ValueError
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as image:
            if max(image.size) > 2048 or getattr(image, "n_frames", 1) != 1:
                raise ValueError
            logo = image.convert("RGBA")
            logo.thumbnail((144, 84), Image.Resampling.LANCZOS)
            logo.info.clear()
            output = BytesIO()
            logo.save(output, format="PNG", optimize=True)
    except ValueError, binascii.Error, OSError, Image.DecompressionBombError:
        raise DomainError(
            "Firmenlogo muss ein PNG oder JPEG (max. 256 KiB und 2048 × 2048 Pixel) sein."
        ) from None
    return base64.b64encode(output.getvalue()).decode("ascii")


class PackageEmail(EmailMultiAlternatives):
    def __init__(self, *args, inline_images, **kwargs):
        super().__init__(*args, **kwargs)
        self.inline_images = inline_images

    def message(self, *, policy=email_policy.default):
        message = super().message(policy=policy)
        html = message.get_body(preferencelist=("html",))
        html.make_related()
        for cid, content in self.inline_images.items():
            part = MIMEPart(policy=policy)
            part.set_content(content, maintype="image", subtype="png", disposition="inline", cid=f"<{cid}>")
            html.attach(part)
        return message


@lru_cache(maxsize=1)
def product_icon():
    return Path(__file__).with_name("mail_assets").joinpath("lazy-accountant-icon.png").read_bytes()
