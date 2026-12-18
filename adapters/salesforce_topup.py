"""Salesforce two-wheeler annexure envelope and configured disclosure values."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from adapters import topup_annexure
from adapters.salesforce_common import blank, get, invalid, scalar
from models.kfs_schema import calendar_date, currency_input, money_input
from services.errors import DocumentError, ErrorDetail
from settings import MAX_DATA_KEYS

TOPUP_TYPE = "TW_TOP_UP"
TOPUP_DOCUMENT = "TWO_WHEELER_TOPUP_LOAN_Annexure"


TERMS_TYPE = "TW_TERMS"
TERMS_DOCUMENT = "TWO_WHEELER_LOAN__ANNEXURE"
ANNEXURES = {TOPUP_TYPE: TOPUP_DOCUMENT, TERMS_TYPE: TERMS_DOCUMENT}
DIRECT_ANNEXURES = {
    topup_annexure.DOCUMENT: TOPUP_TYPE,
    "TWO_WHEELER_ANNEXURE": TERMS_TYPE,
    "two_wheller_annexure": TERMS_TYPE,  # Exact Salesforce spelling.
    "TWO_WHELLER_ANNEXURE": TERMS_TYPE,
}
ANNEXURE_SELECTORS = {name: kind for kind, name in ANNEXURES.items()}
ANNEXURE_SELECTORS.update(DIRECT_ANNEXURES)
SIGNATURE_KEYS = {"borrowerSignatureBase64", "coBorrowerSignatureBase64"}


@dataclass(frozen=True)
class AnnexureRequest:
    """Validated envelope. Field resolution uses the selected language's mapping."""

    language: str
    requestId: str
    recordId: str | None
    data: dict
    formType: str
    direct_fees: bool = False


def identifier(value, path):
    """Keep file names and correlation IDs within the existing API contract."""
    if value is not None and (
        not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value)
    ):
        invalid(f"{path} must be a valid identifier.")
    return value


def validate_issuance(req):
    """Check borrower identity and validate a sanctioned amount only when supplied."""
    name_path = (
        "borrowerDetails.name"
        if req.formType == TERMS_TYPE and not req.direct_fees
        else "borrowerDetails.applicantName"
    )
    amount_path = topup_annexure.AMOUNT if req.direct_fees else "loanDetails.loanAmount"
    name = get(req.data, name_path)
    errors = []
    if (
        not isinstance(name, str)
        or name.strip().casefold() in {"na", "n/a", "null", "none"}
        or not any(c.isalpha() for c in name)
    ):
        errors.append(ErrorDetail(f"{name_path} requires a borrower name.", "REQUIRED_FIELD_MISSING", name_path))
    try:
        # Both maps print this exact field. A requested amount is a different disclosure.
        amount = get(req.data, amount_path)
        if amount is not None:
            currency_input(amount)
    except ValueError:
        errors.append(ErrorDetail(f"{amount_path} requires a numeric amount.", "INVALID_FINANCIAL_DATA", amount_path))
    if errors:
        raise DocumentError("INVALID_REQUEST", errors[0], errors=errors)


def annexure(body, query_languages, trace_id, supported, kind):
    """Route only explicit annexure requests with a single metadata language."""
    if body.keys() & {"requestMetadata", "formType", "data", "repaymentSchedule"}:
        invalid("Ambiguous annexure envelope.")
    meta = body["metadata"]
    requested = [
        meta.get(key)
        for key in ("PreferredLanguage", "preferredLanguage")
        if key in meta
    ]
    choices = (
        requested
        + list(query_languages)
        + [
            obj["language"]
            for obj in (meta, body)
            if "language" in obj and obj["language"] is not None
        ]
    )
    if (
        not requested
        or any(not isinstance(v, str) for v in choices)
        or len({v.strip().lower() for v in choices}) != 1
    ):
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE",
            "Supply one supported metadata.PreferredLanguage for the annexure.",
        )
    language = requested[0].strip().lower()
    if language not in supported:
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE",
            ErrorDetail(
                "Unsupported language. Set metadata.PreferredLanguage to a supported regional language.",
                "UNSUPPORTED_LANGUAGE",
                "metadata.PreferredLanguage",
            ),
        )
    selector = meta.get("documentType")
    direct = isinstance(selector, str) and DIRECT_ANNEXURES.get(selector) == kind
    if meta.get("currency", "INR" if direct else None) != "INR":
        invalid("metadata.currency must be INR.")
    pending = [body]
    size = 0
    while pending:
        obj = pending.pop()
        size += len(obj)
        if size > MAX_DATA_KEYS:
            raise DocumentError("REQUEST_TOO_LARGE", "Too many request fields.", 413)
        for key, value in obj.items():
            if isinstance(value, dict):
                pending.append(value)
            elif isinstance(value, list):
                invalid("Annexure expects objects and scalar values.")
            elif isinstance(value, str) and len(value) > 4096:
                if (
                    kind == TERMS_TYPE
                    and obj is body.get("customerAcceptance")
                    and key in SIGNATURE_KEYS
                    and len(value) <= 350000
                ):
                    continue
                raise DocumentError(
                    "REQUEST_TOO_LARGE", "Field exceeds size limit.", 413
                )
    # Use the document's configured name for the agreement and its footer.
    # The other spelling is a fallback, never a competing display value.
    primary, alternate = "applicantName", "name"
    if kind == TERMS_TYPE and not direct:
        primary, alternate = alternate, primary
    borrower = get(body, "borrowerDetails")
    if blank(scalar(borrower, primary)) and not blank(name := scalar(borrower, alternate)):
        body = {**body, "borrowerDetails": {**borrower, primary: name}}
    if direct:
        body = topup_annexure.normalize(body)
    record = meta.get("loanApplicationId") or scalar(
        body, "metadata.opportunityId" if direct else "applicationDetails.opportunityId"
    )
    return AnnexureRequest(
        language,
        identifier(meta.get("requestId"), "metadata.requestId") or trace_id,
        identifier(record, "Loan application ID"),
        body,
        kind,
        direct_fees=direct,
    )


