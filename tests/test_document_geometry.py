"""Protect template rules and masthead artwork when composing dynamic content."""
import json

import pymupdf as pdf
import pytest

from services.pdf_filler import populate
from services.pdf_validator import Manifest
from services.template_manager import REGIONAL_LANGUAGES, TemplateManager


@pytest.mark.parametrize("name", ["ಶ್ರೀ ಲಕ್ಷ್ಮಿ Rao 12", "శ్రీ లక్ష్మి Rao 12", "லட்சுமி Rao 12"])
def test_script_ink_above_rule(name):
    """The printed line stays below the entire stencil even after a size retry."""
    _, mapping, _ = TemplateManager().paths("TW_APPLICATION_FORM", "kannada", True)
    spec = json.loads(mapping.read_bytes())
    field = spec["fields"]["applicant_name"]
    spec["fields"] = {"applicant_name": field}
    with pdf.open() as doc:
        page = doc.new_page()
        populate(doc, spec, {"applicant_name": name}, Manifest())
        mask, = page.get_image_info()
        assert mask["bbox"][3] <= field["y"] - 0.39
        assert name in page.get_text()


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
def test_schedule_joins_template(language):
    """Match principal divider to the printed rule and preserve all logo strokes."""
    template, mapping, _ = TemplateManager().paths("TW_KFS", language)
    spec = json.loads(mapping.read_bytes())
    assert spec["language"] == language
    table = spec["repayment_table"]
    mast = pdf.Rect(table["masthead_rect"])
    header = pdf.Rect(table["header_rect"])
    boundary = header.x0 + sum(col["width"] for col in table["columns"][:3])
    with pdf.open(template) as doc:
        page = doc[table["source_page"] - 1]
        rules = [d["rect"] for d in page.get_drawings()]
        assert not any(r.y0 < mast.y1 < r.y1 and r.width > 1 for r in rules)
        assert any(r.width < 1 and r.y0 < header.y1 < r.y1
                   and abs(r.x0 - boundary) < 0.1 for r in rules)


@pytest.mark.parametrize("language,value", [
    ("assamese", "99,99,99,99,99,999.99"),
    ("tamil", "-9,99,99,99,99,999.99"),
])
def test_aligned_principal_keeps_previous_capacity(language, value):
    """Previously printable principal values retain their digits and clear both rules."""
    from services.table_generator import generate_table_pdf

    _, mapping, _ = TemplateManager().paths("TW_KFS", language)
    table = json.loads(mapping.read_bytes())["repayment_table"]
    columns = table["columns"]
    row = ["1", "01/01/2027", "0.00", value, "0.00", "1.00"]
    raw, _ = generate_table_pdf(
        [row], columns, row_height=table["row_height"],
        font_size=table["font_size"], available_height=50,
        page=table["source_page"], language=language, row_offset=0,
    )
    with pdf.open(stream=raw, filetype="pdf") as document:
        word, = [w for w in document[0].get_text("words") if w[4] == value]
    left = sum(c["width"] for c in columns[:3])
    assert left + 1.25 <= word[0] < word[2] <= left + columns[3]["width"] - 1.25


@pytest.mark.parametrize("index", [0, 1])
def test_covered_photo_rejected(index, monkeypatch):
    """A blank overlay must fail even when the photo object is still embedded."""
    from services import pdf_filler, pdf_validator
    from test_service import payload
    from adapters.salesforce_application import application

    manager = TemplateManager()
    template, spec = manager.resolve("TW_APPLICATION_FORM", "hindi")
    data = application(payload("joint", "hindi"))["data"]
    original_check = pdf_filler.validate_output

    def cover(raw, source, manifest):
        original_check(raw, source, manifest)
        with pdf.open(stream=raw, filetype="pdf") as doc:
            doc[index].draw_rect(manifest.photo_regions[index], fill=(1, 1, 1), color=None)
            return original_check(doc.tobytes(), source, manifest)

    monkeypatch.setattr(pdf_filler, "validate_output", cover)
    with pytest.raises(pdf_validator.PdfValidationError):
        pdf_filler.fill_pdf(template, spec, data)
