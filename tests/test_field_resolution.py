"""Ensure fallback paths do not hide a party or select an ambiguous printed identifier."""

from copy import deepcopy

import pytest

from adapters.salesforce_kfs import co_borrower_disclosures, kfs
from services.errors import DocumentError
from test_service import payload


@pytest.mark.parametrize("alias", ["coApplicantDetails", "coBorrowerDetails", "coApplicants", "coBorrowers"])
@pytest.mark.parametrize("empty", [None, "", "   ", " <br /> "])
def test_co_borrower_fallback(alias, empty):
    """Use available name and address parts when display fields are empty."""
    person = {
        "accountName": "   ",
        "applicantName": "Joint Fixture",
        "residentialAddress": {"fullAddress": empty, "addressLine1": "42 Test Way", "city": "Pune"},
    }
    values = co_borrower_disclosures({alias: [person]}, "hindi")
    assert values["coborrower_name"] == "Joint Fixture"
    assert values["coborrower_address"] == "42 Test Way, Pune"


@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_webtop_aliases(reverse):
    """Reject conflicting identifiers even when the envelope order changes."""
    body = payload("kfs", "hindi")
    body["metadata"]["webtopId"] = "0012"
    body["applicationDetails"]["webtopId"] = "12"
    if reverse:
        body = dict(reversed(body.items()))
    with pytest.raises(DocumentError, match="Conflicting Salesforce"):
        kfs(body, "req", "hindi")


@pytest.mark.parametrize("primary", [None, "", "  ", "0012"])
def test_webtop_fallback(primary):
    """Preserve leading zeros and use the fallback only for absent or blank metadata."""
    body = payload("kfs", "hindi")
    body["metadata"]["webtopId"] = primary
    body["applicationDetails"]["webtopId"] = "0012"
    assert kfs(deepcopy(body), "req", "hindi")["data"]["webtop_no"] == "0012"


@pytest.mark.parametrize("field", ["ipAddress", "mobileNumber"])
def test_blank_consent_contact(field):
    """Whitespace follows the same borrower fallback as an empty consent contact."""
    body = payload("kfs", "telugu")
    body["customerAcceptance"][field] = "  "
    key = "consent_ip_address" if field == "ipAddress" else "consent_mobile_number"
    assert kfs(body, "req", "telugu")["data"][key] == body["borrowerDetails"][field]


def test_same_address_landmark_stays_with_its_owner():
    """Only use each party's own landmark when the permanent address is the same."""
    from adapters.salesforce_application import application

    body = payload("joint", "hindi")
    for party, landmark in ((body, "Park A"), (body["coApplicant"], "Park B")):
        party["residentialAddress"]["landmark"] = landmark
        party["permanentAddress"] = {"sameAsCurrentAddress": True, "landmark": "  "}
    result = application(body)["data"]
    assert result["permanent_landmark"] == "Park A"
    assert result["co_applicant_permanent_landmark"] == "Park B"
