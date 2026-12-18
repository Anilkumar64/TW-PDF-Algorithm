"""Prepare standard and Top-Up T&C annexures and render isolated request copies."""

from decimal import Decimal
import pymupdf as pdf
import base64
from io import BytesIO
from PIL import Image, ImageOps
from adapters import topup_annexure
from adapters.salesforce_topup import (
    ABSENT,
    TERMS_TYPE,
    TERMS_DOCUMENT,
    check_terms_rows,
    consent_footer_values,
    resolve,
    supplied,
    terms_value,
)
from services import application_script
from services.pdf_validator import photo_digest
from services.errors import DocumentError
from services.pdf_filler import populate
from services.pdf_validator import Manifest, validate_output


def check_consent_footer(doc, mapping):
    """Keep repeated customer data in clear space in the left footer on every page."""
    footer = mapping["consent_footer"]
    fields = mapping["fields"]
    if set(footer) != {"confirmation", "customer_name", "consent_date", "customer_ip"}:
        raise ValueError("Invalid annexure consent fields")
    if (
        footer["customer_name"]["source"] != "customerAcceptance.customerName"
        or footer["customer_name"]["fallback"] != fields["borrower_name"]["source"]
        or footer["customer_ip"]["source"] != fields["ip_address"]["source"]
        or footer["customer_ip"].get("fallback") != fields["ip_address"].get("fallback")
    ):
        raise ValueError("Unexpected annexure consent identity or IP source")
    consent_source = (
        "customerAcceptance.consentDateTime"
        if mapping["document_type"] == TERMS_DOCUMENT
        else "customerAcceptance.consentDateTimeIST"
    )
    if (
        footer["consent_date"]["source"] != consent_source
        or footer["consent_date"]["format"] != "consent_timestamp"
        or "fallback" in footer["consent_date"]
        or "alias" in footer["consent_date"]
    ):
        raise ValueError("Expected a dedicated OTP consent timestamp")
    column = pdf.Rect(24, 786, 190, 837)
    boxes = {key: pdf.Rect(field["rect"]) for key, field in footer.items()}
    wrap = pdf.Rect(footer["customer_name"]["wrap_rect"])
    for name_rect in (boxes["customer_name"], wrap):
        layout = {**boxes, "customer_name": name_rect}
        for key, box in layout.items():
            if (
                box.is_empty
                or not column.contains(box)
                or any(box.intersects(other) for k, other in layout.items() if k != key)
            ):
                raise ValueError("Invalid annexure footer layout")
    for page in doc:
        words = page.get_text("words", clip=column)
        if not page.rect.contains(column) or [w[4] for w in words] != [
            "OTP",
            "Consent",
            "Customer",
            "Name:",
            "Consent",
            "Date:",
            "Customer",
            "IP:",
        ]:
            raise ValueError("Unexpected annexure footer labels")
        name_label = pdf.Rect(words[3][:4])
        label_midline = (name_label.y0 + name_label.y1) / 2
        if any(
            box.x0 <= name_label.x1 or not box.y0 < label_midline < box.y1
            for box in (boxes["customer_name"], wrap)
        ):
            raise ValueError("Customer name must be beside its label")
        if any(
            box.contains(pdf.Point((x0 + x1) / 2, (y0 + y1) / 2))
            for x0, y0, x1, y1, *_ in words
            for box in (*boxes.values(), wrap)
        ):
            raise ValueError("Occupied annexure footer")


def prepare_topup(doc, mapping):
    """Remove only confirmed placeholders in a verified template copy."""
    check_consent_footer(doc, mapping)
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
        # Two editions need the verified valuation caption reset at a smaller size.
        label = pdf.Rect(field["label_rect"]) if "label_rect" in field else None
        if any(
            x1 > left and x0 < right and y1 > top and y0 < bottom
            for x0, y0, x1, y1 in pages[index]
            if label is None or not label.contains(pdf.Rect(x0, y0, x1, y1))
        ):
            raise ValueError(f"Occupied Top-Up field {key}")
    return doc.tobytes(garbage=4, deflate=True)


