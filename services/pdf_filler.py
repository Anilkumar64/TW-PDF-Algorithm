"""Static overlays on the original pages. All coordinates are in PDF points."""

from core.formatting import format_currency
from services.timing import phase
from services import application_script
from services.application_layout import MARK_FONT, prepare_application, render_photos
from decimal import Decimal
from pathlib import Path
from pydantic import TypeAdapter, ValidationError
from models.kfs_schema import Amount, money_input

import pymupdf as fitz
from services.errors import DocumentError, field_overflow
from services.pdf_validator import Entry, Manifest, photo_digest, validate_output

CURRENCY = TypeAdapter(Amount)

def display(value, financial=False):
    """Format booleans and decimals for display while preserving financial text spacing."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, Decimal):
        return (
            format(value, "f")
            if value != value.to_integral_value()
            else str(int(value))
        )
    return str(value) if financial else str(value).strip()


@phase("staticFieldMs")
def populate(doc, mapping, data, manifest, financial=False):
    """Draw mapped values, record their placements and return unused input keys."""
    fields = mapping["fields"]
    manifest.configured.update(fields)
    for key, field in fields.items():
        spec = {**mapping["defaults"], **field}
        required = field["required"]
        if required:
            manifest.required.add(key)
        value = data.get(field.get("source", key))
        missing = value is None or isinstance(value, str) and not value.strip()
        if missing:
            policy = spec["null_policy"]
            if policy == "error" or required and policy != "na":
                raise DocumentError("REQUIRED_FIELD_MISSING", f"Missing field {key}.")
            if policy == "blank":
                manifest.skipped[key] = "blank"
                continue
            text = "NA"
        else:
            text = display(value, financial)
            if financial and spec.get("format") == "currency":
                try:
                    amount = CURRENCY.validate_python(money_input(value))
                except (ValueError, ValidationError):
                    raise DocumentError(
                        "INVALID_FINANCIAL_DATA", f"Invalid currency in {key}."
                    ) from None
                text = format_currency(amount)
        if (
            required
            and financial
            and text.strip().upper() in ("NA", "N/A", "NULL", "NONE")
            and spec["null_policy"] != "na"
        ):
            raise DocumentError("REQUIRED_FIELD_MISSING", f"Missing disclosure {key}.")
        regional = not text.isascii() and spec["font_name"] != "ApplicationMarks"
        if any(
            ord(c) < 32 and c != "\n" or ord(c) == 127 for c in text
        ):
            raise DocumentError("INVALID_REQUEST", f"Unsupported characters in {key}.")
        page_index = spec["page"] - 1
        page = doc[page_index]
        size, minimum = spec["font_size"], spec["minimum_font_size"]
        mark = spec["font_name"] == "ApplicationMarks"
        font = fitz.Font(fontfile=str(MARK_FONT)) if mark else fitz.Font(spec["font_name"])
        style = dict(fontname=spec["font_name"], color=spec.get("color", (0, 0, 0)))
        if mark:
            style["fontfile"] = str(MARK_FONT)
        typ = spec["type"]
        if typ == "checkbox":
            option = str(value).strip().lower() if isinstance(value, bool) and not financial else text.lower()
            if (
                key in ("gender", "co_applicant_gender")
                and option == "other"
                and "other" not in spec["options"]
            ):
                option = "others"
            pos = spec["options"].get(option)
            if pos is None:
                raise DocumentError(
                    "INVALID_REQUEST", f"Unknown checkbox option for {key}."
                )
            text = spec.get("mark", "X")
            x, y = pos["x"], pos["y"]
            width = font.text_length(text, fontsize=size)
        elif typ == "text":
            x, y, width = spec["x"], spec["y"], spec["max_width"]
        align = ("left", "center", "right").index(spec["alignment"])
        parts = application_script.runs(text, key) if regional else ()
        while True:
            shape = page.new_shape()
            if regional:
                # Keep the physical top of the field fixed during smaller font retries.
                baseline = None if typ == "textbox" else y
                rect = (fitz.Rect(spec["rect"]) if baseline is None else
                        fitz.Rect(x, y - spec["font_size"] * font.ascender,
                                  x + width, y - size * font.descender))
                fits = page.rect.contains(rect) and application_script.draw_value(
                    page, parts, text, rect, baseline, size, align)
            elif typ == "textbox" and spec.get("vertical_alignment") == "middle":
                rect = fitz.Rect(spec["rect"])
                advance = font.text_length(text, fontsize=size)
                height = size * (font.ascender - font.descender)
                fits = "\n" not in text and advance <= rect.width and height <= rect.height
                if fits:
                    x = rect.x0 + (rect.width - advance) * align / 2
                    baseline = (rect.y0 + rect.y1 + size * (font.ascender + font.descender)) / 2
                    fits = shape.insert_text((x, baseline), text, fontsize=size, **style) == 1
            elif typ == "textbox":
                rect = fitz.Rect(spec["rect"])
                # MuPDF can split an identifier inside a word. Reduce the font
                # first so extracted account numbers and other tokens stay intact.
                words_fit = all(
                    font.text_length(word, fontsize=size) <= rect.width
                    for word in text.split()
                )
                fits = words_fit and (
                    shape.insert_textbox(
                        rect, text, fontsize=size, align=align, **style
                    )
                    >= 0
                )
            else:
                rect = fitz.Rect(
                    x, y - size * font.ascender, x + width, y - size * font.descender
                )
                advance = font.text_length(text, fontsize=size)
                fits = "\n" not in text and advance <= width + 0.0001
                if fits:
                    offset = (width - advance) * align / 2
                    fits = (
                        shape.insert_text((x + offset, y), text, fontsize=size, **style)
                        == 1
                    )
            if fits and page.rect.contains(rect):
                if not regional:
                    shape.commit()
                manifest.entries.append(
                    Entry(key, page_index, rect, text, size, minimum, regional=regional)
                )
                break
            if size == minimum:
                if spec["overflow_policy"] == "skip" and not required:
                    manifest.skipped[key] = "overflow"
                    break
                raise field_overflow(key, page_index + 1, mapping["language"])
            size = max(minimum, size - 0.25)
    return sorted(set(data) - {f.get("source", k) for k, f in fields.items()})


def fill_pdf(template_path, mapping, data):
    """Fill and validate an application and return PDF bytes, page count and unmapped keys."""
    source = (
        template_path
        if isinstance(template_path, bytes)
        else Path(template_path).read_bytes()
    )
    manifest = Manifest()
    with (
        fitz.open(stream=source, filetype="pdf") as doc,
        fitz.open(stream=source, filetype="pdf") as original,
    ):
        mapping, data = prepare_application(mapping, data)
        render_photos(doc, mapping, data, manifest)
        # Capture the intended frame before other overlays and serialization.
        manifest.photo_digests = {
            index: photo_digest(doc[index], rect)
            for index, rect in manifest.photo_regions.items()
        }
        unmapped = populate(doc, mapping, data, manifest)
        result = doc.tobytes(garbage=3, deflate=True, no_new_id=True)
        count = validate_output(result, original, manifest)
        return result, count, unmapped
