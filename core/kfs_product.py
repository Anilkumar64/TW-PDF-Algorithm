"""Shared Salesforce and rendering rules for the two-wheeler KFS."""

from typing import Literal

from pydantic import BaseModel, Field

from core.tw_paths import KFS_PRODUCT


class ProductTerms(BaseModel):
    currency: str
    frequency: str
    rate_type: str
    monthly_due_day: int = Field(strict=True, ge=1, le=31)


class Product(BaseModel):
    version: Literal[1]
    terms: ProductTerms
    fields: dict[str, str]
    repayment_fields: dict[str, str]
    additional_processing_fee_label: str


PRODUCT = Product.model_validate_json(KFS_PRODUCT.read_bytes())
