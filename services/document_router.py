import pymupdf
from adapters.salesforce_topup import AnnexureRequest
from services.topup_filler import fill_annexure
from models.kfs_schema import KfsEnvelope
from services.kfs_filler import fill_kfs
from services.pdf_filler import fill_pdf
from services.errors import DocumentError


def uses_applicant_only(req):
    """Prefer the explicit co-applicant flag and infer the variant only when it is absent."""
    if req.formType != "TW_APPLICATION_FORM":
        return False
    if req.hasCoApplicant is not None:
        return not req.hasCoApplicant
    return not any(
        key.startswith("co_applicant_") and value is not None and str(value).strip()
        for key, value in req.data.items()
    )


def route_and_generate(req, templates, applicant_only=None):
    """Dispatch a validated request to its application, KFS or annexure renderer."""
    try:
        if isinstance(req, AnnexureRequest):
            return fill_annexure(req, templates)
        if isinstance(req, KfsEnvelope):
            return fill_kfs(req, templates)
        if req.formType != "TW_APPLICATION_FORM":
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type."
            )
        if applicant_only is None:
            applicant_only = uses_applicant_only(req)
        data = req.data
        if req.hasCoApplicant is True:
            name = data.get("co_applicant_name")
            if not isinstance(name, str) or not name.strip():
                raise DocumentError("INVALID_REQUEST", "Supply the co-applicant name for a joint application.")
        elif req.hasCoApplicant is False:
            data = {key: value for key, value in data.items()
                    if not key.startswith("co_applicant_") and key != "office_co_applicant_name"}
        source, mapping = templates.resolve(req.formType, req.language, applicant_only)
        return fill_pdf(source, mapping, data)
    finally:
        # MuPDF's process-wide store retains fonts and display resources from
        # request-local documents. This runs on the single PDF thread.
        pymupdf.TOOLS.store_shrink(100)
