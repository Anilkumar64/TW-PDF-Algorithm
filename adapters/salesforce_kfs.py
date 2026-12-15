import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import TypeAdapter, ValidationError

from models.kfs_schema import Amount, money_input
from services.errors import DocumentError
from settings import MAX_KFS_ROWS


from adapters.salesforce_common import blank, invalid, get, scalar, fields, joined, items

from core.kfs_product import PRODUCT

KFS = PRODUCT.fields
ROW = PRODUCT.repayment_fields


def amount(value):
    """Convert a Salesforce amount to Decimal and translate invalid input to a financial error."""
    try:
        return money_input(value)
    except ValueError:
        raise DocumentError(
            "INVALID_FINANCIAL_DATA", "Invalid Salesforce amount."
        ) from None


def to_date(value):
    """Preserve the calendar day supplied by Salesforce, including for offsets."""
    if not isinstance(value, str):
        return value
    try:
        if re.fullmatch(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", value):
            day = datetime.strptime(value, "%d/%m/%Y")
        elif re.fullmatch(r"[0-9]{2}-[0-9]{2}-[0-9]{4}", value):
            day = datetime.strptime(value, "%d-%m-%Y")
        elif re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            day = datetime.strptime(value, "%Y-%m-%d")
        elif re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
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
PAISE = Decimal("0.01")
CURRENCY = TypeAdapter(Amount)


def fee_amount(value):
    """Apply the currency field constraints to a parsed fee."""
    try:
        return CURRENCY.validate_python(amount(value))
    except ValidationError:
        raise DocumentError(
            "INVALID_FINANCIAL_DATA", "Invalid Salesforce amount."
        ) from None


def additional_fee_disclosures(body, data):
    """Map the additional processing fee and reject itemized charges with no printable field."""
    fees = get(body, "feeAndCharges")
    gross = scalar(fees, "additionalProcessingFee.grossAmount")
    net = scalar(fees, "additionalProcessingFee.amountExcludingGST")
    for key, item in (fees or {}).items():
        if key in (*FEE_ITEMS, "additionalProcessingFee") or not isinstance(item, dict):
            continue
        if any(
            item.get(field) is not None and amount(item[field]) != 0
            for field in ("grossAmount", "amountExcludingGST")
        ):
            raise DocumentError("UNMAPPED_DISCLOSURE", "Unmapped itemized fee.")
    if net is None and (gross is None or amount(gross) == 0):
        return
    if net is None:
        invalid("Supply the tax-exclusive additional processing fee.")
    # The Salesforce net can have more precision than the printed currency cell.
    raw_net = amount(net)
    if raw_net.adjusted() > 15:
        invalid("Additional processing fee exceeds display precision.")
    printed_net = fee_amount(raw_net.quantize(PAISE, rounding=ROUND_HALF_UP))
    data["other_charges"] = printed_net
    data["additional_processing_fee_label"] = PRODUCT.additional_processing_fee_label
    if (rate := scalar(fees, "gstRate")) is not None:
        amount(rate)
    supplied_tax = data.get("total_gst")
    if gross is not None:
        gross = fee_amount(gross)
    if not raw_net and not gross:
        return

    # A supplied total, including zero, is authoritative. Only derive a missing
    # display value when all contributing amounts are available.
    if gross is None and supplied_tax is None:
        invalid("Supply total GST or the gross additional processing fee.")
    tax = gross - printed_net if supplied_tax is None else None
    for item in FEE_ITEMS:
        item_net = scalar(fees, item + ".amountExcludingGST")
        item_gross = scalar(fees, item + ".grossAmount")
        if item_gross is None:
            if tax is not None and item_net is not None and amount(item_net) != 0:
                invalid("Supply total GST or gross and net itemized fees.")
            continue
        gross_amount = fee_amount(item_gross)
        if tax is not None:
            tax += gross_amount - fee_amount(item_net)
    if tax is not None:
        data["total_gst"] = tax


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


def co_borrower_disclosures(body, language):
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
            elif person.get("accountId") or person.get("applicantId"):
                invalid("Co-borrower details are missing for the supplied co-borrower.")
    if len(parties) > 1:
        invalid("The KFS template has room for one co-borrower.")
    if parties:
        return parties[0]
    if any(key in body for key in party_keys):
        return {
            "coborrower_name": None,
            "coborrower_constitution": None,
            "coborrower_address": None,
        }
    return {}


def kfs(body, trace_id, language):
    """Check printed product terms and map Salesforce disclosures and instalments to a KFS request.
    """
    # These terms are fixed on the master. They do not constrain schedule rows.
    for path, expected in (
        ("metadata.currency", PRODUCT.terms.currency),
        ("metadata.curr", PRODUCT.terms.currency),
        ("repaymentSchedule.curr", PRODUCT.terms.currency),
        ("repaymentSchedule.currency", PRODUCT.terms.currency),
        ("loanDetails.repaymentFrequency", PRODUCT.terms.frequency),
        ("loanDetails.interestRateType", PRODUCT.terms.rate_type),
    ):
        supplied = scalar(body, path)
        if supplied is not None and (
            not isinstance(supplied, str) or supplied.casefold() != expected.casefold()
        ):
            invalid("The supplied product terms differ from the printed KFS terms.")
    due_day = scalar(body, "loanDetails.repaymentDueDay")
    if due_day is not None and (type(due_day) is not int or due_day != PRODUCT.terms.monthly_due_day):
        invalid("Repayment due day differs from the printed KFS cycle.")
    additional_apr = scalar(body, "aprCalculation.additionalAnnualPercentageRate")
    if additional_apr is not None and amount(additional_apr) != 0:
        raise DocumentError(
            "UNMAPPED_DISCLOSURE",
            "The KFS mapping has no separate field for the additional fee or APR.",
        )
    for fee in FEE_ITEMS:
        obj = get(body, "feeAndCharges." + fee)
        if (
            scalar(obj, "grossAmount") is not None
            and scalar(obj, "amountExcludingGST") is None
        ):
            invalid("Supply the tax-exclusive fee for the printed KFS.")
    data = fields(body, KFS)
    data.update(co_borrower_disclosures(body, language))
    for field, key in (
        ("consent_ip_address", "ipAddress"),
        ("consent_mobile_number", "mobileNumber"),
    ):
        if blank(data.get(field)):
            value = scalar(body, "borrowerDetails." + key)
            if value is not None:
                data[field] = value
    additional_fee_disclosures(body, data)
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
    # Compare identifiers as supplied. Numeric comparison would erase leading zeros.
    alternate_id = scalar(body, "applicationDetails.webtopId")
    if not blank(alternate_id):
        primary_id = data.get("webtop_no")
        if blank(primary_id):
            data["webtop_no"] = alternate_id
        elif type(primary_id) is not type(alternate_id) or primary_id != alternate_id:
            invalid("Conflicting Salesforce Webtop identifiers.")
    for key, path in (
        ("sanctioned_loan_amount", "applicationDetails.approvedLoanAmount"),
        ("annual_percentage_rate", "aprCalculation.annualPercentageRate"),
        ("broken_period_interest", "feeAndCharges.bpiCharges"),
        ("net_disbursed_amount", "feeAndCharges.netDisbursementAmount"),
    ):
        if key not in data and (value := scalar(body, path)) is not None:
            data[key] = value
        elif (
            key in data
            and (value := scalar(body, path)) is not None
        ):
            if amount(value) != amount(data[key]):
                invalid("Conflicting Salesforce amounts for the same KFS disclosure.")
    months = scalar(body, "loanDetails.loanTenureMonths")
    if months is not None:
        if type(months) is not int:
            invalid("Expected a whole number of loan tenure months.")
        data["loan_term"] = f"{months} months"
    # Preserve explicit null disclosures separately from omitted required keys.
    for key in ("borrower_name", "sanctioned_loan_amount", "schedule_as_of_date"):
        parent, leaf = KFS[key].split(".")
        section = get(body, parent)
        if isinstance(section, dict) and leaf in section:
            data.setdefault(key, scalar(section, leaf))
    for key in ("date_of_kfs", "schedule_as_of_date"):
        if key in data:
            data[key] = to_date(data[key])
    rows = [
        {target: scalar(row, source) for target, source in ROW.items() if source in row}
        for row in items(body, "repaymentSchedule.installments", MAX_KFS_ROWS)
    ]
    if not rows:
        raise DocumentError(
            "INVALID_REPAYMENT_SCHEDULE",
            "repaymentSchedule.installments requires at least one row.",
        )
    missing = [
        f"repaymentSchedule.installments[{index}].{source} is required."
        for index, row in enumerate(rows)
        for key, source in ROW.items() if key not in row
    ]
    if missing:
        raise DocumentError("INVALID_REPAYMENT_SCHEDULE", missing[0], errors=missing)
    for row in rows:
        row["date"] = to_date(row["date"])
    # Summary fields have no separate schedule cells. Check syntax only.
    for key in ("totalPrincipal", "totalInterest", "totalRepayment"):
        supplied = scalar(body, "repaymentSchedule." + key)
        if supplied is not None:
            amount(supplied)
    return {
        "requestId": body.get("requestId", trace_id),
        "recordId": scalar(body, "applicationDetails.opportunityId")
        or scalar(body, "metadata.loanApplicationId"),
        "number_of_installments": scalar(body, "repaymentSchedule.totalInstallments"),
        "data": data,
        "repaymentSchedule": rows,
    }
