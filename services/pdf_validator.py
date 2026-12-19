"""Validate the serialized output using expected values and page-local evidence."""

from core.formatting import format_currency

from services.timing import phase
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
from PIL import Image, ImageChops, ImageDraw, ImageStat
import pymupdf as fitz
from services.errors import DocumentError
from settings import MAX_PDF_BYTES


class PdfValidationError(DocumentError):
    pass


def check(condition):
    """Reject generated output when a document integrity check fails."""
    if not condition:
        raise PdfValidationError(
            "PDF_VALIDATION_FAILED", "Generated PDF failed output validation.", 500
        )


@dataclass
class Entry:
    key: str
    page: int
    rect: fitz.Rect
    text: str
    size: float
    minimum: float
    final_page: bool = False
    regional: bool = False


@dataclass
class Manifest:
    replaced_placeholders: dict = field(default_factory=dict)
    signatures: dict = field(default_factory=dict)
    ticks: dict = field(default_factory=dict)
    photo_regions: dict = field(default_factory=dict)
    photo_digests: dict = field(default_factory=dict)
    configured: set = field(default_factory=set)
    skipped: dict = field(default_factory=dict)
    entries: list = field(default_factory=list)
    required: set = field(default_factory=set)
    cells: list = field(default_factory=list)
    clips: list = field(default_factory=list)
    body_regions: list = field(default_factory=list)
    schedule_page: int = -1
    extra_pages: int = 0
    supplement_digests: list = field(default_factory=list)

    def relocated(self, index):
        """Translate an original page index after inserting schedule continuation pages."""
        return index + (
            self.extra_pages
            if self.schedule_page >= 0 and index > self.schedule_page
            else 0
        )


def photo_digest(page, rect):
    """Fingerprint the visible frame, including a placeholder or letterboxing."""
    pixels = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=rect, alpha=False)
    return hashlib.sha256(pixels.samples).digest()


def digest(page):
    """Hash a reduced page rendering for visual comparisons."""
    return hashlib.sha256(
        page.get_pixmap(matrix=fitz.Matrix(0.5, 0.5), alpha=False).samples
    ).digest()


def compact(value):
    """Normalize whitespace before comparing extracted text with expected values."""
    return " ".join(value.split())


def check_preserved(original, generated, permitted):
    """Check that rendering changed only the permitted page regions."""
    # Compare original page content outside the approved overlays. Include one
    # point around each rectangle for raster antialiasing at its boundary.
    def pixels(page):
        """Rasterize a page in grayscale for pixel comparisons."""
        pix = page.get_pixmap(colorspace=fitz.csGRAY, alpha=False)
        return Image.frombytes("L", (pix.width, pix.height), pix.samples)

    delta = ImageChops.difference(pixels(original), pixels(generated))
    mask = ImageDraw.Draw(delta)
    for box in permitted:
        mask.rectangle(tuple((box + (-1, -1, 1, 1)).irect), fill=0)
    check(delta.getbbox() is None)


def verify_schedule_geometry(doc, original, manifest, table):
    """Check schedule page boundaries and cell placement against the recorded layout."""
    source = table["source_page"] - 1
    check(manifest.schedule_page == source)
    header, body, notes, footer = [
        fitz.Rect(table[k])
        for k in ("header_rect", "body_rect", "notes_rect", "footer_rect")
    ]
    last = source + manifest.extra_pages
    expected_clips = []
    regions = {index: rect for index, rect, _ in manifest.body_regions}
    check(len(regions) == len(manifest.body_regions))
    for index in range(source, last + 1):
        check(doc[index].rect == original[source].rect)
        top = body.y0
        if index != source:
            if "masthead_rect" in table:
                mast = fitz.Rect(table["masthead_rect"])
                expected_clips.append((index, mast, source, mast))
            dy = table["continuation_header_y"] - header.y0
            expected_clips.extend(
                [
                    (index, header + (0, dy, 0, dy), source, header),
                    (index, footer, source, footer),
                ]
            )
            top = header.y1 + dy
        region = regions.get(index)
        if region is None:
            check(
                index == last and manifest.extra_pages == 1 and len(manifest.cells) == 1
            )
        else:
            check(
                abs(region.y0 - top) < 0.01
                and region.y1 <= (body.y1 if index == source else footer.y0) + 0.01
            )
            check(abs(region.x0 - body.x0) < 0.01 and abs(region.x1 - body.x1) < 0.01)
            top = region.y1
        if index == last:
            dy = top + table["notes_gap"] - notes.y0
            target = notes + (0, dy, 0, dy)
            check(target.y1 <= footer.y0 + 0.01)
            expected_clips.append((last, target, source, notes))
    check(expected_clips == manifest.clips)


