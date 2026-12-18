"""Locate the two lender eSign areas in a verified, unfilled agreement."""

from math import ceil, floor

import pymupdf as pdf

from models.schemas import SignatureCoordinate


def _signing_area(page):
    """Inset the right-hand cell between its printed heading and signatory caption."""
    if page.rotation:
        raise ValueError("Rotated agreement signature page")
    captions = page.search_for("Authorised Signatory/ies")
    if len(captions) != 1:
        raise ValueError("Expected one lender signature caption")
    caption = captions[0]
    center = (caption.x0 + caption.x1) / 2
    # The full signature page also has a separate lender heading on the left.
    headings = [
        r for r in page.search_for("For Tata Capital Limited")
        if r.x0 < center < r.x1 and r.y1 < caption.y0
    ]
    if len(headings) != 1:
        raise ValueError("Expected one heading above the lender signature")
    heading = headings[0]
    # Each cell edge is made of narrow filled strips. Use the innermost edges.
    borders = [
        r for drawing in page.get_drawings()
        if 0 < (r := drawing["rect"]).width < 2
        and r.y0 < heading.y1 and r.y1 > caption.y0
    ]
    left = max((r.x1 for r in borders if r.x1 < heading.x0), default=None)
    right = min((r.x0 for r in borders if r.x0 > heading.x1), default=None)
    if left is None or right is None or abs((left + right) / 2 - center) > 2:
        raise ValueError("Missing or ambiguous lender signature borders")
    cell = pdf.Rect(left, heading.y1, right, caption.y0)
    if not page.rect.contains(cell) or cell.width < 200 or cell.height < 80:
        raise ValueError("Invalid lender signature cell")

    # Convert PyMuPDF's top-left coordinates to PDF user space, rounding inward.
    safe = (cell + (6, 6, -6, -6)) * ~page.transformation_matrix
    return SignatureCoordinate(
        pageNumber=page.number + 1,
        llx=ceil(safe.x0), lly=ceil(safe.y0),
        urx=floor(safe.x1), ury=floor(safe.y1),
    )


def lender_coordinates(doc, fields):
    """Find the lender boxes immediately before Part A and Part B, before user data is added."""
    first = fields["execution_place"]["page"] - 2
    second = fields["webtop_no"]["page"] - 2
    if not 0 <= first < second < len(doc):
        raise ValueError("Invalid lender signature page order")
    return _signing_area(doc[first]), _signing_area(doc[second])