def lookup(body, path):
    """Preserve signed values and zero while treating empty strings as missing."""
    value = get(body, path) if path else None
    if blank(value):
        return None
    return value.strip() if isinstance(value, str) else value


def resolve(body, field, *, standard=False):
    """Apply the declared source, alias, fallback and tax basis for one cell."""
    source = field["source"]
    if not source:
        return None
    kind = field["format"]
    value = lookup(body, source)
    try:
        if value is None:
            value = lookup(body, field.get("alias"))
        if value is None:
            value = lookup(body, field.get("fallback"))
        if not standard and source.startswith("feeAndCharges.additionalProcessingFee."):
            amount = lookup(
                body, "feeAndCharges.additionalProcessingFee.amountExcludingGST"
            )
            gross = lookup(body, "feeAndCharges.additionalProcessingFee.grossAmount")
            if amount is None and gross is not None:
                if money_input(gross) != 0:
                    invalid("additionalProcessingFee requires amountExcludingGST")
                amount = 0
            if "default_label" in field:
                if amount is not None and value is None:
                    value = field["default_label"]
            else:
                value = amount
        if value is None:
            return None
        if kind == "address":
            if not isinstance(value, dict):
                invalid(f"{source} must be an object.")
            parts = [lookup(value, key) for key in field["components"]]
            if any(type(v) not in (str, int) for v in parts if v is not None):
                invalid(f"{source} requires text or integer address components.")
            return ", ".join(str(v) for v in parts if v is not None) or None
        if kind == "frequency":
            return field["when_present"]
        if kind == "date":
            return calendar_date(value).strftime("%d/%m/%Y")
        if kind in ("timestamp", "consent_timestamp"):
            if not isinstance(value, str) or not re.search(r"[T ]\d\d:\d\d", value):
                invalid(f"{source} requires a date and time.")
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None and lookup(body, source) is None:
                invalid("eSignDateTime needs a timezone")
            if stamp.tzinfo:
                stamp = stamp.astimezone(timezone(timedelta(hours=5, minutes=30)))
            if kind == "consent_timestamp":
                return stamp.strftime("%d-%m-%Y %H:%M:%S")
            return stamp.strftime("%d/%m/%Y %H:%M:%S IST")
        if kind in ("months", "count"):
            number = money_input(value)
            if number != number.to_integral_value():
                invalid(f"{source} must be a whole number.")
            count = int(number)
            if kind == "count":
                return count
            return f"{count} month" if count == 1 else f"{count} months"
        if kind == "rate":
            return money_input(value)
        if kind == "currency" or (kind == "disclosure" and not isinstance(value, str)):
            return currency_input(value)
        if kind == "city_tick" and isinstance(value, str):
            return value.title()
        if type(value) not in (int, str):
            invalid(f"{source} requires text or an identifier.")
        return str(value)
    except (ArithmeticError, ValueError, TypeError):
        invalid(f"Invalid {kind} value for {source}.")


def topup(body, query_languages, trace_id, supported):
    """Validate an offline Top-Up preview using the same Salesforce envelope."""
    return annexure(body, query_languages, trace_id, supported, TOPUP_TYPE)


ABSENT = object()


def supplied(body, path):
    """Look up a leaf without conflating omitted values and JSON null."""
    if not path:
        return ABSENT
    obj = body
    for part in path.split("."):
        if obj is None:
            return ABSENT
        if not isinstance(obj, dict):
            invalid(f"Expected an object while reading {path}.")
        if part not in obj:
            return ABSENT
        obj = obj[part]
    return obj


def terms_value(body, field):
    """Apply standard annexure presence rules before alias resolution or formatting."""
    source = field["source"]
    value = supplied(body, source)
    if value is ABSENT:
        value = supplied(body, field.get("alias") or field.get("fallback"))
    if value is ABSENT or value is None:
        return value
    if isinstance(value, str) and not value.strip():
        invalid(f"{source} cannot be empty.")
    if field["format"] == "image":
        return value
    if (
        field["format"] == "address"
        and isinstance(value, dict)
        and not any(part in value for part in field["components"])
    ):
        return ABSENT
    return resolve(body, field, standard=True)


def consent_footer_values(body, footer):
    """Resolve the signer's details once. An e-sign timestamp alone cannot attest OTP consent."""
    values = {}
    for key in ("customer_name", "consent_date", "customer_ip"):
        field = footer[key]
        value = supplied(body, field["source"])
        if value is ABSENT:
            value = supplied(body, field.get("fallback"))
        if value is not ABSENT:
            values[key] = None if blank(value) else resolve(body, field)
    if values.get("consent_date"):
        values["confirmation"] = "Available From Customer"
    return values


def check_terms_rows(body, fields):
    """Prevent silent loss of extra charges on editions with a different table."""
    excluded = (
        ("additionalContingentCharge1", "additionalContingentCharge2")
        if "extra_fee_label" in fields
        else ("additionalFeeRow",)
    )
    for row in excluded:
        if get(body, "feeAndCharges." + row) is not None:
            invalid(f"{row} has no row in this language edition.")
