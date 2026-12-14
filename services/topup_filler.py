"""Prepare fixed Top-Up annexures once and render isolated request copies."""

from decimal import Decimal
import pymupdf as pdf
import base64
from io import BytesIO
from PIL import Image, ImageOps
from adapters.salesforce_topup import (
    ABSENT,
    TERMS_TYPE,
    check_terms_rows,
    resolve,
    terms_value,
)
from services.pdf_validator import photo_digest
from services.errors import DocumentError
from services.pdf_filler import populate
from services.pdf_validator import Manifest, validate_output


def prepare_topup(doc, mapping):
    """Remove only confirmed placeholders in a verified template copy."""
    for key, field in mapping["fields"].items():
        if not ("placeholder_words" in field or "placeholder" in field):
            continue
        page = doc[field["page"] - 1]
        rect = pdf.Rect(field["rect"])
        if "placeholder_words" in field:
            clip = pdf.Rect(field["placeholder_rect"])
            words = [
                w[4]
                for w in page.get_text("words")
                if clip.contains(pdf.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2))
            ]
            if words != field["placeholder_words"]:
                raise ValueError(f"Unexpected placeholder for {key}")
        else:
            (clip,) = page.search_for(field["placeholder"], clip=rect)
        page.add_redact_annot(clip, fill=False)
        page.apply_redactions(images=0, graphics=0)
    pages = {}
    for key, field in mapping["fields"].items():
        index = field["page"] - 1
        if index not in pages:
            # Extract glyphs once per page instead of rescanning it for every cell.
            pages[index] = [
                char["bbox"]
                for block in doc[index].get_text("rawdict")["blocks"]
                for line in block.get("lines", ())
                for span in line["spans"]
                for char in span["chars"]
                if char["c"].strip()
            ]
        left, top, right, bottom = field["rect"]
        if any(
            x1 > left and x0 < right and y1 > top and y0 < bottom
            for x0, y0, x1, y1 in pages[index]
        ):
            raise ValueError(f"Occupied Top-Up field {key}")
    return doc.tobytes(garbage=4, deflate=True)


def draw_signature(page, rect, value, manifest, key):
    """Render only an explicitly supplied signature and verify its visible frame."""
    try:
        if not isinstance(value, str):
            raise ValueError
        with Image.open(
            BytesIO(base64.b64decode(value, validate=True)), formats=("PNG", "JPEG")
        ) as image:
            if image.width * image.height > 4_000_000 or getattr(
                image, "is_animated", False
            ):
                raise ValueError
            picture = ImageOps.exif_transpose(image).convert("RGBA")
            picture.thumbnail((500, 200))
            flat = Image.new("RGB", picture.size, "white")
            flat.paste(picture, mask=picture.getchannel("A"))
            buf = BytesIO()
            flat.save(buf, format="PNG")
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
        raise DocumentError(
            "INVALID_REQUEST", f"Expected a PNG or JPEG signature in {key}."
        ) from None
    previous = photo_digest(page, rect)
    page.insert_image(rect, stream=buf.getvalue(), keep_proportion=True)
    current = photo_digest(page, rect)
    if current == previous:
        raise DocumentError("INVALID_REQUEST", f"Empty signature in {key}.")
    manifest.signatures.setdefault(page.number, []).append((rect, current))


def fill_annexure(req, templates):
    """Resolve the annexure, mark both legal options and verify the serialized PDF."""
    source, mapping = templates.resolve(req.formType, req.language)
    standard = req.formType == TERMS_TYPE
    if standard:
        check_terms_rows(req.data, mapping["fields"])
    manifest = Manifest()
    data = {}
    with pdf.open(stream=source, filetype="pdf") as doc:
        for key, field in list(mapping["fields"].items()):
            value = (
                terms_value(req.data, field) if standard else resolve(req.data, field)
            )
            if value is ABSENT:
                del mapping["fields"][key]
                continue
            if standard and "placeholder_rect" in field:
                page = doc[field["page"] - 1]
                clip = pdf.Rect(field["placeholder_rect"])
                manifest.replaced_placeholders.setdefault(page.number, []).append(clip)
                page.add_redact_annot(clip, fill=False)
                page.apply_redactions(images=0, graphics=0)
            if field["type"] == "image":
                if value is not None:
                    draw_signature(
                        doc[field["page"] - 1],
                        pdf.Rect(field["rect"]),
                        value,
                        manifest,
                        key,
                    )
                    del mapping["fields"][key]
                    continue
                field.update(type="textbox", format="text")
            if field["format"] == "city_tick" and value is not None:
                if value not in field["tick_centers"]:
                    raise DocumentError(
                        "INVALID_REQUEST", "Unsupported arbitration city."
                    )
                x, y = field["tick_centers"][value]
                page = doc[field["page"] - 1]
                page.draw_polyline(
                    [(x - 3, y), (x - 1, y + 2), (x + 3, y - 3)], width=1.25
                )
                manifest.ticks.setdefault(page.number, []).append(
                    pdf.Rect(x - 3, y - 3, x + 3, y + 2)
                )
                del mapping["fields"][key]
                continue
            if field["format"] == "disclosure" and isinstance(value, Decimal):
                field["format"] = "currency"
            field["source"] = key
            data[key] = value
        unused = populate(doc, mapping, data, manifest, financial=True)
        result = doc.tobytes(garbage=4, deflate=True)
    with pdf.open(stream=source, filetype="pdf") as original:
        count = validate_output(result, original, manifest)
    return result, count, unused