def verify_application_fields(page, entries):
    """Verify application field output within the recorded page regions."""
    # Each static application field appends one text drawing operation. Check its
    # visible ink instead of the font line box, which includes unused leading.
    if not entries:
        return
    spans = page.get_texttrace()[-len(entries):]
    boxes = page.get_bboxlog()
    occupied = []
    check(len(spans) == len(entries))
    for entry, span in zip(entries, spans):
        check(abs(span["size"] - entry.size) < 0.02 and entry.size >= entry.minimum)
        kind, bounds = boxes[span["seqno"]]
        if entry.regional:
            check(kind == "ignore-text" and span["seqno"] > 0)
            image_kind, bounds = boxes[span["seqno"] - 1]
            check(image_kind == "fill-imgmask")
            ink = fitz.Rect(bounds)
            check(entry.text in page.get_text(clip=entry.rect + (-1, -3, 4, 3)))
        else:
            check("".join(chr(char[0]) for char in span["chars"]) == entry.text)
            check(kind == "fill-text")
            ink = fitz.Rect(bounds) + (1, 1, -1, -1)
        check(page.rect.contains(entry.rect) and (entry.rect + (-0.2, -0.2, 0.2, 0.2)).contains(ink))
        check(not any(ink.intersects(other) for other in occupied))
        occupied.append(ink)


