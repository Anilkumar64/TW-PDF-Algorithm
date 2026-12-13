from services.errors import DocumentError
from adapters.salesforce_common import scalar, invalid
from adapters.salesforce_application import application
from adapters.salesforce_kfs import kfs, clean_text as clean_text, to_date as to_date


def normalize(body, query_language, trace_id):
    """Pass through flat requests or dispatch an unambiguous Salesforce envelope by type and
    language.
    """
    if not isinstance(body, dict):
        return body
    markers = body.keys() & {"metadata", "requestMetadata"}
    if not markers:
        return body
    if len(markers) != 1 or "data" in body or "formType" in body:
        invalid("Ambiguous Salesforce and flat document envelopes.")
    section = next(iter(markers))
    is_kfs = section == "metadata"
    expected = "TWO_WHEELER_LOAN_KFS" if is_kfs else "DIGITAL_APPLICATION_FORM"
    if scalar(body, section + (".documentType" if is_kfs else ".formType")) != expected:
        raise DocumentError(
            "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported Salesforce document type."
        )
    languages = [
        v
        for v in (
            query_language,
            body.get("language"),
            scalar(body, section + ".language"),
            scalar(body, "metadata.PreferredLanguage") if is_kfs else None,
        )
        if v is not None
    ]
    if (
        not languages
        or any(not isinstance(v, str) for v in languages)
        or len({v.strip().lower() for v in languages}) != 1
    ):
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE", "Supply one requested PDF language."
        )
    result = (
        kfs(body, trace_id, languages[0].strip().lower())
        if is_kfs
        else application(body)
    )
    return {
        **result,
        "language": languages[0],
        "sourceSystem": scalar(body, section + ".sourceSystem"),
        "formType": "TW_KFS" if is_kfs else "TW_APPLICATION_FORM",
    }
