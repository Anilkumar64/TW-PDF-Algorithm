import re
from datetime import datetime

from services.errors import DocumentError
from settings import MAX_KFS_ROWS
from adapters.kfs_values import cell_text, currency_text, resolve_amounts

from adapters.salesforce_common import blank, invalid, get, scalar, fields, joined, items

from core.kfs_product import PRODUCT

KFS = PRODUCT.fields
ROW = PRODUCT.repayment_fields


def to_date(value):
    """Preserve the calendar day supplied by Salesforce, including for offsets."""
    if not isinstance(value, str):
        return value
    try:
        if re.fullmatch(r"[0-9]{1,2}([/-])[0-9]{1,2}\1[0-9]{4}", value):
            day = datetime.strptime(value.replace("-", "/"), "%d/%m/%Y")
        elif re.fullmatch(r"[0-9]{4}([/-])[0-9]{1,2}\1[0-9]{1,2}", value):
            day = datetime.strptime(value.replace("/", "-"), "%Y-%m-%d")
        elif re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])",
            value,
        ):
            day = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            return value
    except ValueError:
        return value
    return f"{day.day:02}/{day.month:02}/{day.year:04}"


def clean_text(value):
    """Collapse whitespace and HTML line breaks in disclosure text."""
    if not isinstance(value, str):
        return value
    return " ".join(re.sub(r"<\s*br\s*/?\s*>", " ", value, flags=re.IGNORECASE).split())


FEE_ITEMS = (
    "processingFee",
    "documentCharges",
    "hdfcInsurance",
    "aigInsurance",
    "cppInsurance",
)


def additional_fee_disclosures(body, data, extra=None):
    """Keep supplied fee bases separate, including fees outside the printed grid."""
    fees = get(body, "feeAndCharges")
    gross = get(fees, "additionalProcessingFee.grossAmount")
    net = scalar(fees, "additionalProcessingFee.amountExcludingGST")
    for key, item in (fees or {}).items():
        if key == "additionalProcessingFee" or not isinstance(item, dict):
            continue
        if key in FEE_ITEMS:
            continue
        bases = {"grossAmount": "gross", "amountExcludingGST": "excluding GST"}
        if key != "stampCharges":
            bases["amount"] = "amount"
        supplied = [(label, currency_text(scalar(item, name))) for name, label in bases.items()
                    if not blank(item.get(name))]
        if supplied:
            if extra is None or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_ -]{0,79}", key):
                raise DocumentError("UNMAPPED_DISCLOSURE", "Unmapped itemized fee needs a printable name.")
            # Include the source key so two identical display labels stay distinguishable.
            label = clean_text(scalar(item, "displayLabel"))
            if not blank(label) and not isinstance(label, str):
                invalid("Expected a text fee label.")
            name = f"{label} ({key})" if label and label != key else key
            for basis, value in supplied:
                extra.append((f"Fee in INR ({basis})", f"{name}   {value}"))
    if gross is None and net is None:
        return
    # An explicitly empty value prints NA in this otherwise optional row.
    data["other_charges"] = net
    data["additional_processing_fee_label"] = PRODUCT.additional_processing_fee_label


def malayalam_address(text, address):
    """Repair a duplicated Salesforce address prefix only when its parts agree."""
    if not isinstance(text, str):
        return text
    first, second, landmark = (
        clean_text(address.get(key))
        for key in ("addressLine1", "addressLine2", "landmark")
    )
    if not all(isinstance(part, str) and part for part in (first, second, landmark)):
        return text
    if first.casefold() != second.casefold():
        return text
    line = re.escape(first)
    prefix = rf"^({line})(?:[ ,]+{line})+[ ,]*(?={re.escape(landmark)}(?:[ ,]|$))"
    return re.sub(prefix, r"\1, ", text, count=1, flags=re.IGNORECASE)


