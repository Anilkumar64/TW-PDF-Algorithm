"""Convert application choice fields to centered marks within the printed boxes."""
import base64
import binascii
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pymupdf as fitz
from PIL import Image, ImageOps, UnidentifiedImageError

from services.errors import DocumentError

MARK_FONT = Path(__file__).resolve().parents[1] / "config/TW_Digital_Application_Form/fonts/ApplicationMarks.ttf"


def prepare_application(mapping, values):
    """Adapt the field map and values for dates, choices and the selected application layout."""
    data = dict(values)
    if "office_co_applicant_name" in mapping["fields"]:
        data.setdefault("office_co_applicant_name", data.get("co_applicant_name"))
    today = datetime.now(ZoneInfo("Asia/Kolkata"))
    data.setdefault("office_date", today.strftime("%d/%m/%Y"))
    receipt_date = today.strftime("%d%m%Y")
    for i, digit in enumerate(receipt_date):
        if "receipt_date_" + str(i) in mapping["fields"]:
            data["receipt_date_" + str(i)] = digit
    if "acceptance_datetime_1" in mapping["fields"]:
        date = data.pop("applicant_signature_date", None)
        if date and not data.get("acceptance_datetime"):
            data["acceptance_datetime"] = date
        data = {k: v for k, v in data.items() if not (k.startswith("co_applicant_") and
                (v is None or isinstance(v, str) and not v.strip()))}
    fields = {}
    for key, field in mapping["fields"].items():
        # Leave the printed disability detail lines and UDID boxes untouched.
        base_key = key.removeprefix("co_applicant_")
        if base_key.startswith(("disability_", "udid_")):
            data.pop(field.get("source", key), None)
            continue
        if field.get("type") != "checkbox":
            fields[key] = field
            continue
        source = field.get("source", key)
        value = data.pop(source, None)
        option = str(value).strip().lower() if value is not None else ""
        choices = field["options"]
        if option == "other" and "others" in choices:
            option = "others"
        boolean = set(choices) == {"true"}
        if option and option not in choices and not (boolean and option == "false"):
            raise DocumentError("INVALID_REQUEST", f"Unknown checkbox option for {key}.")
        if option not in choices:
            continue
        pos = choices[option]
        width = pos.get("width", 6.9)
        if field.get("control") == "radio":
            # Center the embedded dot by its ink bounds inside the printed ring.
            mark = "●"
            size = width * 0.73
            x = pos["x"] + width / 2 - size * 0.436
            y = pos["y"] - width / 2 + size * 0.259
        else:
            mark = "✓"
            size = width * 1.95
            x = pos["x"] - width * 0.12
            y = pos["y"] + width * 0.04
        data[key] = mark
        fields[key] = dict(page=field["page"], required=False, type="text",
                           x=x, y=y, alignment="left", max_width=size,
                           font_name="ApplicationMarks", font_size=size, minimum_font_size=size)
    return {**mapping, "fields": fields}, data


def render_photos(doc, mapping, data, manifest):
    """Place validated photos or an NA marker inside the assigned photo frames."""
    for i, coords in enumerate(mapping.get("photos", [])):
        key = "co_applicant_photo" if i else "applicant_photo"
        encoded = data.pop(key, None)
        rect = fitz.Rect(coords)
        if not encoded:
            # Cover the template instruction inside the photo frame.
            doc[i].draw_rect(rect, color=None, fill=(1, 1, 1))
            width = fitz.get_text_length("NA", fontsize=7)
            doc[i].insert_text(((rect.x0 + rect.x1 - width)/2, (rect.y0 + rect.y1)/2 + 2),
                               "NA", fontsize=7, color=(0, 0, 0))
        else:
            try:
                raw = base64.b64decode(encoded, validate=True)
                with Image.open(BytesIO(raw), formats=("JPEG", "PNG")) as photo:
                    if photo.width * photo.height > 12_000_000:
                        raise ValueError("Image dimensions exceed limit.")
                    picture = ImageOps.exif_transpose(photo).convert("RGB")
                    picture.thumbnail((320, 320))
                    output = BytesIO()
                    picture.save(output, format="JPEG", quality=85)
            except (ValueError, TypeError, binascii.Error, UnidentifiedImageError, OSError, Image.DecompressionBombError):
                raise DocumentError("INVALID_REQUEST", "Invalid applicant photo.") from None
            doc[i].draw_rect(rect, color=None, fill=(1, 1, 1))
            doc[i].insert_image(rect, stream=output.getvalue(), keep_proportion=True)
        manifest.photo_regions[i] = rect