def footer_lines(body, mapping):
    """Fit names beside the label, measuring Indic names with their shaped fonts."""
    footer = mapping["consent_footer"]
    minimum = mapping["defaults"]["minimum_font_size"]

    def width(text):
        """Measure at the smallest permitted size before using a second line."""
        if text.isascii():
            return pdf.get_text_length(text, fontname="tiro", fontsize=minimum)
        scale = application_script.SCALE
        return (
            sum(
                application_script.face(script, round(minimum * scale)).getlength(run)
                for script, run in application_script.runs(text, "footer_customer_name")
            )
            / scale
        )

    for key, value in consent_footer_values(body, footer).items():
        rect = footer[key]["rect"]
        if (
            key != "customer_name"
            or not value
            or " " not in value
            or width(value) <= pdf.Rect(rect).width
        ):
            yield key, value, rect
            continue
        left, top, right, bottom = footer[key]["wrap_rect"]
        middle = (top + bottom) / 2
        # Both lines go through the normal overflow and PDF checks.
        words = value.split(" ")
        split = 1
        while (
            split < len(words) - 1
            and width(" ".join(words[: split + 1])) <= right - left
        ):
            split += 1
        yield key, " ".join(words[:split]), [left, top, right, middle]
        yield key + "_continued", " ".join(words[split:]), [left, middle, right, bottom]


def add_consent_fields(body, mapping, data):
    """Expand the shared layout into page-specific entries for rendering and validation."""
    for key, value, rect in footer_lines(body, mapping):
        source = f"footer_{key}"
        data[source] = value
        for page in range(1, mapping["page_count"] + 1):
            mapping["fields"][f"{source}_{page}"] = {
                "source": source,
                "page": page,
                "rect": rect,
                "vertical_alignment": "middle",
                "type": "textbox",
                "required": False,
                "font_name": "tiro",
                "font_size": 7.75,
                "alignment": "left",
            }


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


def fit_proposal_number(value, field, defaults):
    """Wrap long proposal IDs at an underscore, keeping every identifier character."""
    rect = pdf.Rect(field["rect"])
    size = field.get("minimum_font_size", defaults["minimum_font_size"])
    font = pdf.Font(field.get("font_name", defaults["font_name"]))
    if font.text_length(value, fontsize=size) <= rect.width:
        return value
    # Prefer a balanced pair of lines. A value that still cannot fit will
    # trigger the normal FIELD_OVERFLOW error rather than being truncated.
    breaks = [i for i, c in enumerate(value) if c == "_" and i]
    if not breaks:
        return value
    split = min(breaks, key=lambda i: abs(2 * i - len(value)))
    field["vertical_alignment"] = "top"
    return value[:split] + "\n" + value[split:]


def fit_valuation_label(doc, field, mapping, data, manifest):
    """Fit the original caption beside the amount inside a narrow valuation label cell."""
    page = doc[field["page"] - 1]
    clip = pdf.Rect(field["label_rect"])
    manifest.replaced_placeholders.setdefault(page.number, []).append(clip)
    page.add_redact_annot(clip, fill=False)
    page.apply_redactions(images=0, graphics=0)
    lines = field["label_lines"]
    height = clip.height / len(lines)
    for index, text in enumerate(lines):
        key = f"valuation_label_{index}"
        top = clip.y0 + index * height
        data[key] = text
        mapping["fields"][key] = {
            "page": field["page"],
            "type": "textbox",
            "rect": [clip.x0, top, field["rect"][0] - 2, top + height],
            "required": True,
            "alignment": "left",
        }


def fill_annexure(req, templates):
    """Resolve the annexure, mark both legal options and verify the serialized PDF."""
    source, mapping = templates.resolve(req.formType, req.language)
    standard = req.formType == TERMS_TYPE
    if standard:
        check_terms_rows(req.data, mapping["fields"])
    if req.direct_fees:
        topup_annexure.apply_sources(mapping)
    manifest = Manifest()
    data = {}
    with pdf.open(stream=source, filetype="pdf") as doc:
        for key, field in list(mapping["fields"].items()):
            if key == "valuation_fees":
                if supplied(req.data, field["source"]) is ABSENT:
                    del mapping["fields"][key]
                    continue
                if "label_rect" in field:
                    fit_valuation_label(doc, field, mapping, data, manifest)
            value = (
                terms_value(req.data, field) if standard else resolve(req.data, field)
            )
            if value is ABSENT:
                del mapping["fields"][key]
                continue
            if req.direct_fees and value is not None:
                if key == "webtop_no":
                    value = fit_proposal_number(value, field, mapping["defaults"])
                elif key == "interest_rate":
                    value = format(value, "f")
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
        add_consent_fields(req.data, mapping, data)
        unused = populate(doc, mapping, data, manifest, financial=True)
        result = doc.tobytes(garbage=4, deflate=True)
    with pdf.open(stream=source, filetype="pdf") as original:
        count = validate_output(
            result, original, manifest, lender_coordinates=mapping["lender_coordinates"]
        )
    return result, count, unused