def co_borrower_disclosures(body, language, extra=None):
    """Resolve co-borrower aliases into the fields available for the requested language."""
    parties = []
    party_keys = (
        "coApplicantDetails",
        "coBorrowerDetails",
        "coApplicants",
        "coBorrowers",
    )
    for key in party_keys:
        supplied = body.get(key)
        if supplied is None:
            continue
        candidates = supplied if isinstance(supplied, list) else [supplied]
        for person in candidates:
            if not isinstance(person, dict):
                invalid("Expected a co-borrower object.")
            address = clean_text(scalar(person, "residentialAddress.fullAddress"))
            if blank(address):
                address = joined(
                    get(person, "residentialAddress"),
                    "addressLine1 addressLine2 locality landmark city state pincode",
                    ", ",
                )
            address = clean_text(address)
            if language == "malayalam" and address:
                address = malayalam_address(address, get(person, "residentialAddress"))
            name = scalar(person, "accountName")
            values = {
                "coborrower_name": scalar(person, "applicantName") if blank(name) else name,
                "coborrower_constitution": scalar(person, "accountRecordType"),
                "coborrower_address": address,
            }
            if any(v is not None and str(v).strip() for v in values.values()):
                parties.append(values)
    if len(parties) > 1:
        if extra is None:
            invalid("Additional co-borrowers need a continuation page.")
        for index, party in enumerate(parties[1:], 2):
            for key, value in party.items():
                if not blank(value) and not isinstance(value, str):
                    invalid("Expected co-borrower details as text.")
                label = key.removeprefix("coborrower_")
                extra.append((f"Co-borrower {index} / {label}", clean_text(value) or "NA"))
    if parties:
        return parties[0]
    if any(key in body for key in party_keys):
        return {
            "coborrower_name": None,
            "coborrower_constitution": None,
            "coborrower_address": None,
        }
    return {}


def kfs_date(value):
    """Format recognized calendar dates and preserve other supplied text."""
    if blank(value):
        return None
    return to_date(value.strip() if isinstance(value, str) else value)


def repayment_row(source, warnings):
    """Map one row verbatim in the supplied order. Missing cells print NA."""
    row = {}
    for key, path in ROW.items():
        value = scalar(source, path)
        if blank(value):
            row[key] = None
            warnings.add("SCHEDULE_CELL_UNAVAILABLE")
        elif key == "installment_no":
            row[key] = cell_text(value)
        elif key == "date":
            row[key] = cell_text(kfs_date(value))
        else:
            row[key] = currency_text(value)
    return row


def kfs(body, trace_id, language):
    """Resolve the Salesforce TW disclosures without changing the source payload."""
    if not isinstance(body.get("repaymentSchedule"), dict):
        invalid("Supply repaymentSchedule as an object.")
    extra = []
    warnings = set()
    additional_apr = cell_text(scalar(body, "aprCalculation.additionalAnnualPercentageRate"))
    if additional_apr is not None:
        extra.append(("Additional APR (%)", additional_apr))
    data = fields(body, KFS)
    resolve_amounts(body, data, warnings)
    data.update(co_borrower_disclosures(body, language, extra))
    for field, key in (
        ("consent_ip_address", "ipAddress"),
        ("consent_mobile_number", "mobileNumber"),
    ):
        if blank(data.get(field)):
            value = scalar(body, "borrowerDetails." + key)
            if value is not None:
                data[field] = value
    additional_fee_disclosures(body, data, extra)
    account_name = scalar(body, "borrowerDetails.accountName")
    if not blank(account_name):
        data["borrower_name"] = account_name
    if "borrower_address" in data:
        data["borrower_address"] = clean_text(data["borrower_address"])
        if language == "malayalam":
            data["borrower_address"] = malayalam_address(
                data["borrower_address"],
                get(body, "borrowerDetails.residentialAddress"),
            )
    if not data.get("borrower_address"):
        address = joined(
            get(body, "borrowerDetails.residentialAddress"),
            "addressLine1 addressLine2 locality city state pincode",
            ", ",
        )
        if address:
            data["borrower_address"] = clean_text(address)
    # Identifiers are textual. Keep the digits (including leading zeros) from metadata.
    if blank(data.get("webtop_no")):
        data["webtop_no"] = scalar(body, "applicationDetails.webtopId")
    months = cell_text(scalar(body, "loanDetails.loanTenureMonths"))
    if months is not None:
        data["loan_term"] = f"{months} months"
    data.setdefault("borrower_name", None)
    if "date_of_kfs" in data:
        data["date_of_kfs"] = kfs_date(data["date_of_kfs"])
    data["schedule_as_of_date"] = kfs_date(data.get("schedule_as_of_date"))
    if data["schedule_as_of_date"] is None:
        warnings.add("SCHEDULE_DATE_UNAVAILABLE")
    rows = [repayment_row(source, warnings)
            for source in items(body, "repaymentSchedule.installments", MAX_KFS_ROWS)]
    if not rows:
        warnings.add("EMPTY_SCHEDULE")
    return {
        "requestId": body.get("requestId", trace_id),
        "recordId": scalar(body, "applicationDetails.opportunityId")
        or scalar(body, "metadata.loanApplicationId"),
        "data": {key: cell_text(value) for key, value in data.items()},
        "repaymentSchedule": rows,
        "supplement": extra,
        "warnings": sorted(warnings),
    }
