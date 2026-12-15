"""Shape regional application values and retain their Unicode text for PDF readers."""
from functools import lru_cache
from itertools import groupby
from math import ceil, floor

import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

from core.tw_paths import APPLICATION_FONTS
from services.errors import DocumentError

FONTS = APPLICATION_FONTS
BLOCKS = {0x0900: "Devanagari", 0x0980: "Bengali", 0x0A80: "Gujarati",
          0x0B00: "Oriya", 0x0B80: "Tamil", 0x0C00: "Telugu",
          0x0C80: "Kannada", 0x0D00: "Malayalam"}
SCALE = 8


@lru_cache(maxsize=128)
def face(script, pixels):
    """Load a script-specific font at the requested rendering size."""
    path = str(FONTS / f"NotoSans{script}-Regular.ttf")
    return ImageFont.truetype(path, pixels, layout_engine=ImageFont.Layout.RAQM)


@lru_cache(maxsize=10)
def coverage(script):
    """Load the font used to check whether a script supports a character."""
    return fitz.Font(fontfile=str(FONTS / f"NotoSans{script}-Regular.ttf"))


def runs(text, key):
    """Group adjacent characters by script and reject glyphs the fonts cannot render."""
    parts = []
    previous = ""
    for char in text:
        script = BLOCKS.get(ord(char) & ~127, "")
        if char in "\u200c\u200d":
            script = previous
        elif not coverage(script).has_glyph(ord(char)):
            raise DocumentError("INVALID_REQUEST", f"Unsupported characters in {key}.")
        parts.append((script, char))
        previous = script
    return [(script, "".join(c for _, c in group)) for script, group in groupby(parts, lambda pair: pair[0])]


def draw_value(page, parts, text, rect, baseline, size, align):
    """Fit shaped ink inside the calibrated cell at the template baseline."""
    pen = 0
    placements = []
    boxes = []
    for script, run in parts:
        font = face(script, round(size * SCALE))
        box = font.getbbox(run, anchor="ls")
        boxes.append((pen + box[0], box[1], pen + box[2], box[3]))
        placements.append((pen, font, run))
        pen += font.getlength(run)
    left = floor(min(b[0] for b in boxes))
    top = min(b[1] for b in boxes)
    width = ceil(max(b[2] for b in boxes)) - left
    height = max(b[3] for b in boxes) - top
    if min(width, height) <= 0 or width > rect.width * SCALE or height > rect.height * SCALE:
        return False
    x = rect.x0 + (rect.width - width / SCALE) * align / 2
    if baseline is None:
        y = (rect.y0 + rect.y1 - height / SCALE) / 2
    else:
        # Keep below-baseline marks above the printed answer rule.
        if height / SCALE > baseline - rect.y0 - 0.4:
            return False
        y = max(rect.y0, min(baseline + top / SCALE, baseline - height / SCALE - 0.4))
    target = fitz.Rect(x, y, x + width / SCALE, y + height / SCALE)
    mask = Image.new("L", (width, height))
    draw = ImageDraw.Draw(mask)
    for pen, font, run in placements:
        draw.text((pen-left, -top), run, font=font, fill=255, anchor="ls")
    # A PDF stencil paints only the glyphs and preserves the underlying form.
    # Using a soft mask would switch the whole page to transparency blending.
    doc = page.parent
    stencil = doc.get_new_xref()
    doc.update_object(stencil, f"<< /Type /XObject /Subtype /Image /Width {width} "
                      f"/Height {height} /ImageMask true /BitsPerComponent 1 /Decode [1 0] >>")
    doc.update_stream(stencil, mask.point(lambda v: 255 if v >= 128 else 0, mode="1").tobytes())
    page.insert_image(target, xref=stencil, keep_proportion=False)
    # An invisible single span carries the logical (pre-shaping) Unicode string.
    page.insert_text((x, baseline or target.y1), "x", fontsize=size, render_mode=3)
    stream = page.get_contents()[-1]
    actual = text.encode("utf-16-be").hex().encode("ascii")
    doc.update_stream(stream, b"/Span << /ActualText <FEFF" + actual + b"> >> BDC\n"
                      + doc.xref_stream(stream) + b"\nEMC")
    return True
