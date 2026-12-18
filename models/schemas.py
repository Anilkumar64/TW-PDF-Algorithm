"""Request / response contracts shared by Postman, Salesforce Apex and the FastAPI app."""

from decimal import Decimal
from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, StrictBool, field_validator

from services.errors import ErrorDetail, OverflowDetail

RegionalLanguage = Literal[
    "hindi",
    "assamese",
    "bengali",
    "gujarati",
    "kannada",
    "malayalam",
    "marathi",
    "odia",
    "tamil",
    "telugu",
]

Language = Union[Literal["english"], RegionalLanguage]

Scalar = Union[str, bool, int, Decimal, None]


class GeneratePdfRequest(BaseModel):
    hasCoApplicant: Optional[StrictBool] = None
    requestId: Optional[str] = Field(
        None,
        description="Caller correlation id (Salesforce sends Opportunity Id + timestamp)",
    )
    sourceSystem: Optional[str] = Field(
        "SALESFORCE", description="Who is calling - for logs only"
    )
    recordId: Optional[str] = Field(
        None, description="Salesforce Opportunity Id - for logs only"
    )
    formType: Literal["TW_APPLICATION_FORM"] = Field(
        "TW_APPLICATION_FORM",
        description="Which form family; lets you add KFS/Sanction later",
    )
    language: Language
    data: Dict[str, Scalar] = Field(
        ..., description="English key/value pairs; keys must exist in fields.json"
    )

    @field_validator("language", mode="before")
    @classmethod
    def lower_language(cls, v):
        """Normalize the application language before template selection."""
        return v.strip().lower() if isinstance(v, str) else v


class SignatureCoordinate(BaseModel, frozen=True):
    """One lender signing area in PDF points from the bottom-left of a one-based page."""

    pageNumber: int = Field(ge=1)
    lly: int
    llx: int
    urx: int
    ury: int


class AgreementResponse(BaseModel):
    """Both agreement routes return the document and exactly two lender signing areas."""

    base64Data: str
    coordinates: tuple[SignatureCoordinate, SignatureCoordinate]


class GeneratePdfBase64Response(BaseModel):
    status: Literal["SUCCESS"] = "SUCCESS"
    requestId: str
    language: str
    fileName: str
    mimeType: str = "application/pdf"
    pageCount: int
    sizeBytes: int
    processingMs: int
    unmappedFields: List[str] = Field(
        default_factory=list, description="Keys sent but not present in fields.json"
    )
    pdfBase64: str


class ErrorResponse(BaseModel):
    traceId: str
    status: Literal["ERROR"] = "ERROR"
    requestId: Optional[str] = None
    errorCode: str
    message: str
    errors: list[str] | None = None
    errorDetails: list[OverflowDetail | ErrorDetail] | None = None
