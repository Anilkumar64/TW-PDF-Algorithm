"""Continuation pages for TW KFS disclosures without room in the original grid."""

import pymupdf as fitz

from services import application_script
from services.errors import DocumentError, field_overflow
from services.pdf_filler import populate
from services.pdf_validator import digest
from services.timing import checkpoint

TEXT_FIELDS = {
    "borrower_name": "Borrower name",
    "borrower_constitution": "Borrower constitution",
    "borrower_address": "Borrower address",
    "coborrower_name": "Co-borrower name",
    "coborrower_constitution": "Co-borrower constitution",
    "coborrower_address": "Co-borrower address",
}
MAX_PAGES = 12
SIZE = 10
WIDTH = 487


def populate_static(doc, mapping, values, manifest, supplement):
    """Keep the original placement whenever it fits. Only redirect known text fields."""
    other = {}
    for key, field in mapping["fields"].items():
        if key not in TEXT_FIELDS:
            other[key] = field
            continue
        local = {**mapping, "fields": {key: field}}
        try:
            populate(doc, local, values, manifest)
        except DocumentError as exc:
            if exc.code != "FIELD_OVERFLOW":
                raise
            value = values[field.get("source", key)]
            number = len(supplement) + 1
            supplement.append((TEXT_FIELDS[key], str(value)))
            populate(doc, local, {field.get("source", key): f"See note {number}"}, manifest)
    populate(doc, {**mapping, "fields": other}, values, manifest)


def _lines(value, language, page):
    """Wrap at spaces, measuring regional text with the renderer's shaping fonts."""
    if len(value) > 4096 or any(ord(c) < 32 and c not in "\n\t\r" for c in value):
        raise DocumentError("INVALID_REQUEST", "Invalid KFS continuation text.")
    face = fitz.Font("helv")

    def width(text):
        if text.isascii():
            return face.text_length(text, fontsize=SIZE)
        return sum(
            application_script.face(script, SIZE * application_script.SCALE).getlength(run)
            for script, run in application_script.runs(text, "kfs_continuation")
        ) / application_script.SCALE

    line = ""
    for word in value.split():
        candidate = f"{line} {word}" if line else word
        if width(candidate) <= WIDTH:
            line = candidate
            continue
        if line:
            yield line
        # Never cut through joined regional glyphs. Only long ASCII tokens can be split.
        if width(word) > WIDTH:
            if not word.isascii():
                raise field_overflow("kfs_continuation", page, language)
            while len(word) > 45:
                yield word[:45]
                word = word[45:]
        line = word
    if line:
        yield line


def append_disclosures(doc, mapping, entries, manifest):
    """Render labeled rows and register every line for independent output checks."""
    if not entries:
        return
    first = len(doc)
    fields, values = {}, {}
    language = mapping["language"]
    top = 800
    page = None
    for number, (label, value) in enumerate(entries, 1):
        checkpoint()
        lines = list(_lines(value, language, len(doc) + 1))
        if not lines:
            raise DocumentError("INVALID_REQUEST", "Empty KFS continuation text.")
        continuation = False
        while lines:
            if top + 52 > 782:
                if len(doc) - first >= MAX_PAGES:
                    raise DocumentError("REQUEST_TOO_LARGE", "KFS continuation exceeds page capacity.", 413)
                page = doc.new_page(width=595.3, height=841.89)
                page.insert_text((48, 49), "TWO-WHEELER LOAN   /   KEY FACT STATEMENT",
                                 fontsize=9, fontname="hebo", color=(0.02, 0.30, 0.52))
                page.insert_text((48, 78), "Additional disclosures", fontsize=19, fontname="hebo")
                page.draw_line((48, 92), (547, 92), color=(0.02, 0.30, 0.52), width=1.2)
                page.insert_text((48, 808), f"Key Fact Statement     /     Additional disclosures     /     {len(doc) - first}",
                                 fontsize=9, color=(0.24, 0.31, 0.4))
                top = 109
            title = f"Note {number}    {label}" + (" (continued)" if continuation else "")
            page.insert_text((48, top + 10), title, fontsize=10, fontname="hebo",
                             color=(0.02, 0.30, 0.52))
            top += 16
            while lines and top + 21 <= 782:
                key = f"kfs_continuation_{len(fields)}"
                fields[key] = dict(type="textbox", page=len(doc), required=True,
                                   font_name="helv", font_size=SIZE, minimum_font_size=9,
                                   rect=[48, top, 547, top + 20], vertical_alignment="middle",
                                   alignment="left", null_policy="error", overflow_policy="error")
                values[key] = lines.pop(0)
                top += 21
            top += 13
            continuation = True
    before = len(manifest.entries)
    populate(doc, {**mapping, "fields": fields}, values, manifest)
    for entry in manifest.entries[before:]:
        entry.final_page = True
    manifest.supplement_digests = [digest(doc[i]) for i in range(first, len(doc))]
