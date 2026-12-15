"""A six-cell row is atomic. Amounts and dates never wrap or cross a column."""

from core.formatting import format_currency

from services.timing import phase
from decimal import Decimal
from io import BytesIO

from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Table, TableStyle

from services.errors import DocumentError, field_overflow


def build_schedule_rows(schedule, columns):
    """Format repayment cells in configured column order and mark missing values as NA."""
    rows = []
    for row in schedule:
        data = row.model_dump() if hasattr(row, "model_dump") else row
        cells = []
        for column in columns:
            key = column["key"]
            value = data[key]
            if value is None:
                cells.append("NA")
            elif key in ("date", "installment_no"):
                cells.append(str(value))
            else:
                cells.append(format_currency(Decimal(value)))
        rows.append(cells)
    return rows


@phase("tableFragmentMs")
def generate_table_pdf(rows, columns, *, row_height, font_size, available_height,
                       page, language, row_offset):
    """Render a fixed-height schedule fragment after checking that its cells fit."""
    font_name = "Helvetica-Bold"
    widths = [c["width"] for c in columns]
    padding = [c.get("horizontal_padding", 3) for c in columns]
    for index, row in enumerate(rows, row_offset):
        for text, column, pad in zip(row, columns, padding):
            if stringWidth(text, font_name, font_size) > column["width"] - 2 * pad:
                field = f"repaymentSchedule[{index}].{column['key']}"
                raise field_overflow(field, page, language)
    style = [
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("FONTSIZE", (0, 0), (-1, -1), font_size),
        ("LEADING", (0, 0), (-1, -1), font_size * 1.2),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.4, (0, 0, 0)),
    ]
    for edge, pad in [("TOP", 1), ("BOTTOM", 1)]:
        style.append((edge + "PADDING", (0, 0), (-1, -1), pad))
    for i, col in enumerate(columns):
        style.append(("LEFTPADDING", (i, 0), (i, -1), padding[i]))
        style.append(("RIGHTPADDING", (i, 0), (i, -1), padding[i]))
        style.append(("ALIGN", (i, 0), (i, -1), col["alignment"]))
    table = Table(
        rows, colWidths=widths, rowHeights=row_height, style=TableStyle(style)
    )
    width, height = table.wrap(sum(widths), available_height)
    if not rows or height > available_height + 0.001:
        raise DocumentError(
            "MAPPING_INVALID", "Repayment fragment exceeds its region.", 409
        )
    with BytesIO() as buf:
        canvas = Canvas(buf, pagesize=(width, height), invariant=True)
        table.drawOn(canvas, 0, 0)
        canvas.save()
        return buf.getvalue(), height


def plan_pagination(
    row_count,
    *,
    first_page_capacity,
    continuation_capacity,
    final_notes_reserve=0,
    first_final_capacity=None,
    continuation_final_capacity=None,
):
    """Leave at least one row with the notes whenever a continuation is needed."""
    if not row_count:
        return []
    final = (
        continuation_capacity - final_notes_reserve
        if continuation_final_capacity is None
        else continuation_final_capacity
    )
    first_final = (
        first_page_capacity - final_notes_reserve
        if first_final_capacity is None
        else first_final_capacity
    )
    if min(first_page_capacity, continuation_capacity, final) < 1:
        raise DocumentError("MAPPING_INVALID", "No capacity for rows and notes.", 409)
    pages = []
    start = 0
    while start < row_count:
        capacity = continuation_capacity if pages else first_page_capacity
        last_capacity = final if pages else first_final
        remaining = row_count - start
        take = remaining if remaining <= last_capacity else min(capacity, remaining - 1)
        if take == 0:
            # A one-row schedule with notes too large for page one needs a notes-only page.
            return [(0, 1), (1, 1)]
        pages.append((start, start + take))
        start += take
    return pages
