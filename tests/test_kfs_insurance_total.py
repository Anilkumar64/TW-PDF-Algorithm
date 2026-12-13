"""Salesforce supplies the insurance total independently of each premium."""

import json

import pymupdf
import pytest

from services.template_manager import REGIONAL_LANGUAGES, TemplateManager
from test_kfs_passthrough import ROUTES, read_result
from test_service import payload


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize(
    "total,expected,route",
    [
        (3500, "3,500.00", ROUTES[0]),
        (0, "0.00", ROUTES[1]),
        (None, "NA", ROUTES[0]),
        ("missing", "NA", ROUTES[1]),
        ("-123456.78", "-1,23,456.78", ROUTES[1]),
    ],
)
def test_insurance_total_cell(client, language, total, expected, route):
    """Verify the printed insurance total in its mapped cell for each response format."""
    body = payload("kfs", language)
    fees = body["feeAndCharges"]
    fees["hdfcInsurance"]["amountExcludingGST"] = 900
    fees["aigInsurance"]["amountExcludingGST"] = 700
    if total == "missing":
        fees.pop("totalInsuranceValue")
    else:
        fees["totalInsuranceValue"] = total
    response = client.post(route, params={"language": language}, json=body)
    data = read_result(response, route)
    _, config, _ = TemplateManager().paths("TW_KFS", language)
    fields = json.loads(config.read_bytes())["fields"]
    hdfc = fields["hdfc_life_insurance"]
    x0, top, x1, _ = hdfc["rect"]
    with pymupdf.open(stream=data) as doc:
        page = doc[hdfc["page"] - 1]
        # Check the actual row above HDFC independently of the new mapping.
        cell = pymupdf.Rect(x0, top - 15.5, x1, top - 0.5)
        assert page.get_text(clip=cell).strip() == expected
        assert page.get_text(clip=hdfc["rect"]).strip() == "900.00"
        assert page.get_text(clip=fields["tata_aig_insurance"]["rect"]).strip() == "700.00"
