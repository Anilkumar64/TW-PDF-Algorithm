from datetime import datetime


from adapters.salesforce_common import blank, invalid, get, scalar, fields, joined, items, json_type

APPLICATION = {
    "case_id": "application.caseId",
    "contract_number": "application.contractNumber",
    "rc_number": "application.rcNumber",
    "loan_purpose_other": "application.otherLoanPurpose",
    "salutation": "applicant.salutation",
    "date_of_birth": "applicant.dateOfBirth",
    "gender": "applicant.gender",
    "marital_status": "applicant.maritalStatus",
    "mothers_maiden_name": "applicant.mothersMaidenName",
    "mobile_number": "applicant.mobileNumber",
    "email": "applicant.emailAddress",
    "ckyc_number": "applicant.identityDetails.ckycNumber",
    "id_expiry_date": "applicant.identityDetails.alternateIdExpiryDate",
    "current_landmark": "residentialAddress.landmark",
    "years_at_current_address": "residentialAddress.yearsAtAddress",
    "months_at_current_address": "residentialAddress.monthsAtAddress",
    "years_in_current_city": "residentialAddress.yearsInCurrentCity",
    "months_in_current_city": "residentialAddress.monthsInCurrentCity",
    "permanent_landmark": "permanentAddress.landmark",
    "accommodation_type": "permanentAddress.ownershipType",
    "employment_type": "employmentDetails.employmentType",
    "company_name": "employmentDetails.companyOrFirmName",
    "designation": "employmentDetails.designation",
    "department": "employmentDetails.department",
    "current_business_stability": "employmentDetails.currentBusinessStabilityYears",
    "total_business_stability": "employmentDetails.totalBusinessStabilityYears",
    "monthly_income": "employmentDetails.monthlyIncome",
    "gross_yearly_income": "employmentDetails.grossYearlyIncome",
    "office_dealer_name": "dealerDetails.dealerName",
    "dealer_code": "dealerDetails.dealerCode",
    "branch_code": "dealerDetails.branchCode",
    "cre_code": "dealerDetails.creCode",
    "loan_amount": "schemeDetails.loanAmount",
    "ltv_percent": "schemeDetails.ltvPercentage",
    "tenure_months": "schemeDetails.tenureMonths",
    "irr_percent": "schemeDetails.irrPercentagePerAnnum",
    "roi_percent": "schemeDetails.roiPercentagePerAnnum",
    "emi_amount": "schemeDetails.emiAmount",
    "processing_fee_percent": "schemeDetails.processingFeePercentage",
    "documentation_charges": "schemeDetails.documentationCharges",
    "pdd_charges": "schemeDetails.postDisbursalDocumentCharges",
    "stamp_charges": "schemeDetails.stampDuty",
    "dsa_subvention": "schemeDetails.dsaSubvention",
    "dealer_subvention": "schemeDetails.dealerSubvention",
}
ADDRESS = (
    "addressLine1 addressLine2 addressLine3 locality city state postalCode country"
)


def application_person(body):
    """Map the office address, income source and disability answer to application fields."""
    values = fields(
        body,
        {
            "other_income_source": "employmentDetails.otherIncomeSource",
            "person_with_disability": "applicant.disabilityDetails.personWithDisability",
        },
    )
    values["office_address"] = joined(
        get(body, "employmentDetails.officeAddress"), ADDRESS, ", "
    )
    income = scalar(body, "employmentDetails.sourceOfIncome")
    if income:
        if not isinstance(income, str):
            invalid("Expected text for source of income.")
        income = income.strip().lower()
        values["income_source"] = {
            "salaried": "salary",
            "self employed": "business",
        }.get(income, income)
        if values["income_source"] not in ("salary", "business", "investment", "other"):
            values["income_source"] = "other"
            values["other_income_source"] = income
    return values


def acceptance_date(section):
    """Format the acceptance date only when the signer explicitly accepted."""
    if not section or get(section, "accepted") is not True:
        return None
    timestamp = scalar(section, "acceptedDateTime")
    if timestamp is None:
        return None
    try:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).strftime(
            "%d/%m/%Y"
        )
    except (TypeError, ValueError, AttributeError):
        invalid("Invalid digital acceptance timestamp.")


