from services.errors import DocumentError, ErrorDetail
from adapters.salesforce_common import scalar, invalid
from adapters.salesforce_application import application
from adapters.salesforce_kfs import kfs, clean_text as clean_text, to_date as to_date


_LANGUAGE_CODES = {
    "hi": "hindi", "as": "assamese", "bn": "bengali", "gu": "gujarati",
    "kn": "kannada", "ml": "malayalam", "mr": "marathi", "or": "odia",
    "ta": "tamil", "te": "telugu", "oriya": "odia",
}


def kfs_language(value):
    """Resolve regional Salesforce codes without substituting an unrelated language."""
    if not isinstance(value, str):
        raise DocumentError("UNSUPPORTED_LANGUAGE", "Expected a text KFS language.")
    value = value.strip().lower().replace("_", "-").removesuffix("-in")
    return _LANGUAGE_CODES.get(value, value)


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
    if is_kfs:
        alternate = scalar(body, "metadata.preferredLanguage")
        if alternate is not None:
            languages.append(alternate)
        languages = [kfs_language(v) for v in languages if not isinstance(v, str) or v.strip()]
    if (
        not languages
        or any(not isinstance(v, str) for v in languages)
        or len({v.strip().lower() for v in languages}) != 1
    ):
        raise DocumentError(
            "UNSUPPORTED_LANGUAGE",
            ErrorDetail("Supply one matching language in the query and request body.",
                        "UNSUPPORTED_LANGUAGE", "language"),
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
