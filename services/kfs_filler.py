"""Compose approved vector regions and validated Salesforce data in request-local documents."""

import pymupdf as fitz
from adapters.kfs_values import currency_text
from models.kfs_schema import SalesforceKfsRequest
from services.timing import checkpoint, phase
from services.kfs_supplement import append_disclosures, populate_static
from services.errors import DocumentError
from services.pdf_filler import display, populate
from services.pdf_validator import Manifest, validate_output
from services.table_generator import (
    build_schedule_rows,
    generate_table_pdf,
    plan_pagination,
)


def _normalize(value, null_text="NA"):
    """Format a disclosure for printing and substitute the configured text for blank values."""
    if value is None or isinstance(value, str) and not value.strip():
        return null_text
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return display(value, financial=True)


def _copy(page, target, original, source, clip, manifest, replacements=()):
    """Embed a template region after removing text outside it and in replacement cells."""
    # PDF clipping alone leaves invisible source text accessible to extractors.
    # Strip text outside the clip on a private page before embedding its vectors.
    with fitz.open() as cropped:
        cropped.insert_pdf(original, from_page=source, to_page=source)
        part = cropped[0]
        bounds = part.rect
        for strip in (
            fitz.Rect(0, 0, bounds.width, clip.y0),
            fitz.Rect(0, clip.y1, bounds.width, bounds.height),
            fitz.Rect(0, clip.y0, clip.x0, clip.y1),
            fitz.Rect(clip.x1, clip.y0, bounds.width, clip.y1),
        ):
            if not strip.is_empty:
                part.add_redact_annot(strip, fill=False)
        for rect in replacements:
            part.add_redact_annot(rect, fill=False)
        part.apply_redactions(images=0, graphics=0)
        page.show_pdf_page(target, cropped, 0, clip=clip)
    manifest.clips.append((page.number, target, source, clip))