def application(body):
    """Combine applicant, co-applicant and loan sections into the flat form request."""
    data = fields(body, APPLICATION)
    person = get(body, "applicant")
    data["applicant_name"] = joined(person, "fullName", " ") or joined(
        person, "firstName middleName lastName", " "
    )
    if not data["applicant_name"]:
        invalid("Salesforce applicant name is required.")
    identity = get(person, "identityDetails")
    pan_available = scalar(identity, "panAvailable")
    if pan_available is not None and not isinstance(pan_available, bool):
        invalid(f"applicant.identityDetails.panAvailable must be a JSON boolean. Received {json_type(pan_available)}.")
    if pan_available is not False:
        data["pan_number"] = scalar(identity, "panNumber")
    data["id_proof_name_number"] = joined(identity, "alternateIdType alternateIdNumber", " ")
    data["current_address"] = joined(get(body, "residentialAddress"), ADDRESS, ", ")
    data["permanent_address"] = joined(get(body, "permanentAddress"), ADDRESS, ", ")
    if get(body, "permanentAddress.sameAsCurrentAddress") is True:
        data["permanent_address"] = data["permanent_address"] or data["current_address"]
        if blank(data.get("permanent_landmark")) and "current_landmark" in data:
            data["permanent_landmark"] = data["current_landmark"]
    for key, path in (
        ("product_type", "application.applicationType"),
        ("loan_purpose", "application.purposeOfLoan"),
    ):
        value = scalar(body, path)
        if value is not None:
            if not isinstance(value, str):
                invalid("Expected text for a Salesforce checkbox option.")
            value = " ".join(value.lower().replace("_", " ").split())
            data[key] = {"purchase of two wheeler": "two wheeler purchase"}.get(
                value, value
            )
    data.update(application_person(body))
    data["applicant_photo"] = scalar(body, "applicant.photo.data")
    data["sales_representative"] = scalar(body, "dealerDetails.salesRepresentativeName")
    supported_docs = {
        "PROOF_OF_ADDRESS",
        "PROOF_OF_IDENTITY",
        "SALARY_SLIPS",
        "BANK_STATEMENT",
        "INCOME_TAX_RETURN",
        "ENACH_OR_EMANDATE",
        "PDC",
        "RESIDENCE_OWNERSHIP_PROOF",
        "ADDITIONAL_DOCUMENT",
        "UDID",
    }
    seen_documents = set()
    for item in items(body, "documents", 30):
        kind = scalar(item, "documentType")
        if isinstance(kind, str) and kind.upper() in supported_docs:
            if kind.upper() in seen_documents:
                invalid("Duplicate application document type.")
            seen_documents.add(kind.upper())
            scalar(item, "submitted")
    # These declarations remain valid Salesforce inputs on the text-only checklist.
    for key in (
        "uidaiRegisteredMobileDeclaration",
        "referenceContactConsent",
        "privacyPolicyAccepted",
    ):
        scalar(body, "consents." + key)
    data.update(
        fields(
            body,
            {
                "webtop_id": "application.webtopId",
                "case_type": "application.caseType",
                "office_id_proof": "applicant.identityDetails.alternateIdType",
                "details_verified": "consents.applicationDetailsVerified",
                "irr_roi_understood": "consents.irrAndRoiDifferenceUnderstood",
                "ckyc_consent": "consents.ckycCommunicationConsent",
                "insurance_consent": "consents.insuranceCommunicationConsent",
                "marketing_consent": "consents.marketingCommunicationConsent",
                "sharing_consent": "consents.informationSharingConsent",
                "related_director": "relationshipDeclarations.relatedToDirector",
                "related_officer": "relationshipDeclarations.relatedToSeniorOfficer",
            },
        )
    )
    role = scalar(body, "applicant.applicantRole")
    if isinstance(role, str):
        data["office_case_for"] = {
            "primary": "applicant",
            "applicant": "applicant",
            "co-applicant": "co-applicant",
        }.get(role.lower())
    data["applicant_signature_date"] = acceptance_date(get(body, "digitalAcceptance"))
    if "hasCoApplicant" in body:
        invalid("Place hasCoApplicant inside requestMetadata.")
    metadata = get(body, "requestMetadata") or {}
    flag = scalar(body, "requestMetadata.hasCoApplicant")
    if "hasCoApplicant" in metadata and type(flag) is not bool:
        invalid(f"requestMetadata.hasCoApplicant must be a JSON boolean. Received {json_type(flag)}.")
    co = None if flag is False else get(body, "coApplicant")
    if flag is True and not co:
        invalid("Supply coApplicant details when hasCoApplicant is true.")
    if not co:
        accepted = scalar(body, "digitalAcceptance.accepted")
        if isinstance(accepted, bool):
            data["acceptance_status"] = "Yes" if accepted else "No"
        if accepted is True:
            data["acceptance_datetime"] = scalar(
                body, "digitalAcceptance.acceptedDateTime"
            )
            data["acceptance_ip"] = scalar(
                body, "digitalAcceptance.acceptanceIpAddress"
            )
    if co:
        if not isinstance(co, dict) or "coApplicant" in co:
            invalid("Expected one co-applicant.")
        co_data = application(co)["data"]
        for key in application_person(co).keys() | {
            "applicant_photo",
            "salutation",
            "date_of_birth",
            "gender",
            "marital_status",
            "pan_number",
            "mobile_number",
            "email",
            "mothers_maiden_name",
            "ckyc_number",
            "id_expiry_date",
            "current_landmark",
            "permanent_landmark",
            "years_at_current_address",
            "months_at_current_address",
            "years_in_current_city",
            "months_in_current_city",
            "accommodation_type",
            "employment_type",
            "company_name",
            "designation",
            "department",
            "current_business_stability",
            "total_business_stability",
            "monthly_income",
            "gross_yearly_income",
            "rc_number",
            "contract_number",
            "loan_purpose_other",
            "applicant_name",
            "id_proof_name_number",
            "current_address",
            "permanent_address",
            "loan_purpose",
            "applicant_signature_date",
        }:
            suffix = {
                "applicant_photo": "photo",
                "applicant_name": "name",
                "applicant_signature_date": "signature_date",
            }.get(key, key)
            if key in co_data and key not in (
                "case_id",
                "office_dealer_name",
                "dealer_code",
                "branch_code",
                "cre_code",
            ):
                data["co_applicant_" + suffix] = co_data[key]
    for person in items(
        get(body, "relationshipDeclarations") or {}, "relatedPersons", 1
    ):
        data["related_serial"] = 1
        data.update(
            fields(
                person,
                {
                    "related_name": "name",
                    "related_designation": "designation",
                    "related_relationship": "relationship",
                },
            )
        )
    seen = set()
    for index, ref in enumerate(items(body, "references", 2), 1):
        seq = ref.get("referenceSequence", index)
        if type(seq) is not int or seq not in (1, 2) or seq in seen:
            invalid("Invalid reference sequence.")
        seen.add(seq)
        values = fields(
            ref,
            {
                "city": "address.city",
                "state": "address.state",
                "pincode": "address.postalCode",
                "std_code": "stdCode",
                "mobile": "mobileNumber",
                "relationship": "relationshipWithApplicant",
            },
        )
        values["name"] = joined(ref, "firstName lastName", " ")
        values["address"] = joined(
            get(ref, "address"), "addressLine1 addressLine2 addressLine3 locality", ", "
        )
        data.update({f"reference_{seq}_{k}": v for k, v in values.items()})
    for asset in items(body, "assets", 1):
        data.update(
            fields(
                asset,
                {
                    "asset_manufacturer": "manufacturer",
                    "asset_vehicle_name": "vehicleName",
                    "asset_model_variant": "modelOrVariant",
                    "asset_quantity": "quantity",
                    "asset_cost": "vehicleCost",
                },
            )
        )
    return {
        **({"hasCoApplicant": flag} if flag is not None else {}),
        "requestId": scalar(body, "requestMetadata.requestId"),
        "recordId": scalar(body, "application.salesforceOpportunityId"),
        "data": {k: v for k, v in data.items() if v is not None},
    }
