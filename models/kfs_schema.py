"""KFS request shapes for the internal model and Salesforce display fields."""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
import re
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from models.schemas import RegionalLanguage

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")]
Rate = Annotated[
    Decimal, Field(max_digits=18, decimal_places=10, allow_inf_nan=False)
]


def calendar_date(value):
    """Parse supported date formats and reject impossible calendar days."""
    for pattern, fmt in (
        (r"[0-9]{2}/[0-9]{2}/[0-9]{4}", "%d/%m/%Y"),
        (r"[0-9]{4}-[0-9]{2}-[0-9]{2}", "%Y-%m-%d"),
        (r"[0-9]{2}-[0-9]{2}-[0-9]{4}", "%d-%m-%Y"),
    ):
        if re.fullmatch(pattern, value):
            return datetime.strptime(value, fmt).date()
    raise ValueError("invalid calendar date")


def money_input(value):
    """Convert a bounded, finite amount to Decimal without treating booleans as numbers."""
    if isinstance(value, bool):
        raise ValueError("invalid amount")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid amount") from None
    if not amount.is_finite() or abs(amount.adjusted()) > 32:
        raise ValueError("invalid decimal magnitude")
    return amount


def currency_input(value):
    """Round finite rupee amounts to paise before enforcing the printed amount limit."""
    amount = money_input(value)
    if amount.adjusted() > 15:
        raise ValueError("invalid decimal magnitude")
    rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded.adjusted() > 15:
        raise ValueError("invalid decimal magnitude")
    return rounded


Amount = Annotated[
    Decimal,
    Field(max_digits=18, decimal_places=2, allow_inf_nan=False),
    BeforeValidator(currency_input),
]


class RepaymentRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    installment_no: int = Field(strict=True, ge=1)
    date: str
    outstanding_principal: Amount
    principal: Amount
    interest: Amount
    total: Amount

    @field_validator("date")
    @classmethod
    def validate_date(cls, value):
        """Check the repayment date when Salesforce supplies one."""
        if value is not None:
            calendar_date(value)
        return value


class KfsData(BaseModel):
    model_config = ConfigDict(extra="allow", str_max_length=4096)
    borrower_name: str = Field(min_length=1)
    sanctioned_loan_amount: Amount
    date_of_kfs: str | None = None
    schedule_as_of_date: str | None = None
    commencement_of_repayment: str | None = None
    number_of_epis: int | None = None
    interest_rate: Rate | None = None
    annual_percentage_rate: Rate | None = None
    epi_amount: Amount | None = None
    processing_fee: Amount | None = None
    insurance_charges: Amount | None = None
    hdfc_life_insurance: Amount | None = None
    tata_aig_insurance: Amount | None = None
    valuation_fees: Amount | None = None
    stamp_duty: Amount | None = None
    pdd_charges: Amount | None = None
    documentation_charges: Amount | None = None
    cpp_charges: Amount | None = None
    broken_period_interest: Amount | None = None
    other_charges: Amount | None = None
    total_interest_amount: Amount | None = None
    total_fees_payable: Amount | None = None
    fees_payable_to_tcl: Amount | None = None
    fees_payable_to_third_party: Amount | None = None
    total_gst: Amount | None = None
    net_disbursed_amount: Amount | None = None
    total_amount_to_be_paid: Amount | None = None

    @model_validator(mode="before")
    @classmethod
    def check_disclosures(cls, data):
        """Normalize blank disclosures and reject nested or oversized values."""
        if not isinstance(data, dict):
            return data
        normalized = {}
        for key, value in data.items():
            if isinstance(value, str) and not value.strip():
                value = None
            if (
                isinstance(value, (dict, list))
                or isinstance(value, str)
                and len(value) > 4096
            ):
                raise ValueError("invalid scalar disclosure")
            normalized[key] = value
        return normalized


    @field_validator("*", mode="before")
    @classmethod
    def validate_disclosure(cls, value, info):
        """Apply the appropriate count, date or monetary check for each disclosure."""
        if value is None or info.field_name == "borrower_name":
            return value
        if info.field_name == "number_of_epis":
            if isinstance(value, bool):
                raise ValueError("invalid count")
        elif info.field_name in ("date_of_kfs", "schedule_as_of_date", "commencement_of_repayment"):
            if not isinstance(value, str):
                raise ValueError("invalid date")
            calendar_date(value)
        elif info.field_name in ("interest_rate", "annual_percentage_rate"):
            return money_input(value)
        return value


class KfsEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requestId: Identifier
    sourceSystem: str | None = Field("SALESFORCE", max_length=64)
    formType: Literal["TW_KFS"] = "TW_KFS"
    language: RegionalLanguage

    @field_validator("language", mode="before")
    @classmethod
    def lower_language(cls, value):
        """Normalize the KFS language before matching it to a template."""
        return value.strip().lower() if isinstance(value, str) else value


class KfsRequest(KfsEnvelope):
    recordId: Identifier
    data: KfsData
    number_of_installments: int = Field(strict=True)
    repaymentSchedule: list[RepaymentRow] = Field(min_length=1)

    @model_validator(mode="after")
    def check_schedule_structure(self):
        """Enforce row capacity and sequential numbering independently of the declared EPI count."""
        from settings import MAX_KFS_ROWS

        # Declared counts are disclosures. Only actual rows consume table capacity.
        if len(self.repaymentSchedule) > MAX_KFS_ROWS:
            raise ValueError("invalid schedule length")
        for seq, row in enumerate(self.repaymentSchedule, 1):
            if row.installment_no != seq:
                raise ValueError("invalid schedule order")
        return self


class SalesforceRepaymentRow(BaseModel):
    """Mapped display cells, including the instalment label supplied by Salesforce."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_max_length=4096)
    installment_no: str | None
    date: str | None
    outstanding_principal: str | None
    principal: str | None
    interest: str | None
    total: str | None


class SalesforceKfsRequest(KfsEnvelope):
    recordId: Identifier | None
    data: dict[str, str | None]
    repaymentSchedule: list[SalesforceRepaymentRow]
    # Generated by the Salesforce adapter. These are never read from raw request keys.
    supplement: list[tuple[str, str]] = Field(default_factory=list, max_length=100, exclude=True)
    warnings: list[str] = Field(default_factory=list, exclude=True)
