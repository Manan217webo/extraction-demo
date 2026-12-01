"""Images as source documents: every standard format becomes a PDF on arrival,
the same image always becomes the same PDF, and uploads and file-server scans
store the PDF while keeping (and auditing) the original image."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import intake  # noqa: E402
from test_access import signed_in, world  # noqa: E402,F401


def page_image(size=(1240, 1754), mode="RGB", colour="white") -> Image.Image:
    from PIL import ImageDraw
    image = Image.new(mode, size, colour)
    # A line of "ink", so the page isn't blank.
    ImageDraw.Draw(image).line([(100, 200), (min(1100, size[0] - 10), 200)], fill="black", width=4)
    return image


def encode(image: Image.Image, fmt: str, **kw) -> bytes:
    out = io.BytesIO()
    image.save(out, fmt, **kw)
    return out.getvalue()


def pdf_pages(data: bytes) -> list[tuple[float, float]]:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(data)
    try:
        return [doc[i].get_size() for i in range(len(doc))]
    finally:
        doc.close()


# --------------------------------------------------------------------------- formats


@pytest.mark.parametrize("name,fmt,mode", [
    ("scan.jpg", "JPEG", "RGB"),
    ("scan.jpeg", "JPEG", "L"),
    ("scan.png", "PNG", "RGB"),
    ("scan.png", "PNG", "RGBA"),
    ("scan.bmp", "BMP", "RGB"),
    ("scan.gif", "GIF", "RGB"),
    ("scan.webp", "WEBP", "RGB"),
    ("scan.tif", "TIFF", "RGB"),
    ("scan.tiff", "TIFF", "1"),
])
def test_every_standard_image_format_becomes_a_one_page_pdf(name, fmt, mode):
    data = encode(page_image(mode=mode), fmt)
    pdf, info = intake.as_pdf(name, data)
    assert pdf.startswith(b"%PDF-")
    assert len(pdf_pages(pdf)) == 1
    assert info["original_format"] == Path(name).suffix.lstrip(".")
    assert info["original_bytes"] == len(data) and info["pages"] == 1


@pytest.mark.skipif(not intake.HEIF, reason="pillow-heif not installed")
def test_iphone_heic_photo_becomes_a_pdf():
    data = encode(page_image(), "HEIF")
    pdf, info = intake.as_pdf("IMG_0042.HEIC", data)
    assert len(pdf_pages(pdf)) == 1 and info["original_format"] == "heic"


def test_multi_page_tiff_keeps_every_page():
    pages = [page_image(), page_image(colour="#f4f4f4"), page_image()]
    data = encode(pages[0], "TIFF", save_all=True, append_images=pages[1:])
    pdf, info = intake.as_pdf("fax.tiff", data)
    assert len(pdf_pages(pdf)) == 3 and info["pages"] == 3


def test_sixteen_bit_scan_is_not_washed_out():
    wide = Image.new("I;16", (800, 1100), 50000)
    for y in range(300, 308):  # a stroke of ink, thick enough to survive rendering
        for x in range(100, 700):
            wide.putpixel((x, y), 2000)
    pdf, _ = intake.as_pdf("scan16.png", encode(wide, "PNG"))
    import pypdfium2 as pdfium
    page = pdfium.PdfDocument(pdf)[0].render(scale=1).to_pil().convert("L")
    low, high = page.getextrema()
    assert low < 60 and high > 200  # dark ink stays dark, paper stays light


def test_a_phone_photo_taken_sideways_is_turned_upright():
    landscape = page_image(size=(1754, 1240))
    exif = Image.Exif()
    exif[0x0112] = 6  # "rotate 90° clockwise to view"
    pdf, _ = intake.as_pdf("photo.jpg", encode(landscape, "JPEG", exif=exif))
    width, height = pdf_pages(pdf)[0]
    assert height > width


def test_pages_are_sized_like_a_printed_sheet_whatever_the_camera_wrote():
    photo = page_image(size=(3024, 4032))
    pdf, _ = intake.as_pdf("photo.jpg", encode(photo, "JPEG", dpi=(72, 72)))
    width, height = pdf_pages(pdf)[0]
    assert height == pytest.approx(11 * 72, abs=1)
    assert width == pytest.approx(11 * 72 * 3024 / 4032, abs=1)


def test_same_image_always_gives_the_same_pdf():
    data = encode(page_image(), "PNG")
    assert intake.as_pdf("a.png", data)[0] == intake.as_pdf("b.png", data)[0]


# --------------------------------------------------------------------------- refusals


def test_a_pdf_passes_through_untouched_even_with_an_image_name():
    pdf = b"%PDF-1.4\n" + b"x" * 100
    assert intake.as_pdf("misnamed.jpg", pdf) == (pdf, None)
    assert intake.as_pdf("form.pdf", pdf) == (pdf, None)


def test_a_damaged_image_is_refused_with_a_sentence():
    with pytest.raises(intake.IntakeError, match="couldn't be read as an image"):
        intake.as_pdf("broken.jpg", b"\xff\xd8\xff" + b"\x00" * 500)


def test_an_image_named_pdf_is_refused():
    with pytest.raises(intake.IntakeError, match="isn't a readable PDF"):
        intake.as_pdf("form.pdf", encode(page_image(), "PNG"))


def test_unsupported_types_are_refused():
    assert not intake.is_supported("notes.docx") and not intake.is_supported("data.csv")
    with pytest.raises(intake.IntakeError, match="Only PDF"):
        intake.as_pdf("notes.docx", b"PK\x03\x04" + b"x" * 100)


def test_download_name_is_always_a_pdf():
    assert intake.pdf_name("Visit 2.jpg") == "Visit 2.pdf"
    assert intake.pdf_name("Visit 2.pdf") == "Visit 2.pdf"


# --------------------------------------------------------------------------- the app


def _audit(action):
    import db
    from sqlalchemy import select

    async def go():
        async with db.session() as s:
            return (await s.execute(select(db.AuditEvent).where(db.AuditEvent.action == action)
                                    .order_by(db.AuditEvent.seq))).scalars().all()
    return asyncio.run(go())


def test_an_uploaded_photo_is_stored_as_a_pdf_and_the_photo_kept(world, monkeypatch):
    import blobstore
    import fields

    async def no_headers(*_a, **_k):
        raise fields.ExtractionUnavailable("not in this test")

    monkeypatch.setattr(fields, "configured", lambda: True)
    monkeypatch.setattr(fields, "extract_page_headers", no_headers)
    photo = encode(page_image(), "JPEG", quality=95)

    c = signed_in("jsmith")
    up = c.post("/api/documents", files={"file": ("Visit 2 photo.jpg", photo, "image/jpeg")})
    assert up.status_code == 200, up.text
    doc = up.json()["document_id"]

    stored = c.get(f"/api/docs/{doc}/file")
    assert stored.status_code == 200
    assert stored.content.startswith(b"%PDF-")
    assert 'filename="Visit 2 photo.pdf"' in stored.headers["content-disposition"]

    converted = _audit("file.ingested")[-1].details["converted_from"]
    assert converted["original_format"] == "jpg" and converted["original_bytes"] == len(photo)
    assert asyncio.run(blobstore.get(converted["original_sha256"])) == photo


def test_unsupported_upload_is_refused_with_the_accepted_types(world):
    c = signed_in("jsmith")
    up = c.post("/api/documents", files={"file": ("notes.docx", b"x" * 20000, "application/msword")})
    assert up.status_code == 400 and "JPG" in up.json()["detail"]


def test_images_on_a_file_server_are_listed_and_scanned_as_pdfs(world, tmp_path):
    folder = tmp_path / "s1"
    photo = encode(page_image(), "PNG")
    (folder / "Visit 3.png").write_bytes(photo)
    (folder / "notes.txt").write_text("not a document")

    c = signed_in("jsmith")
    listed = c.get("/api/sources/s1/browse").json()["entries"]
    names = {e["name"]: e for e in listed}
    assert "Visit 3.png" in names and "notes.txt" not in names
    assert names["Visit 3.png"]["status"] == "new"

    preview = c.post("/api/batches/preview", json={"source_id": "s1", "paths": ["Visit 3.png"]})
    assert preview.status_code == 200, preview.text
    sha = preview.json()["files"][0]["sha256"]
    assert sha == __import__("blobstore").sha256_of(intake.as_pdf("Visit 3.png", photo)[0])

    batch = c.post("/api/batches", json={"source_id": "s1", "files": [{"path": "Visit 3.png"}]})
    assert batch.status_code == 200, batch.text
    added = _audit("document.version_added")[-1]
    assert added.details["sha256"] == sha
    assert added.details["converted_from"]["original_format"] == "png"

    # Scanned once, the same photo reads as processed, not as changed.
    again = {e["name"]: e for e in c.get("/api/sources/s1/browse").json()["entries"]}
    assert again["Visit 3.png"]["status"] in ("processing", "processed")


def test_only_tiff_frames_are_pages_an_animated_gif_is_one_picture():
    frames = [page_image(), page_image(colour="#eeeeee"), page_image()]
    data = encode(frames[0], "GIF", save_all=True, append_images=frames[1:], duration=200)
    pdf, info = intake.as_pdf("animated.gif", data)
    assert len(pdf_pages(pdf)) == 1 and info["pages"] == 1