@phase("scheduleCompositionMs")
def _compose_repayment_schedule(doc, original, rows, table, manifest, note_fields, language):
    """Paginate instalments, repeat template sections and position notes on the schedule pages."""
    source = table["source_page"] - 1
    header, body, notes, footer = [
        fitz.Rect(table[k])
        for k in ("header_rect", "body_rect", "notes_rect", "footer_rect")
    ]
    page = doc[source]
    bounds = page.rect
    for rect in (body, notes):
        page.add_redact_annot(rect, fill=(1, 1, 1))
    # Remove contained placeholder paths, text and the intersecting image pixels.
    # The approved region must include each complete grid path.
    page.apply_redactions(graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
    # The source grid can have vertical strokes shared by header and body.
    # Keep the mask inside the approved replacement region.
    page.draw_rect(body, color=None, fill=(1, 1, 1), width=0)
    h, gap = table["row_height"], table["notes_gap"]
    cont_top = table["continuation_header_y"] + header.height
    # First page uses only the approved replacement region. Notes can follow within
    # its cleared area or at their original location if a row fills the region.
    first_cap = int(body.height // h)
    first_final = min(first_cap, int((notes.y0 - gap - body.y0) // h))
    cont_cap = int((footer.y0 - cont_top) // h)
    cont_final = int((footer.y0 - notes.height - gap - cont_top) // h)
    slices = plan_pagination(
        len(rows),
        first_page_capacity=first_cap,
        continuation_capacity=cont_cap,
        first_final_capacity=first_final,
        continuation_final_capacity=cont_final,
    )
    manifest.schedule_page, manifest.extra_pages = source, len(slices) - 1
    for i, (start, end) in enumerate(slices):
        top = body.y0
        if i:
            checkpoint()
            page = doc.new_page(
                pno=source + i, width=bounds.width, height=bounds.height
            )
            if "masthead_rect" in table:
                masthead = fitz.Rect(table["masthead_rect"])
                _copy(page, masthead, original, source, masthead, manifest)
            dy = table["continuation_header_y"] - header.y0
            _copy(page, header + (0, dy, 0, dy), original, source, header, manifest)
            _copy(page, footer, original, source, footer, manifest)
            top = cont_top
        floor = footer.y0 if i else body.y1
        if start != end:
            fragment, height = generate_table_pdf(
                rows[start:end],
                table["columns"],
                row_height=h,
                font_size=table["font_size"],
                available_height=floor - top,
                page=page.number + 1, language=language, row_offset=start,
            )
            target = fitz.Rect(body.x0, top, body.x1, top + height)
            with fitz.open(stream=fragment, filetype="pdf") as frag:
                page.show_pdf_page(target, frag, 0)
            for j in range(end - start):
                x = body.x0
                y = top + j * h
                boxes = []
                for col in table["columns"]:
                    boxes.append(fitz.Rect(x, y, x + col["width"], y + h))
                    x += col["width"]
                manifest.cells.append((page.number, boxes))
            manifest.body_regions.append(
                (page.number, target, [v for row in rows[start:end] for v in row])
            )
            top += height
        if i == len(slices) - 1:
            dy = top + gap - notes.y0
            target = notes + (0, dy, 0, dy)
            replacements = [
                fitz.Rect(f["replace_rect"])
                for f in note_fields.values()
                if "replace_rect" in f
            ]
            _copy(page, target, original, source, notes, manifest, replacements)
            return page.number, dy


def fill_kfs(req, templates):
    """Render the KFS disclosures and repayment schedule and validate the finished PDF."""
    source, mapping = templates.resolve("TW_KFS", req.language)
    manifest = Manifest()
    table = mapping["repayment_table"]
    rows = build_schedule_rows(req.repaymentSchedule, table["columns"])
    # An empty Salesforce schedule gets one visible placeholder, never a fake instalment.
    if not rows and isinstance(req, SalesforceKfsRequest):
        rows = [["NA"] * len(table["columns"])]
    salesforce = isinstance(req, SalesforceKfsRequest)
    values = req.data.copy() if salesforce else req.data.model_dump(exclude_unset=True)
    if salesforce:
        # Format each mapped source once, even when the APR page repeats it.
        monetary = {field.get("source", key) for key, field in mapping["fields"].items()
                    if field.get("format") == "currency"}
        for key in monetary & values.keys():
            values[key] = currency_text(values[key])
        # Apply the explicit-null policy to request-local field specs, including
        # repeated disclosures and the notes field on the final schedule page.
        null_sources = {key for key, value in values.items() if value is None}
        mapping = {
            **mapping,
            "fields": {
                key: (
                    {**field, "null_policy": "na"}
                    if field.get("source", key) in null_sources
                    else field
                )
                for key, field in mapping["fields"].items()
            },
        }
    unmapped = sorted(
        values.keys() - {v.get("source", k) for k, v in mapping["fields"].items()}
    )
    if unmapped:
        raise DocumentError(
            "UNMAPPED_DISCLOSURE", "Supplied KFS disclosure has no approved field."
        )
    with (
        fitz.open(stream=source, filetype="pdf") as original,
        fitz.open(stream=source, filetype="pdf") as doc,
    ):
        notes = {
            k: v for k, v in mapping["fields"].items() if v.get("location") == "notes"
        }
        static = {k: v for k, v in mapping["fields"].items() if k not in notes}
        for field in static.values():
            if "placeholder_rect" in field:
                page = doc[field["page"] - 1]
                page.add_redact_annot(field["placeholder_rect"], fill=False)
                page.apply_redactions(images=0, graphics=0)
        local = {**mapping, "fields": static}
        additional = []
        if salesforce:
            additional = list(req.supplement)
            populate_static(doc, local, values, manifest, additional)
        else:
            populate(doc, local, values, manifest, financial=True)
        final, dy = _compose_repayment_schedule(
            doc, original, rows, table, manifest, notes, req.language
        )
        shifted = {
            k: {
                **v,
                "page": final + 1,
                "rect": list(fitz.Rect(v["rect"]) + (0, dy, 0, dy)),
            }
            for k, v in notes.items()
        }
        before = len(manifest.entries)
        populate(doc, {**mapping, "fields": shifted}, values, manifest, financial=not salesforce)
        for entry in manifest.entries[before:]:
            entry.final_page = True
        append_disclosures(doc, mapping, additional, manifest)
        if additional and "ADDITIONAL_DISCLOSURES" not in req.warnings:
            req.warnings.append("ADDITIONAL_DISCLOSURES")
        result = doc.tobytes(garbage=4, deflate=True, no_new_id=True)
        count = validate_output(
            result, original, manifest, rows, table, req.repaymentSchedule
        )
        return result, count, unmapped
