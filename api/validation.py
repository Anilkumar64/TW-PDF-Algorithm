"""Read bounded request bodies and validate Salesforce document payloads."""

from decimal import Decimal
import json
import re

from pydantic import ValidationError

from api.json_diagnostics import syntax_message, recover_members
from adapters.salesforce_common import json_type, scalar
from adapters.salesforce_topup import ANNEXURES, ANNEXURE_SELECTORS, annexure, validate_issuance
from core.kfs_product import PRODUCT
from adapters.salesforce_application import APPLICATION
from models.kfs_schema import KfsData, KfsRequest, RepaymentRow, SalesforceKfsRequest, SalesforceRepaymentRow
from adapters.salesforce_payload import normalize, to_date
from models.schemas import GeneratePdfRequest
from services.errors import DocumentError, ErrorDetail
from services.template_manager import TYPES, document_languages
from settings import MAX_DATA_KEYS, MAX_KFS_ROWS, MAX_REQUEST_BYTES


class JsonPolicyError(ValueError):
    """A fixed, safe explanation for non-standard JSON."""


def reject_constant(_):
    """Reject non-finite numeric constants that Python's JSON decoder otherwise accepts."""
    raise JsonPolicyError("Non-finite numbers are not valid JSON.")


def unique_keys(pairs):
    """Reject repeated object keys before a later value can overwrite an earlier one."""
    result = dict(pairs)
    if len(pairs) != len(result):
        raise JsonPolicyError("JSON object contains a duplicate key.")
    return result


async def read_body(request):
    """Bound the request size using both the declared length and the bytes received."""
    declared = request.headers.get("content-length")
    if declared is not None and (
        not declared.isdecimal()
        or len(declared) > 12
        or int(declared) > MAX_REQUEST_BYTES
    ):
        raise DocumentError("REQUEST_TOO_LARGE", "Request exceeds body limit.", 413)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise DocumentError("REQUEST_TOO_LARGE", "Request exceeds body limit.", 413)
        raw.extend(chunk)
    return raw


def parse_json(raw, issues=None):
    """Decode the request and collect recoverable JSON errors for field-level reporting."""
    try:
        return json.loads(
            raw,
            parse_float=Decimal,
            parse_constant=reject_constant,
            object_pairs_hook=unique_keys,
        )
    except json.JSONDecodeError as exc:
        message = syntax_message(exc)
        if issues is not None:
            repaired, found = recover_members(exc.doc)
            if repaired is not None:
                try:
                    body = parse_json(repaired)
                except DocumentError:
                    raise DocumentError("INVALID_REQUEST", message, errors=[message, *found]) from None
                issues.extend(found)
                return body
        raise DocumentError("INVALID_REQUEST", message) from None
    except JsonPolicyError as exc:
        raise DocumentError("INVALID_REQUEST", str(exc)) from None
    except UnicodeDecodeError:
        raise DocumentError("INVALID_REQUEST", "Invalid JSON text encoding.") from None
    except RecursionError:
        raise DocumentError("INVALID_REQUEST", "JSON nesting is too deep.") from None
    except (ValueError, ArithmeticError):
        raise DocumentError("INVALID_REQUEST", "Invalid JSON.") from None


def validation_message(error, model, envelope):
    """Translate a model error into a diagnostic using the caller's field names."""
    # Report only server-defined names. Pydantic locations can contain arbitrary
    # client keys and union branch names, neither of which belongs in a response.
    loc = error["loc"]
    field = loc[0] if loc and loc[0] in model.model_fields else None
    if field == "data" and len(loc) > 1:
        key = loc[1]
        if envelope == "metadata" and key in PRODUCT.fields:
            field = PRODUCT.fields[key]
        elif envelope == "requestMetadata" and key in APPLICATION:
            field = APPLICATION[key]
        elif key in KfsData.model_fields or key in APPLICATION:
            field = f"data.{key}"
    elif field == "repaymentSchedule":
        if envelope:
            field += ".installments"
        if len(loc) > 1 and isinstance(loc[1], int):
            field += f"[{loc[1]}]"
            if len(loc) > 2 and loc[2] in RepaymentRow.model_fields:
                field += "." + (PRODUCT.repayment_fields[loc[2]] if envelope else loc[2])
    elif envelope and field == "sourceSystem":
        field = f"{envelope}.sourceSystem"
    elif envelope == "metadata" and field == "number_of_installments":
        field = "repaymentSchedule.totalInstallments"
    elif not loc and issubclass(model, KfsRequest):
        field = "repaymentSchedule"
    reason = {
        "missing": "is required", "string_type": "must be text",
        "bool_type": "must be a JSON boolean", "int_type": "must be an integer",
        "list_type": "must be an array", "extra_forbidden": "contains an unexpected field",
    }.get(error["type"], "failed document validation")
    if model is GeneratePdfRequest and loc[:1] == ("data",) and len(loc) > 1:
        reason = "requires a scalar value or null"
    if error["type"] == "value_error":
        reason = {
            "Value error, invalid amount": "must be a finite number",
            "Value error, invalid decimal magnitude": "exceeds the allowed numeric range",
            "Value error, invalid calendar date": "must be a valid calendar date",
        }.get(error["msg"], reason)
    received = "no value supplied" if error["type"] == "missing" else json_type(error.get("input"))
    return ErrorDetail(f"{field or 'Request'} {reason}. Received {received}.",
                       error["type"].upper(), field)


