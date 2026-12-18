"""Shared direct-fee payload for standard and Top-Up two-wheeler annexures."""

from datetime import datetime
import re

from adapters.salesforce_common import blank, invalid, scalar
from models.kfs_schema import money_input


DOCUMENT = "TWO_WHEELER_TOPUP_ANNEXURE"
AMOUNT = "loanDetails.sanctionedLoanAmount"

# Geometry stays in each regional map. These are direct printed amounts, not
# aliases for the legacy contract's nested amountExcludingGST disclosures.
SOURCES = {
    "execution_place": "executionDetails.placeOfExecution",
    "execution_date": "executionDetails.dateOfExecution",
    "borrower_name": "borrowerDetails.applicantName",
    "borrower_constitution": "borrowerDetails.constitution",
    "borrower_address": "borrowerDetails.address",
    "co_applicant_name": "coBorrowerDetails.name",
    "co_applicant_constitution": "coBorrowerDetails.constitution",
    "co_applicant_address": "coBorrowerDetails.address",
    "vehicle_model": "assetDetails.vehicleModel",
    "engine_number": "assetDetails.engineNumber",
    "chassis_number": "assetDetails.chassisNumber",
    "vehicle_registration": "assetDetails.registrationNumber",
    "seller_code": "assetDetails.dealerCode",
    "asset_cost": "assetDetails.assetCost",
    "place_of_arbitration": "borrowerDetails.arbitrationJurisdiction",
    "jurisdiction": "borrowerDetails.arbitrationJurisdiction",
    "ip_address": "eSignDetails.ipAddress",
    "acceptance_timestamp": "eSignDetails.dateTimeStamp",
    "webtop_no": "loanDetails.loanProposalAccountNumber",
    "sanctioned_loan_amount": AMOUNT,
    "loan_term": "loanDetails.loanTerm",
    "number_of_epis": "loanDetails.numberOfEPIs",
    "epi_amount": "loanDetails.epiAmount",
    "interest_rate": "loanDetails.annualInterestRate",
    "processing_fee": "feesAndCharges.processingFees",
    "insurance_charges": "feesAndCharges.insuranceCharges",
    "insurance_frequency": "feesAndCharges.insuranceCharges",
    "hdfc_life_insurance": "feesAndCharges.hdfcLifeInsurance",
    "tata_aig_insurance": "feesAndCharges.tataAigGeneralInsurance",
    "additional_fee_label": None,
    "additional_fee_frequency": None,
    "additional_processing_fee": "feesAndCharges.anyOtherCharges",
    "other_penal_charges": None,
    "other_charges": None,
    "stamp_duty": "feesAndCharges.stampDuty",
    "post_disbursal_charges": "feesAndCharges.postDisbursalCharges",
    "documentation_charges": "feesAndCharges.documentationCharges",
    "cpp_charges": "feesAndCharges.cppCardProtectionPlan",
    "broken_period_interest": "feesAndCharges.brokenPeriodInterest",
    "annual_percentage_rate": "aprDetails.annualPercentageRate",
}
FOOTER = {
    "customer_name": "customerConsent.customerName",
    "consent_date": "customerConsent.consentDate",
    "customer_ip": "customerConsent.customerIP",
}


def apply_sources(mapping):
    """Bind shared cells on this request's copy, preserving standard-only fields."""
    for key, source in SOURCES.items():
        field = mapping["fields"][key]
        field["source"] = source
        field.pop("alias", None)
        field.pop("fallback", None)
    for key, source in FOOTER.items():
        field = mapping["consent_footer"][key]
        field["source"] = source
        field.pop("fallback", None)


def normalize(body):
    """Adapt the new envelope without changing the submitted data or the shared maps."""
    data = dict(body)
    applicant = scalar(body, "borrowerDetails.applicantName")
    name = scalar(body, "borrowerDetails.name")
    if name is not None:
        if "applicantName" not in body["borrowerDetails"]:
            data["borrowerDetails"] = {**body["borrowerDetails"], "applicantName": name}
        elif applicant != name:
            invalid(
                "Conflicting values for borrowerDetails.applicantName and borrowerDetails.name."
            )

    parts = []
    for key in ("manufacturer", "vehicleModel", "variant"):
        part = scalar(body, "assetDetails." + key)
        if not blank(part):
            if not isinstance(part, str):
                invalid(f"assetDetails.{key} must be text.")
            parts.append(part.strip())
    if parts:
        data["assetDetails"] = {**body["assetDetails"], "vehicleModel": " ".join(parts)}

    # The interest cell is already labelled as an annual percentage.
    rate = scalar(body, "loanDetails.annualInterestRate")
    if isinstance(rate, str) and not blank(rate):
        number = re.sub(r"\s*%(?:\s*p\.a\.?)?$", "", rate.strip(), flags=re.I)
        if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)", number):
            invalid("loanDetails.annualInterestRate requires an annual percentage.")
        data["loanDetails"] = {**body["loanDetails"], "annualInterestRate": number}

    # Salesforce sends local IST wall times, or ISO timestamps with an offset.
    for section, key in (
        ("eSignDetails", "dateTimeStamp"),
        ("customerConsent", "consentDate"),
    ):
        value = scalar(body, f"{section}.{key}")
        if isinstance(value, str) and re.fullmatch(
            r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}", value.strip()
        ):
            try:
                stamp = datetime.strptime(value.strip(), "%d-%m-%Y %H:%M:%S")
            except ValueError:
                invalid(f"Invalid date and time for {section}.{key}.")
            data[section] = {**body[section], key: stamp.isoformat()}

    # Every valuation cell is preprinted as not applicable. Never issue a PDF
    # that silently omits a charge or guesses which party receives it.
    valuation = scalar(body, "feesAndCharges.valuationFees")
    if valuation is not None:
        try:
            if money_input(valuation) != 0:
                invalid(
                    "feesAndCharges.valuationFees conflicts with the printed valuation row."
                )
        except ValueError:
            invalid("feesAndCharges.valuationFees requires a numeric amount or null.")
    return data