@phase("outputValidationMs")
def validate_output(
    data, original, manifest, expected_rows=(), table=None, schedule=None, *, lender_coordinates=()
):
    """Reopen the generated PDF and verify preserved content, fields and schedule integrity."""
    try:
        check(data.startswith(b"%PDF-") and len(data) <= MAX_PDF_BYTES)
        with fitz.open(stream=data, filetype="pdf") as doc:
            check(
                not doc.is_repaired
                and not doc.needs_pass
                and len(doc) == len(original) + manifest.extra_pages + len(manifest.supplement_digests)
            )
            for offset, expected in enumerate(manifest.supplement_digests, len(original) + manifest.extra_pages):
                check(digest(doc[offset]) == expected)
            for area in lender_coordinates:
                page = doc[area.pageNumber - 1]
                check(page.transformation_matrix == original[page.number].transformation_matrix)
                box = fitz.Rect(area.llx, area.lly, area.urx, area.ury) * page.transformation_matrix
                check(not box.is_empty and page.rect.contains(box))
                # The returned target must still be blank in the final PDF, including any images.
                pixels = page.get_pixmap(clip=box, matrix=fitz.Matrix(2, 2), colorspace=fitz.csGRAY)
                check(pixels.samples.count(255) == pixels.width * pixels.height)
            if schedule is not None:
                if not schedule:
                    check(expected_rows == [["NA"] * len(table["columns"])])
                else:
                    check(len(expected_rows) == len(schedule))
                for cells, row in zip(expected_rows, schedule):
                    expected = [row.installment_no, row.date, row.outstanding_principal,
                                row.principal, row.interest, row.total]
                    check(cells == [
                        "NA" if value is None else format_currency(value)
                        if isinstance(value, Decimal) else str(value)
                        for value in expected
                    ])
            if expected_rows:
                verify_schedule_geometry(doc, original, manifest, table)
            written = {e.key for e in manifest.entries}
            check(
                manifest.required <= written and len(written) == len(manifest.entries)
            )
            check(
                written.isdisjoint(manifest.skipped)
                and written | manifest.skipped.keys() == manifest.configured
            )
            touched = {e.page for e in manifest.entries if not e.final_page} | {
                manifest.schedule_page
            }
            textpages = {}

            def textpage(index):
                """Reuse the extracted text page across checks on the same PDF page."""
                if index not in textpages:
                    textpages[index] = doc[index].get_textpage()
                return textpages[index]

            for i, page in enumerate(original):
                dest = doc[manifest.relocated(i)]
                check(
                    dest.rect == page.rect
                    and dest.rotation == page.rotation
                    and not dest.rect.is_empty
                )
                if i not in touched and i not in manifest.photo_regions and i not in manifest.ticks and i not in manifest.signatures:
                    check(digest(dest) == digest(page))
                else:
                    permitted = [
                        e.rect
                        for e in manifest.entries
                        if not e.final_page and e.page == i
                    ]
                    permitted.extend(manifest.replaced_placeholders.get(i, ()))
                    for frame, expected in manifest.signatures.get(i, ()):
                        check(photo_digest(dest, frame) == expected)
                        permitted.append(frame)
                    if i in manifest.ticks:
                        drawings = dest.get_drawings()
                        for box in manifest.ticks[i]:
                            check(any(
                                all(abs(a - b) < 0.1 for a, b in zip(d["rect"], box))
                                for d in drawings
                            ))
                            permitted.append(box)
                    if i in manifest.photo_regions:
                        frame = manifest.photo_regions[i]
                        check(photo_digest(dest, frame) == manifest.photo_digests.get(i))
                        permitted.append(frame)
                    if i == manifest.schedule_page:
                        permitted.extend(
                            fitz.Rect(table[key]) for key in ("body_rect", "notes_rect")
                        )
                        permitted.extend(
                            target
                            for page_no, target, _, clip in manifest.clips
                            if page_no == i and clip == fitz.Rect(table["notes_rect"])
                        )
                    check_preserved(page, dest, permitted)
            block_cache = {}
            occupied = {}
            if manifest.photo_regions:
                for index, page in enumerate(doc):
                    verify_application_fields(page, [e for e in manifest.entries if e.page == index])
            for e in (() if manifest.photo_regions else manifest.entries):
                index = e.page if e.final_page else manifest.relocated(e.page)
                page = doc[index]
                check(page.rect.contains(e.rect) and e.size >= e.minimum)
                if e.regional:
                    check(e.text in page.get_text(clip=e.rect + (-1, -3, 4, 3)))
                    masks = [fitz.Rect(bounds) for kind, bounds in page.get_bboxlog()
                             if kind == "fill-imgmask" and (e.rect + (-0.2,-0.2,0.2,0.2)).contains(fitz.Rect(bounds))]
                    check(len(masks) == 1)
                    previous = occupied.setdefault(index, [])
                    check(not any(masks[0].intersects(other) for other in previous))
                    previous.extend(masks)
                    continue
                # Match complete spans of the inserted size and within its field.
                lines = []
                field_spans = []
                if index not in block_cache:
                    block_cache[index] = textpage(index).extractDICT()["blocks"]
                for block in block_cache[index]:
                    for line in block.get("lines", []):
                        for span in line["spans"]:
                            if abs(span["size"] - e.size) < 0.02 and (
                                e.rect + (-0.2, -0.2, 0.2, 0.2)
                            ).contains(fitz.Rect(span["bbox"])):
                                lines.append(span["text"])
                                field_spans.append(fitz.Rect(span["bbox"]))
                check(compact(e.text) == compact(" ".join(lines)))
                previous = occupied.setdefault(index, [])
                check(
                    not any(
                        box.intersects(other)
                        for box in field_spans
                        for other in previous
                    )
                )
                previous.extend(field_spans)
            check(len(expected_rows) == len(manifest.cells))
            cursor = 0
            for index, region, flattened in manifest.body_regions:
                words = [
                    w
                    for w in textpage(index).extractWORDS()
                    if region.intersects(fitz.Rect(w[:4]))
                ]
                check([w[4] for w in words] == flattened)
                pos = 0
                while pos < len(words):
                    row_index, boxes = manifest.cells[cursor]
                    expected = expected_rows[cursor]
                    check(row_index == index and len(boxes) == len(expected))
                    for value, box in zip(expected, boxes):
                        word = words[pos]
                        check(word[4] == value and box.contains(fitz.Rect(word[:4])))
                        pos += 1
                    cursor += 1
            check(cursor == len(expected_rows))
            for index, target, source, clip in manifest.clips:
                check(doc[index].rect.contains(target))
                # Compare ink coverage of the same vector clip rendered at both locations.
                a = original[source].get_pixmap(clip=clip, colorspace=fitz.csGRAY)
                alignment = fitz.Matrix(1, 1).pretranslate(
                    clip.x0 - target.x0, clip.y0 - target.y0
                )
                b = doc[index].get_pixmap(
                    matrix=alignment, clip=target, colorspace=fitz.csGRAY
                )
                left = Image.frombytes("L", (a.width, a.height), a.samples)
                right = Image.frombytes("L", (b.width, b.height), b.samples)
                # Compare corresponding ink, including the outer grid stroke.
                # Downsampling absorbs sub-pixel translations of relocated notes.
                size = (max(1, a.width // 3), max(1, a.height // 3))
                check(
                    ImageStat.Stat(
                        ImageChops.difference(left.resize(size), right.resize(size))
                    ).mean[0]
                    < 3
                )
                # Exclude the shared outline from the separate ink-density check.
                inset = (1, 1, -1, -1)
                a = original[source].get_pixmap(
                    clip=clip + inset, colorspace=fitz.csGRAY
                )
                b = doc[index].get_pixmap(
                    matrix=alignment, clip=target + inset, colorspace=fitz.csGRAY
                )
                ink_a = 255 * a.width * a.height - sum(a.samples)
                ink_b = 255 * b.width * b.height - sum(b.samples)
                check(ink_a > 0 and abs(ink_a - ink_b) <= max(256, 0.08 * ink_a))
            return len(doc)
    except DocumentError:
        raise
    except Exception:
        raise PdfValidationError(
            "PDF_VALIDATION_FAILED", "Generated PDF failed output validation.", 500
        ) from None


def validate_kfs_pdf(
    pdf_bytes,
    *,
    expected_rows,
    min_pages=1,
    manifest=None,
    original=None,
    rows=None,
    table=None,
):
    """Compatibility entry point. Financial verification requires the generation evidence."""
    check(
        manifest is not None
        and original is not None
        and rows is not None
        and len(rows) == expected_rows
    )
    check(validate_output(pdf_bytes, original, manifest, rows, table) >= min_pages)
    return True, []
