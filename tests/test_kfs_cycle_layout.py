"""Keep the printed EPI cycle grid inside its own cell in each KFS master."""

import json

import pymupdf
import pytest

from services.template_manager import REGIONAL_LANGUAGES, TemplateManager


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
def test_epi_cycle_grid_stays_below_heading(language):
    """Check that the repayment cycle grid stays clear of its heading in each language."""
    template, fields, _ = TemplateManager().paths("TW_KFS", language)
    mapping = json.loads(fields.read_bytes())
    epi = mapping["fields"]["epi_amount"]
    cell = pymupdf.Rect(epi["rect"])
    with pymupdf.open(template) as doc:
        paths = doc[epi["page"] - 1].get_drawings()

    # Some masters paint a single blue band, others paint three header cells.
    headers = [
        p["rect"] for p in paths
        if p["fill"] and len(p["fill"]) == 3 and p["fill"][2] > p["fill"][0]
        and p["rect"].width > 20 and p["rect"].x0 >= cell.x1
        and p["rect"].y0 < cell.y1 and p["rect"].y1 > cell.y0
    ]
    assert headers
    top = min(rect.y0 for rect in headers)
    assert top >= cell.y0
    borders = [
        p["rect"].y0 for p in paths
        if p["type"] == "s" and p["rect"].height < 0.1
        and p["rect"].width > 150 and p["rect"].x0 >= cell.x1
        and top - 0.1 <= p["rect"].y0 <= cell.y1
    ]
    # Top, bottom of the blue header, and two date-range rows.
    assert len(set(round(y, 1) for y in borders)) == 4
