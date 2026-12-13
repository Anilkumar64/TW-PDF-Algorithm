from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorDetail:
    message: str
    code: str
    field: str | None = None
    line: int | None = None
    column: int | None = None


class DocumentError(Exception):
    """Only fixed messages and trusted resource/field identifiers belong here."""

    def __init__(self, code, message, status=422, *, errors=None):
        """Deduplicate diagnostics by message and prefer details that identify the affected field.
        """
        details = {}
        for item in errors or [message]:
            detail = item if isinstance(item, ErrorDetail) else ErrorDetail(item, code)
            if detail.message not in details or details[detail.message].field is None:
                details[detail.message] = detail
        self.details = list(details.values())
        self.errors = list(details)
        super().__init__(message.message if isinstance(message, ErrorDetail) else message)
        self.code = code
        self.status = status


@dataclass(frozen=True, kw_only=True)
class OverflowDetail(ErrorDetail):
    page: int
    language: str


def field_overflow(field, page, language):
    """Describe a value that cannot fit its cell without exposing the value itself."""
    message = f"Value does not fit field {field} on page {page} ({language.title()})."
    return DocumentError("FIELD_OVERFLOW", OverflowDetail(message, "FIELD_OVERFLOW", field,
                                                          page=page, language=language))