def application_diagnostics(body):
    """Collect independent adapter errors before normalizing the application."""
    issues = []
    for prefix, part in (("", body), ("coApplicant.", body.get("coApplicant"))):
        if not isinstance(part, dict):
            continue
        metadata = body.get("requestMetadata")
        if prefix and isinstance(metadata, dict) and metadata.get("hasCoApplicant") is False:
            continue
        for path in APPLICATION.values():
            try:
                scalar(part, path)
            except DocumentError as exc:
                issues.append(ErrorDetail(prefix + str(exc), "FIELD_TYPE", prefix + path))
        for path in ("requestMetadata.hasCoApplicant", "applicant.identityDetails.panAvailable"):
            try:
                value = scalar(part, path)
            except DocumentError as exc:
                issues.append(ErrorDetail(prefix + str(exc), "FIELD_TYPE", prefix + path))
                continue
            parent = part.get("requestMetadata")
            explicit_flag = path.startswith("requestMetadata.") and isinstance(parent, dict) and "hasCoApplicant" in parent
            if (explicit_flag or value is not None) and type(value) is not bool:
                field = prefix + path
                issues.append(ErrorDetail(f"{field} must be a JSON boolean. Received {json_type(value)}.",
                                          "BOOL_TYPE", field))
    return issues


def kfs_row_diagnostics(body):
    """Collect repayment cell errors with the corresponding Salesforce row paths."""
    schedule = body.get("repaymentSchedule")
    rows = schedule.get("installments") if isinstance(schedule, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_KFS_ROWS:
        return []
    issues = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            field = f"repaymentSchedule.installments[{index}]"
            issues.append(ErrorDetail(f"{field} must be an object.", "OBJECT_TYPE", field))
            continue
        values = {key: row[source] for key, source in PRODUCT.repayment_fields.items() if source in row}
        if "date" in values:
            values["date"] = to_date(values["date"])
        try:
            SalesforceRepaymentRow.model_validate(values)
        except ValidationError as exc:
            for error in exc.errors(include_context=False, include_url=False):
                if error["type"] == "missing":
                    source = PRODUCT.repayment_fields[error["loc"][0]]
                    field = f"repaymentSchedule.installments[{index}].{source}"
                    issues.append(ErrorDetail(f"{field} is required.", "MISSING", field))
                else:
                    error["loc"] = ("repaymentSchedule", index, *error["loc"])
                    issues.append(validation_message(error, SalesforceKfsRequest, "metadata"))
    return issues


def validate_request(raw, request):
    """Combine syntax and field errors so recovered JSON never reaches the renderer."""
    issues = []
    body = parse_json(raw, issues)
    try:
        result = validate(body, request)
    except DocumentError as exc:
        if exc.status != 422:
            raise
        code = "INVALID_REQUEST" if issues else exc.code
        if isinstance(body, dict) and "requestMetadata" in body:
            issues.extend(application_diagnostics(body))
        elif isinstance(body, dict) and "metadata" in body:
            issues.extend(kfs_row_diagnostics(body))
        if not issues:
            raise
        issues.extend(exc.details)
        raise DocumentError(code, issues[0], errors=issues) from None
    if issues:
        raise DocumentError("INVALID_REQUEST", issues[0], errors=issues)
    return result


def validate(body, request):
    """Normalize the document envelope and validate it against the selected request model."""
    metadata = body.get("metadata") if isinstance(body, dict) else None
    selector = metadata.get("documentType") if isinstance(metadata, dict) else None
    annexure_kind = ANNEXURE_SELECTORS.get(selector) if isinstance(selector, str) else None
    query_languages = request.query_params.getlist("language")
    if annexure_kind:
        result = annexure(body, query_languages, request.state.trace_id,
                          document_languages(annexure_kind), annexure_kind)
        request.state.correlation = result.requestId
        validate_issuance(result)
        return result
    # A single-value lookup would silently discard earlier language choices.
    if len({value.strip().lower() for value in query_languages}) > 1:
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE",
            ErrorDetail(
                "Multiple conflicting languages supplied. Please specify only one language.",
                "UNSUPPORTED_LANGUAGE",
                "language",
            ),
        )
    salesforce_kfs = isinstance(body, dict) and "metadata" in body
    envelope = "metadata" if salesforce_kfs else None
    if isinstance(body, dict) and "requestMetadata" in body:
        envelope = "requestMetadata"
    query_language = query_languages[0] if query_languages else None
    body = normalize(body, query_language, request.state.trace_id)
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise DocumentError("INVALID_REQUEST", "Expected an object with a data object.")
    correlation = body.get("requestId")
    if isinstance(correlation, str) and re.fullmatch(
        r"[a-zA-Z0-9_.-]{1,100}", correlation
    ):
        request.state.correlation = correlation
    kind = body.get("formType", "TW_APPLICATION_FORM")
    if not isinstance(kind, str) or kind.upper() not in TYPES or kind.upper() in ANNEXURES:
        raise DocumentError("UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type.")
    body["formType"] = kind.upper()
    lang = body.get("language")
    if not isinstance(lang, str) or lang.strip().lower() not in document_languages(body["formType"]):
        raise DocumentError("UNSUPPORTED_LANGUAGE", "Unsupported language.")
    if len(body["data"]) > MAX_DATA_KEYS or len(body) > 16:
        raise DocumentError("REQUEST_TOO_LARGE", "Too many request fields.", 413)
    if any(
        len(k) > 128
        or isinstance(v, str)
        and len(v)
        > (
            MAX_REQUEST_BYTES
            if k in ("applicant_photo", "co_applicant_photo")
            and body["formType"] == "TW_APPLICATION_FORM"
            else 4096
        )
        for k, v in body["data"].items()
    ):
        raise DocumentError("REQUEST_TOO_LARGE", "Field exceeds size limit.", 413)
    if any(
        isinstance(v, Decimal) and abs(v.adjusted()) > 32 for v in body["data"].values()
    ):
        raise DocumentError("INVALID_REQUEST", "Invalid decimal magnitude.")
    if (
        isinstance(body.get("repaymentSchedule"), list)
        and len(body["repaymentSchedule"]) > MAX_KFS_ROWS
    ):
        raise DocumentError("INVALID_REPAYMENT_SCHEDULE", "Too many instalments.")
    issues = []
    for key in ("requestId", "recordId"):
        value = body.get(key)
        if value is not None and (
            not isinstance(value, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value)
        ):
            issues.append(f"{key} must be a valid identifier.")
    try:
        model = KfsRequest if body["formType"] == "TW_KFS" else GeneratePdfRequest
        if salesforce_kfs:
            model = SalesforceKfsRequest
        result = model.model_validate(body)
    except ValidationError as exc:
        code = "INVALID_REQUEST"
        errors = exc.errors(include_input=True, include_context=False, include_url=False)
        error = errors[0]
        if body["formType"] == "TW_KFS":
            loc = error["loc"]
            if not loc or loc[0] in ("number_of_installments", "repaymentSchedule"):
                code = "INVALID_REPAYMENT_SCHEDULE"
            elif loc[0] == "data":
                code = (
                    "REQUIRED_FIELD_MISSING"
                    if error["type"] == "missing"
                    else "INVALID_FINANCIAL_DATA"
                )
        issues.extend(validation_message(item, model, envelope) for item in errors)
        raise DocumentError(code, issues[0], errors=issues) from None
    if issues:
        raise DocumentError("INVALID_REQUEST", issues[0], errors=issues)
    return result
