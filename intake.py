"""Accept a source document as a PDF or as an image, and always hand on a PDF.

Every later step — rendering pages, the visit split, the scan viewer in the
browser, the boxes drawn on it, the crops sent to the EDC — works on a PDF. An
image (a phone photo, a flatbed scan saved as TIFF or JPEG) is therefore turned
into a PDF the moment it arrives, one page per image frame, and nothing after
this point needs to know it was ever an image.

The conversion is deterministic: the same image bytes always give the same PDF
bytes (fixed dates in the PDF, no random IDs). That matters because files are
recognised by the SHA-256 of what is stored — "this form was already scanned"
must still work when the same photo is scanned twice.

Pages are sized as a printed sheet: the longer side of the image becomes 11
inches, whatever resolution the camera wrote, so the server renders an image
page at the same size as a scanned PDF page. Very large photos are scaled down
to about 300 dpi at that size first; that is more detail than any read needs.
"""

from __future__ import annotations

import io
import logging
import time
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps, UnidentifiedImageError

log = logging.getLogger("extraction.intake")

try:  # iPhone photos. Optional: without it, HEIC is simply not offered.
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF = True
except Exception:  # pragma: no cover - depends on the platform wheel
    HEIF = False

PDF_SUFFIXES = {".pdf"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
if HEIF:
    IMAGE_SUFFIXES |= {".heic", ".heif"}
SUPPORTED_SUFFIXES = PDF_SUFFIXES | IMAGE_SUFFIXES

# How the list of accepted types reads to a person.
FORMATS_LABEL = "PDF, JPG, PNG, TIFF, BMP, GIF, WebP" + (" or HEIC" if HEIF else "")

PAGE_INCHES = 11.0                 # the longer side of a page made from an image
MAX_SIDE_PX = int(PAGE_INCHES * 300)
JPEG_QUALITY = 92
MAX_FRAMES = 300                   # a multi-page TIFF is still one file
_FIXED_DATE = time.gmtime(946684800)  # 2000-01-01: keeps the output byte-identical


class IntakeError(ValueError):
    """The file can't be taken: not a supported type, or not readable as one."""


def suffix(name: str) -> str:
    return Path(name or "").suffix.lower()


def is_supported(name: str) -> bool:
    return suffix(name) in SUPPORTED_SUFFIXES


def is_image_name(name: str) -> bool:
    return suffix(name) in IMAGE_SUFFIXES


def looks_like_pdf(data: bytes) -> bool:
    # The header may follow a few bytes of junk; readers allow 1 KB.
    return b"%PDF-" in data[:1024]


def _frames(image: Image.Image) -> list[Image.Image]:
    count = getattr(image, "n_frames", 1) or 1
    # Only TIFF holds real pages. The extra frames of an animated GIF or WebP,
    # a phone's MPO photo (preview and depth images) or a HEIC burst are not
    # pages of the form: the first frame is the picture.
    if image.format != "TIFF" or count <= 1:
        return [image.copy()]
    if count > MAX_FRAMES:
        raise IntakeError(f"This image has {count} pages. Files can have at most {MAX_FRAMES}.")
    out = []
    for index in range(count):
        image.seek(index)
        out.append(image.copy())
    return out


def _page(frame: Image.Image) -> Image.Image:
    """One frame as an upright RGB or greyscale picture, no bigger than needed."""
    frame = ImageOps.exif_transpose(frame) or frame
    if frame.mode in ("RGBA", "LA", "PA") or (frame.mode == "P" and "transparency" in frame.info):
        # Transparent pixels become white paper, not black.
        rgba = frame.convert("RGBA")
        paper = Image.new("RGB", rgba.size, "white")
        paper.paste(rgba, mask=rgba.getchannel("A"))
        frame = paper
    elif frame.mode in ("I;16", "I;16B", "I;16L", "I", "F"):
        # 16-bit and float scans: map the range actually used onto 0–255,
        # rather than clipping everything above 255 to white.
        wide = frame.convert("F")
        low, high = wide.getextrema()
        span = (high - low) or 1.0
        frame = wide.point(lambda v: (v - low) * 255.0 / span).convert("L")
    elif frame.mode == "1":
        frame = frame.convert("L")
    elif frame.mode not in ("RGB", "L"):
        frame = frame.convert("RGB")
    longest = max(frame.size)
    if longest > MAX_SIDE_PX:
        scale = MAX_SIDE_PX / longest
        frame = frame.resize((max(1, round(frame.width * scale)), max(1, round(frame.height * scale))),
                             Image.Resampling.LANCZOS)
    return frame


def image_to_pdf(data: bytes, name: str = "") -> tuple[bytes, int]:
    """(PDF bytes, page count) for an image file. Raises IntakeError if unreadable."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            pages = [_page(frame) for frame in _frames(image)]
    except IntakeError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        label = f"“{name}”" if name else "This file"
        raise IntakeError(f"{label} couldn't be read as an image. It may be damaged, or saved "
                          "in a format other than its name says.") from exc
    if not pages:
        raise IntakeError("This image has no pages.")
    first, rest = pages[0], pages[1:]
    # One resolution for the whole file, from the first page: the longer side
    # becomes PAGE_INCHES. (Pillow's PDF writer takes a single value.)
    resolution = max(first.size) / PAGE_INCHES
    out = io.BytesIO()
    first.save(out, "PDF", save_all=True, append_images=rest, resolution=resolution,
               quality=JPEG_QUALITY, creationDate=_FIXED_DATE, modDate=_FIXED_DATE,
               producer="Webo Healthtech eSource", creator="eSource image intake")
    return out.getvalue(), len(pages)


def as_pdf(name: str, data: bytes) -> tuple[bytes, Optional[dict]]:
    """The file as a PDF, plus what was converted (None when it already was one).

    Decides by content as well as by name: a PDF saved with a .jpg name is
    taken as the PDF it is, and an image with a .pdf name is refused rather
    than misread."""
    if looks_like_pdf(data):
        return data, None
    if suffix(name) in PDF_SUFFIXES:
        raise IntakeError(f"“{name}” isn't a readable PDF." if name else "That isn't a readable PDF.")
    if not is_image_name(name):
        raise IntakeError(f"Only {FORMATS_LABEL} files can be added.")
    pdf, pages = image_to_pdf(data, name)
    info = {"original_name": name, "original_format": suffix(name).lstrip("."),
            "original_bytes": len(data), "pages": pages}
    log.info("converted %s (%s, %d bytes) to a %d-page PDF (%d bytes)",
             name, info["original_format"], len(data), pages, len(pdf))
    return pdf, info


def pdf_name(name: str) -> str:
    """A download name for the stored file, which is always a PDF."""
    return name if suffix(name) == ".pdf" else f"{Path(name).stem or 'document'}.pdf"
