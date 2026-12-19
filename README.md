# Two-wheeler PDF service

Salesforce sends a loan application, Key Facts Statement (KFS), standard T&C annexure or Top-Up annexure as JSON. This Python service selects a regional PDF template, places the supplied values, verifies the result and returns the document in the same HTTP request. In production, the service commits a signed audit event before releasing the PDF.

The URL selects a PDF download or a Base64 JSON response for all four document types. Standard and Top-Up T&C select their language in metadata and include [lender signing coordinates](#agreement-response-for-esign) in both formats.

[Run locally](#run-locally) · [API contract](#api-contract) · [Trace a request](#trace-a-request) · [Change a field](#change-a-field) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting) · [Tests](#tests) · [Deployment](#deployment)

## Run locally

Use Linux, Python 3.12, Bash and curl 7.76 or newer. Run every command from the directory containing [server.py](server.py). In the full integration checkout, enter `python/` first. If you cloned the Python repository by itself, start at its root.

### 1. Install the runtime

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.txt
python -m pip check
```

If the project already has a Python 3.12 virtual environment, activate it and check `python -V` before installing. The Linux dependency lock targets the version in [.python-version](.python-version).

### 2. Start a private development server

Use a fresh shell with no production settings. This example ignores local dotenv files, generates a temporary API key, binds to loopback and disables audit persistence and mandatory approval receipts for this local run. Keep the same shell for the requests below.

```bash
export PYTHON_DOTENV_DISABLED=1 APP_ENV=development
export PDF_API_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export PDF_AUDIT_ENABLED=0 REQUIRE_TEMPLATE_APPROVAL=0
export HOST=127.0.0.1 PORT=8000 WEB_CONCURRENCY=1
unset HEALTH_PORT
BASE="http://$HOST:$PORT"
OUT=$(mktemp -d)
python server.py >"$OUT/server.log" 2>&1 &
PDF_SERVER_PID=$!
echo "Local output directory: $OUT"
```

Wait for startup, then check both routes. If the connection fails, read `tail -n 30 "$OUT/server.log"`.

```bash
curl -fsS "$BASE/health"
curl -fsS -H "X-API-Key: $PDF_API_KEY" "$BASE/ready" -o "$OUT/ready.json"
```

A healthy response looks like `{"status":"UP","reasons":[]}`. The saved `ready.json` lists the available templates and mappings. A browser visit to `/` returns 404 because the service has no home page.

### 3. Generate KFS and both application variants

This Bash function sends the exact fixture file as the POST body. Its arguments are the fixture name, route, language and local output filename.

```bash
generate() {
  curl --fail-with-body --silent --show-error \
    -H "X-API-Key: $PDF_API_KEY" -H 'Content-Type: application/json' \
    --data-binary "@tests/fixtures/$1.json" \
    "$BASE/$2?language=$3" -o "$OUT/$4"
}
generate kfs generate-pdf telugu kfs.pdf
generate tw-digital-application generate-pdf hindi applicant.pdf
generate application-full generate-pdf-base64 hindi joint.json
```

On HTTP errors, curl prints an error and saves the JSON response at the requested path. Check that each call succeeded before opening a file. Decode the joint application and open all three PDFs with PyMuPDF to check page counts.

```bash
python - "$OUT" <<'PY'
import base64
import json
import sys
from pathlib import Path
import pymupdf

folder = Path(sys.argv[1])
result = json.loads((folder / "joint.json").read_bytes())
assert result["status"] == "SUCCESS", result.get("errorCode")
pdf = base64.b64decode(result["pdfBase64"], validate=True)
assert len(pdf) == result["sizeBytes"]
(folder / "joint.pdf").write_bytes(pdf)
for name in ("kfs.pdf", "applicant.pdf", "joint.pdf"):
    with pymupdf.open(folder / name) as doc:
        print(name, doc.page_count, "pages")
        if name == "joint.pdf":
            assert doc.page_count == result["pageCount"]
PY
```

These fixtures produced 6, 4 and 4 pages respectively in a local run. KFS page count can change with the repayment schedule. Stop the server when finished. The files remain in `$OUT`.

```bash
kill "$PDF_SERVER_PID"
wait "$PDF_SERVER_PID"
unset PDF_API_KEY
```

## API contract

| Method and path | Authentication | Response |
|---|---|---|
| `GET /health` | Public | Cached dependency status and reasons. HTTP 200 for UP, 503 for DOWN. |
| `GET /ready` | `X-API-Key` | Status plus release, audit flag, document availability and resource details. |
| `POST /generate-pdf` | `X-API-Key` | PDF bytes with an attachment filename. Agreements also include the `X-Signature-Coordinates-Base64` response header. |
| `POST /generate-pdf-base64` | `X-API-Key` | Agreements return eSign JSON and the same `X-Signature-Coordinates-Base64` response header. KFS and applications return JSON with `pdfBase64` and document metadata. |

For Salesforce or Postman, send `Content-Type: application/json` and the service key in `X-API-Key`. Use **Body → raw → JSON** in Postman and paste a complete fixture. KFS and Digital Application forms can use `?language=hindi`.

### Agreement response for eSign

For standard and Top-Up T&C, both routes return `X-Signature-Coordinates-Base64` on success. In Postman, open the response **Headers** tab. Decode the header once as standard Base64 and parse the UTF-8 JSON array of two rectangles. The JSON route also includes the same array in the body under `coordinates`.

**PDF download.** `POST /generate-pdf` returns the original PDF bytes as `application/pdf`. In Postman, open the response **Body** to view the PDF. This Python example reads the PDF and signing areas.

```python
import base64
import json

response.raise_for_status()
pdf = response.content
header = response.headers["X-Signature-Coordinates-Base64"]
coordinates = json.loads(base64.b64decode(header, validate=True))
```

**JSON download.** Clients expecting an agreement JSON body should use `POST /generate-pdf-base64` with the same request payload. Both direct and nested fee requests return these two keys. This Telugu Top-Up example abbreviates the PDF.

```json
{
  "base64Data": "JVBERi0x...",
  "coordinates": [
    {"pageNumber": 9, "lly": 119, "llx": 320, "urx": 532, "ury": 197},
    {"pageNumber": 12, "lly": 492, "llx": 305, "urx": 554, "ury": 570}
  ]
}
```

Decode `base64Data` once. Pass the unmodified PDF and its own two rectangles to the signing system. Pages start at 1. Coordinates are integer PDF points (72 per inch), measured from the bottom-left with Y increasing upwards. The lower-left corner is `(llx, lly)` and the upper-right is `(urx, ury)`.

The first area precedes Part A and the second precedes Part B. Both target the blank right-hand lender cell between the printed labels. The [locator](services/lender_signatures.py) measures the verified template, allows six points of padding and rounds inward. Output validation checks that both targets remain clear. The caller applies the lender eSign. Borrower and co-borrower image fields are separate. On error, handle the HTTP error response before attempting to decode or sign.

### Choose a document

| Output | Salesforce selector | Complete request body |
|---|---|---|
| Standard T&C | `metadata.documentType = "two_wheller_annexure"` | [Direct fee fields](#send-a-standard-tc-annexure) |
| Standard T&C with nested fees | `metadata.documentType = "TWO_WHEELER_LOAN__ANNEXURE"` | [Standard T&C example](tests/fixtures/terms.json) |
| Top-Up T&C | `metadata.documentType = "TWO_WHEELER_TOPUP_ANNEXURE"` | [Direct fee fields](#send-a-top-up-annexure) |
| Top-Up T&C with nested fees | `metadata.documentType = "TWO_WHEELER_TOPUP_LOAN_Annexure"` | [Top-Up example](tests/fixtures/topup-english-charges.json) |
| KFS | `metadata.documentType = "TWO_WHEELER_LOAN_KFS"` | [kfs.json](tests/fixtures/kfs.json) |
| Applicant only | `requestMetadata.formType = "DIGITAL_APPLICATION_FORM"` and `requestMetadata.hasCoApplicant = false` | [tw-digital-application.json](tests/fixtures/tw-digital-application.json) |
| Applicant and one co-applicant | Same form type, `requestMetadata.hasCoApplicant = true` and populated `coApplicant` | [application-full.json](tests/fixtures/application-full.json) uses automatic selection |

**Send an explicit JSON boolean for new application requests.** With `true`, supply the co-applicant details and name under `coApplicant.applicant`. With `false`, the service ignores the co-applicant section. If the flag is absent, the router checks the mapped co-applicant values. This is why the joint example works without a flag. A top-level `hasCoApplicant`, `null` or the string `"false"` is invalid in a Salesforce application.

Salesforce application and KFS addresses accept integer or text PIN codes. Send text to preserve leading zeros. For application checkboxes, surrounding spaces and extra spaces between words are ignored. For example, `" PURCHASE_OF_TWO_WHEELER "` marks the two-wheeler purchase option.

### How Salesforce amounts reach the PDFs

Salesforce currency fields in KFS and both agreements accept plain numbers and strings with Indian or Western grouping, including `"79,000.00"`, `"1,23,456.78"` and `"123,456.78"`. A malformed grouping like `"12,34"` stays literal in KFS. An agreement currency field still requires a numeric amount.

For KFS, standard T&C and Top-Up, currency is rounded to the nearest paise, with half-paise ties rounded away from zero. For example, `790.677966101694915254237288135593` prints as `790.68` and `-1.005` prints as `-1.01`. Percentage rates retain their separate precision rules. Repayment amounts and totals come from the request.

When two values target the same cell, the primary field wins even when it is zero. JSON key order does not matter. These are the primary and fallback keys in the Salesforce KFS and older nested agreement formats.

| Document and cell | Primary field | Fallback |
|---|---|---|
| KFS sanctioned amount | `loanDetails.loanAmount` | `applicationDetails.approvedLoanAmount` |
| KFS APR | `loanDetails.annualPercentageRate` | `aprCalculation.annualPercentageRate` |
| KFS broken-period interest | `loanDetails.brokenPeriodInterest` | `feeAndCharges.bpiCharges` |
| KFS net disbursement | `loanDetails.netDisbursementAmount` | `feeAndCharges.netDisbursementAmount` |
| KFS Webtop ID | `metadata.webtopId` | `applicationDetails.webtopId` |
| Nested agreements, APR | `aprCalculation.annualPercentageRate` | `aprCalculation.calculatedAPR` |
| Nested agreements, broken-period interest | `feeAndCharges.bpiCharges` | `loanDetails.brokenPeriodInterest` |
| Nested agreements, Webtop ID | `metadata.webtopId` | `applicationDetails.webtopId` |

Standard T&C uses the fallback when the primary key is omitted. Explicit nulls keep the standard agreement's `NA` behavior. KFS and Top-Up also allow the fallback when the primary amount is null. KFS prints only the GST supplied in `feeAndCharges.feeChargesGST`. Missing or null GST prints `NA`, and zero prints `0.00`.

For a fee with separate gross and net amounts, send `amountExcludingGST` to populate the pre-tax cell. If Salesforce sends only `grossAmount`, KFS and nested Top-Up accept the request and print `NA` for the missing net amount. This also applies when gross is zero. Send an explicit net zero to print `0.00`. On standard T&C, omitting the net field preserves the original cell, while an explicit null prints `NA`. Python never subtracts tax from the gross amount to fill these cells.

### Salesforce TW KFS recovery rules

Both PDF routes use the same field map for the `TWO_WHEELER_LOAN_KFS` Salesforce envelope. Salesforce owns the figures, totals, instalment labels and row order. Python formats each mapped cell independently. It never calculates an EMI, compares totals, derives a payment count or checks a loan against product terms. The flat internal KFS model retains its original input contract.

| Input | What the PDF shows |
|---|---|
| Webtop ID | Use metadata first, preserving leading zeros. |
| Amounts | Display ordinary decimal amounts with Indian digit grouping and two decimal places. Other printable text stays as supplied. |
| Missing or blank primary amount | Use the configured fallback when available. A missing sanctioned amount in both sources prints `NA`. Nonblank primary text takes priority over an alternate number. |
| Empty `repaymentSchedule` object or empty instalments | Print one row of `NA` cells. The schedule object is required. A supplied list must contain objects. Missing dates and monetary cells print `NA`. |
| Instalment numbers and count | Print the supplied labels and count, including duplicates and gaps. Missing values print `NA`. The unmapped schedule summary fields `totalPrincipal`, `totalInterest` and `totalRepayment` are ignored. |
| Dates | Format recognized dates for display as `DD/MM/YYYY`. Other printable text, including an unrecognized calendar date such as `2026-02-29`, keeps its original spelling after trimming. |
| Additional APR, new itemized fees or multiple co-borrowers | Use numbered notes after the schedule. The first co-borrower stays in the original grid. Additional fees show supplied gross, excluding-GST and amount fields separately. Use a printable source key and an optional display label. |
| Long borrower or co-borrower names, constitutions and addresses | Use a numbered reference when a field cannot fit. Continuation headings are in English in every edition. The adapter accepts up to 100 additional entries. Each note value is limited to 4,096 characters and all notes together to 12 pages. |
| Wide repayment amounts | Reduce the font in the affected cell down to 6 pt if necessary. Unprintable text, cells that still overflow and documents exceeding the size limit fail without a partial PDF. |

**Template scope.** The TW masters already print INR, fixed interest, monthly repayment and due day 4. These are static labels. Sending different product terms leaves that printed text unchanged. Salesforce must select a suitable template upstream.

On success, the optional `X-KFS-Warnings` response header describes missing cells, fallback sources and continuation pages. Signed audit events record the same codes in `kfs_warnings`. A successful render can include incomplete or inconsistent Salesforce data.

### Send a standard T&C annexure

For the same [direct-fee payload](adapters/topup_annexure.py), change only `metadata.documentType`. Use `two_wheller_annexure` for the standard `TW-Terms&Conditions` templates and `TWO_WHEELER_TOPUP_ANNEXURE` for the Top-Up templates. The standard route also accepts `TWO_WHEELER_ANNEXURE` and `TWO_WHELLER_ANNEXURE`. Both requests use `metadata.preferredLanguage`, `borrowerDetails.applicantName` and the optional `loanDetails.sanctionedLoanAmount`. The standard agreement preserves its rules for omitted fields, explicit nulls and optional signatures.

#### Standard T&C with nested fees

POST the [standard request](tests/fixtures/terms.json) to `/generate-pdf` or `/generate-pdf-base64` with `X-API-Key` and `Content-Type: application/json`. Use the double underscore in `TWO_WHEELER_LOAN__ANNEXURE`. Set `metadata.PreferredLanguage` to one of the ten regional languages and `metadata.currency` to `INR`. Check `documentTypes.TW_TERMS.availability` on `/ready`.

**Borrower and loan amount.** Standard T&C with nested fees prefers `borrowerDetails.name`. Top-Up with nested fees prefers `borrowerDetails.applicantName`. Both accept the other spelling if the primary name is absent or blank. A borrower name is required. In the nested formats the sanctioned amount is `loanDetails.loanAmount`. An explicit null prints `NA`. If the amount is omitted, standard T&C leaves the cell unchanged and Top-Up prints `NA`. Neither substitutes the requested loan amount. Invalid numeric input still returns HTTP 422.

For each optional mapped leaf, an explicit JSON null prints `NA`. Omitted fields retain the template, including existing placeholders, unless an alternate source is provided. An absent or null parent has no supplied child fields. Set individual child values to null to print `NA`. Loan tenure supplies the monthly EPI count. Use the net-of-GST fee fields. Arbitration and jurisdiction are independent city choices. Eight cells have no source and keep the original template.

Every standard T&C page prints the consent details next to their labels. The footer reads `customerAcceptance.customerName` and `customerAcceptance.consentIpAddress`. If either key is omitted, the corresponding fallback is `borrowerDetails.name` or `customerAcceptance.ipAddress`. Only a valid `customerAcceptance.consentDateTime` adds “Available From Customer” and the date in IST (`DD-MM-YYYY HH:MM:SS`). An e-sign timestamp alone can fill the body timestamp but never confirms OTP consent.

Optional extensions need confirmation from the document owner before rollout.

- `customerAcceptance.borrowerSignatureBase64` and `coBorrowerSignatureBase64` take raw Base64 PNG or JPEG images. A name or consent flag alone never produces a signature. The service places supplied images without verifying the signer's identity.
- `collaborativeLendingDetails` accepts `originatingREWithFundingProportion`, `partnerREWithFundingProportion` and `blendedInterestRate`.
- Bengali, Gujarati, Marathi and Odia support `feeAndCharges.additionalFeeRow` with `serialNumber`, `label`, `lenderFrequency`, `lenderAmountExcludingGST`, `thirdPartyFrequency` and `thirdPartyAmountExcludingGST`.
- The other six editions support `feeAndCharges.additionalContingentCharge1` and `additionalContingentCharge2` with `serialNumber`, `label` and `disclosure`. If an edition lacks a row, an empty object or an object containing only nulls and blank strings is ignored. Any supplied content in that row, including zero, returns HTTP 422.

### Send a Top-Up annexure

POST to `/generate-pdf` or `/generate-pdf-base64` without a language query parameter. Set `metadata.PreferredLanguage` to one of the ten regional languages below. The server accepts `preferredLanguage` as an alias, trims whitespace and ignores case in the value. Missing, unsupported or conflicting languages return HTTP 422. The Salesforce document type selects the annexure even when `documentName` is “Key Facts Statement”.

#### Direct fees — `TWO_WHEELER_TOPUP_ANNEXURE`

Use `metadata.preferredLanguage`. Both direct agreements prefer `borrowerDetails.applicantName` and fall back to `borrowerDetails.name` when absent or blank. The optional `loanDetails.sanctionedLoanAmount` follows the same missing and null rules as the nested formats. The currency defaults to INR when omitted. The [direct-fee adapter](adapters/topup_annexure.py) shares the source paths across the ten regional layouts for each agreement.

- Supply `executionDetails`, `borrowerDetails.address`, `coBorrowerDetails` and `assetDetails`. Empty co-borrower cells print `NA`. The vehicle cell combines manufacturer, model and variant.
- The proposal cell prints `loanDetails.loanProposalAccountNumber`. Supply `loanTerm`, `numberOfEPIs`, `epiAmount` and `annualInterestRate` separately. For example, `26.00 % p.a` prints as `26.00` in the annual percentage cell. APR comes from `aprDetails.annualPercentageRate`.
- `feesAndCharges` contains amounts for display in INR. The service formats amounts to two decimals without calculating GST or summing premiums. `anyOtherCharges` uses the lender amount in row 8(iv). Both direct agreements print `feesAndCharges.valuationFees` beside the caption in row 8(iii). The lender and third-party columns retain the template text because the payload does not identify a recipient. An omitted valuation leaves the row unchanged. An explicit null prints `NA` beside the caption.
- `eSignDetails.ipAddress` and `dateTimeStamp` populate the body. Only `customerConsent.customerName`, `consentDate` and `customerIP` populate the repeated consent footer. Times in `DD-MM-YYYY HH:MM:SS` are interpreted as IST. ISO timestamps with offsets are converted to IST.

#### Nested fees — `TWO_WHEELER_TOPUP_LOAN_Annexure`

Include `metadata.currency = "INR"` in this format.

```bash
curl --fail-with-body --silent --show-error \
  -H "X-API-Key: $PDF_API_KEY" -H 'Content-Type: application/json' \
  --data-binary @tests/fixtures/topup-english-charges.json \
  "$BASE/generate-pdf-base64" -o "$OUT/topup.json"
python - "$OUT/topup.json" <<'PY'
import base64, json, pathlib, sys

path = pathlib.Path(sys.argv[1])
result = json.loads(path.read_bytes())
path.with_suffix(".pdf").write_bytes(base64.b64decode(result["base64Data"], validate=True))
print(result["coordinates"])
PY
```

Check `documentTypes.TW_TOP_UP.availability` on `/ready`. This nested format uses 44 body placements including the two city marks. The direct format adds the valuation field. Missing optional body values print as `NA`. Execution place, vehicle registration and post-disbursal charges have no source in the supplied contract. The optional `feeAndCharges.otherCharges` and `otherPenalCharges` fields supply the two additional disclosure rows. Confirm these extensions and the additional processing fee placement with the document owner before release. The lender fee uses `additionalProcessingFee.amountExcludingGST`. With only a gross amount, the row keeps the fee label and prints `NA` for both the frequency and net fee.

The `consent_footer` mapping repeats on every Top-Up page. It uses `customerAcceptance.customerName`, falling back to `borrowerDetails.applicantName` when the customer name key is omitted. The IP comes from `customerAcceptance.ipAddress`. A valid `customerAcceptance.consentDateTimeIST` adds “Available From Customer” and prints the time in IST as `DD-MM-YYYY HH:MM:SS`. An e-sign timestamp alone only fills the separate body timestamp. Omitted footer values stay blank when no fallback exists. Explicit nulls print as `NA`.

### Choose a language

The current templates cover **Assamese, Bengali, Gujarati, Hindi, Kannada, Malayalam, Marathi, Odia, Tamil and Telugu**. Standard T&C, Top-Up T&C and KFS accept only these ten. For both T&C types send `metadata.PreferredLanguage`, for example `"odia"`. An English request on either PDF endpoint returns HTTP 422 with `errorCode: "UNSUPPORTED_LANGUAGE"` and no PDF. For KFS and Digital Application forms, use a query such as `?language=odia`. The application model recognizes English, but this checkout has no English application template.

For KFS and Digital Application requests, the adapter also reads top-level `language` and the envelope's `language`. Salesforce KFS also reads `metadata.PreferredLanguage` and `metadata.preferredLanguage`, ignores blank choices and accepts regional codes such as `hi`, `hi-IN` or `hi_IN` for Hindi. All language choices must resolve to one supported edition. Omit unused language keys. Check `documentTypes.TW_KFS.availability` in `/ready` for KFS. Under `TW_APPLICATION_FORM`, use `availability` for joint forms and `applicantOnlyAvailability` for individual forms.

For KFS and Digital Application forms, the API also accepts a flat internal request with `formType`, `language` and `data` in the body. The query-language adapter applies to Salesforce envelopes. Keep the two formats separate.

### Read the result

- Both successful routes include `X-PDF-SHA256` over the decoded PDF, `X-Trace-Id`, `X-Template-SHA256` and `X-Mapping-SHA256`. Save the trace ID to investigate an individual attempt. The hashes identify the PDF master and field map used.
- For KFS and applications, the Base64 route returns `status`, `requestId`, `language`, `fileName`, `mimeType`, `pageCount`, `processingMs`, `sizeBytes`, `unmappedFields` and `pdfBase64`. Size refers to decoded bytes. Unmapped fields concern normalized keys, so an empty list cannot prove every raw Salesforce field was printed.
- Filenames use a safe application case ID when available, then the record ID or request ID. KFS uses the record ID or request ID. Examples include `TW-621001_Application_Joint_Hindi.pdf` and `TEST-KFS-1_KFS_Telugu.pdf`. Use the returned filename instead of rebuilding it from the request ID.
- An optional `X-Request-Id` header accepts 1–100 letters, digits, dots, underscores or hyphens. It supplies audit correlation. Each attempt gets a new trace. CloudWatch leaves retry deduplication to the upstream system. The optional Lambda S3 mode also requires a stable UUID v4 in `Idempotency-Key` for both POST routes. A used key returns 409. Reconcile before retrying.

## Trace a request

Start in [main.py](main.py) for the routes and [api/generation.py](api/generation.py) for the sequence shared by both POST handlers.

```mermaid
flowchart TD
    A[Salesforce JSON] --> B[Authenticate and acquire worker slot]
    B --> C[Read bounded body and parse JSON]
    C --> D[Map Salesforce fields and validate request]
    D --> E{Document router}
    E -->|Application| F[Choose individual or joint template]
    E -->|Standard T&C or Top-Up| T[Fill annexure and mark legal selections]
    T --> I
    E -->|KFS| G[Fill disclosures and paginate instalments]
    F --> H[Place fields, ticks and photos]
    H --> I[Verify generated PDF]
    G --> I
    I --> J[Prepare binary or JSON response]
    J --> K[Commit signed audit event in production]
    K -->|Acknowledged| L[Return document]
    K -->|Failed| M[Withhold PDF and report error]
```

| Step | Where to read | Responsibility |
|---|---|---|
| Startup | [server.py](server.py), [api/lifecycle.py](api/lifecycle.py) | Launch Gunicorn with Uvicorn workers, validate settings, open the audit sink, preload templates and start health refresh. |
| Request | [api/validation.py](api/validation.py), [api/json_diagnostics.py](api/json_diagnostics.py) | Bound the input, locate JSON errors, dispatch normalization and apply Pydantic models. Recovered malformed JSON is used only for diagnostics. |
| Mapping | [Salesforce dispatcher](adapters/salesforce_payload.py), [application adapter](adapters/salesforce_application.py), [KFS adapter](adapters/salesforce_kfs.py) | Translate nested Salesforce paths into internal fields and reject ambiguous envelopes. |
| Models | [Application and responses](models/schemas.py), [KFS](models/kfs_schema.py) | Define request types, identifiers, amounts, dates, schedule rows and response fields. |
| Selection | [Document router](services/document_router.py), [template manager](services/template_manager.py) | Resolve the document, language and variant to a checked template and matching layout. |
| Application | [PDF filler](services/pdf_filler.py), [application layout](services/application_layout.py), [script rendering](services/application_script.py) | Use PyMuPDF for PDF placement, regional text handling and marks. Prepare photos with Pillow. |
| KFS | [KFS filler](services/kfs_filler.py), [table generator](services/table_generator.py), [product configuration](config/TATA-TW-Journey/kfs_product.json) | Populate disclosures, construct schedule tables with ReportLab and compose continuation pages with PyMuPDF. |
| Both T&C annexures | [Salesforce adapter](adapters/salesforce_topup.py), [annexure filler](services/topup_filler.py) | Resolve metadata and disclosures, replace verified placeholders and place values in the selected edition. |
| Verification | [PDF validator](services/pdf_validator.py) | Reopen the bytes and check limits, page structure, recorded placements, preserved content and applicable schedule geometry. |
| Delivery | [Generation pipeline](api/generation.py), [audit sink](services/audit.py) | Prepare the response, sign and persist the outcome when enabled, then release the generation slot. |

## Change a field

**Example — an applicant's name appears in the wrong place.** Salesforce sends `applicant.fullName`. The application adapter maps that path to `applicant_name`, falling back to the name components. The selected language's `*_fields.json` tells the filler where to draw it. JSON key order is irrelevant. Nesting and spelling determine which value the adapter reads.

1. **Wrong value or missing data** — Compare the fixture with the adapter and model. For example, `applicant.identityDetails.panAvailable = false` suppresses a supplied PAN. A missing field may print `NA`, stay blank or cause rejection according to the field's null policy.
2. **Correct value, wrong position** — Find the exact edition under [templates/](templates/) and its matching layout under [config/](config/). Inspect the field source, page, rectangle, alignment and font limits. Check the other application variant separately.
3. **Wrong schedule or disclosure** — Trace `repaymentSchedule.installments` through the KFS adapter, [shared product settings](core/kfs_product.py) and table generator. Preserve supplied financial values and row order. Check the [source priorities](#how-salesforce-amounts-reach-the-pdfs) and [recovery warnings](#salesforce-tw-kfs-recovery-rules).
4. **Changed master or mapping** — Validate the pair and review the rendered result. A changed master needs a matching `template_sha256` in its map. An approval receipt binds both hashes to a reviewer and a timezone-aware expiry. Obtain fresh review when either file changes.
5. **Verify** — Run the relevant tests below, generate a PDF for the affected edition, compare it with the input and inspect the page visually. Automated checks cannot establish the correctness of regional wording.

The TATA two-wheeler journey keeps PDFs in [templates/TATA-TW-Journey/](templates/TATA-TW-Journey/) and matching field maps, fonts and product rules in [config/TATA-TW-Journey/](config/TATA-TW-Journey/). [core/tw_paths.py](core/tw_paths.py) defines the shared paths. The `TW-Top-Up T&C` folder has a template and a mapping for each of the 10 regional languages. The `TW-Terms&Conditions` folder has 10 separate standard editions with 55 placements each.

For example, the Telugu KFS pair is [the blank PDF](templates/TATA-TW-Journey/TW-Key_Factor_Statement/TW_Key_Facts_Statement_telugu.pdf) and [its field map](config/TATA-TW-Journey/TW-Key_Factor_Statement/TW_Key_Facts_Statement_telugu_fields.json). Application files live under `TW_Digital_Application_Form/` in separate `with Applicant` and `with Co-Applicant` subfolders. [TemplateManager.paths](services/template_manager.py) defines the exact filenames.

## Configuration

[.env.example](.env.example) lists the settings without secrets. The standalone launcher loads `.env` unless disabled. Exported variables take precedence. Keep local credentials in an ignored, owner-only file. Supply deployment secrets through the hosting environment. Use a fresh shell after the quickstart so its development overrides cannot carry over.

### Startup and audit

| Setting | Meaning |
|---|---|
| `APP_ENV` | Defaults to `production`. Use `development` only for local work. |
| `PDF_API_KEY` | Shared API key. Use printable ASCII with no surrounding whitespace. Production Lambda requires at least 32 bytes. |
| `PDF_AUDIT_ENABLED` | Must be `1` in production. Defaults to `0` in development. |
| `PDF_AUDIT_HMAC_KEY`, `PDF_AUDIT_KEY_ID` | Production signing key must be at least 32 bytes and different from the API key. The key ID defaults to `v1`. |
| `PDF_AUDIT_BACKEND` | Defaults to `cloudwatch` in production and `local` in development. Production Lambda permits CloudWatch or the optional `s3` journal only. |
| `PDF_AUDIT_LOG_GROUP`, `PDF_AUDIT_LOG_STREAM` | Set the dedicated group name, for example `/tw-pdf/audit`. The stream defaults to `issuance`. Both must already exist. |
| `AWS_REGION` | Lambda supplies its region. For a standalone CloudWatch client, specify this or `AWS_DEFAULT_REGION` and provide an authorized SDK identity. |
| `PDF_AUDIT_DB` | Optional SQLite file for the local backend. Leave unset for CloudWatch and S3. |
| `PDF_AUDIT_RETENTION_DAYS` | SQLite cleanup defaults to 90 days. S3 requires an approved explicit duration. CloudWatch uses the log group's retention policy. |
| `REQUIRE_TEMPLATE_APPROVAL` | Defaults to `0` on every runtime, including production Lambda. A valid template and matching field map are sufficient. Set `1` to require an approval file per edition. Supplied receipts are always checked. |
| `PDF_SERVICE_RELEASE` | Release identifier in health and audit data. Falls back to `RENDER_GIT_COMMIT`, then the application version. |

### Trace a signed issuance in CloudWatch

Follow the [audit setup](LAMBDA_RELEASE.md#2-choose-the-audit-store) to provision the group and role. The [CloudWatch writer](services/cloudwatch_audit.py) sends the signed JSON event directly to the dedicated stream. The function's usual runtime logs contain operational events such as `pdf_request_completed`. Use the response's `X-Trace-Id` in Logs Insights on the dedicated audit group.

```text
fields @timestamp, trace_id, outcome, form_type, language, http_status, error_code, audit_key_id, pdf_sha256
| filter trace_id = "replace-with-trace-id"
| sort @timestamp desc
| limit 10
```

An audit failure withholds the PDF. If a commit succeeds but its acknowledgement is lost, the audit stream can contain a success record while the caller receives an error. Check the caller's result alongside the trace before retrying. Health changes are emitted as structured `health_state` logs separately from generation events.

### Runtime limits

| Setting | Default | Effect |
|---|---:|---|
| `HOST`, `PORT` | `0.0.0.0`, `8000` | Standalone bind address. The example environment uses loopback. |
| `WEB_CONCURRENCY` | 1 | Gunicorn workers. Each worker admits one PDF generation at a time. |
| `MAX_REQUESTS`, `MAX_REQUESTS_JITTER` | 500, 50 | Worker recycling threshold and random spread. |
| `GENERATION_TIMEOUT_SECONDS` | 30 | Generation watchdog deadline. If exceeded, the worker exits and the connection may close without a JSON error. |
| `GRACEFUL_SHUTDOWN_SECONDS` | 45 | Gunicorn drain window. |
| `MAX_REQUEST_BYTES`, `MAX_PDF_BYTES` | 1,048,576 each | Limits the input body and decoded PDF independently. Base64 JSON requires more space on the wire. |
| `MAX_DATA_KEYS`, `MAX_KFS_ROWS` | 500, 360 | Normalized field count and maximum repayment rows. |
| `HEALTH_REFRESH_SECONDS` | 5 | Per-worker dependency polling interval, from 0.1 to 60 seconds. |
| `HEALTH_PORT` | Unset | Optional Linux listener for aggregate `/health`. Docker uses 8001. |

### What health means

The main port reports a worker's cached dependency status. [Health](services/health.py) combines resource availability, audit checks, freshness and lifecycle signals. [The optional listener](services/health_listener.py) aggregates worker heartbeats under [Gunicorn supervision](services/health_supervisor.py). A snapshot can expire after three refresh intervals. Use the application port for authenticated `/ready`.

An UP response cannot reserve a generation slot. A busy worker can reject a POST while health remains UP. Conversely, a dependency outage can produce DOWN while the process is still responding. Account for polling delay when monitoring transitions.

## Troubleshooting

For a failed generation, capture the HTTP status, `errorCode`, `requestId` and `traceId`. The trace matches `X-Trace-Id`. Avoid sharing credentials, full borrower payloads or document bodies in tickets.

| Symptom | First check |
|---|---|
| Worker fails to boot | Read the first `CONFIG_INVALID` log. Check the environment, independent keys and audit settings before changing ports. |
| 401 `AUTHENTICATION_FAILED` | Confirm the caller sends the correct `X-API-Key` for this environment. |
| 409 `MAPPING_NOT_VERIFIED` | Inspect the exact variant in `/ready`. Check the template hash and mapping schema. If a receipt is supplied or required, check its hashes and expiry. |
| 413 `REQUEST_TOO_LARGE` | Check request bytes, photo size and normalized field limits. |
| 422 `UNSUPPORTED_LANGUAGE` | Check for a missing language, conflicting choices or an unsupported edition. |
| 422 `INVALID_REQUEST` | Read all entries in `errorDetails`. Confirm JSON types, nesting and the document selector. |
| 422 `FIELD_OVERFLOW` | Inspect the reported field, page and language against the corresponding mapping. |
| 503 `SERVICE_BUSY` | Respect `Retry-After` and use bounded retries. |
| 503 on a health route | Read `reasons`. Inspect template availability, audit connectivity and the age of worker heartbeats. |
| 500 `AUDIT_WRITE_FAILED` | Check the selected region, group, stream, IAM permissions, network path and throttling. Reconcile the trace before retrying. |
| 500 `PDF_VALIDATION_FAILED` | Reproduce with synthetic input and the same template and mapping hashes. Check output size and layout. |

For HTTP 422, `message` carries the first diagnostic. `errors` contains readable messages and `errorDetails` contains structured entries. JSON line and column numbers and PDF pages start at **1**. Schedule row indexes start at **0**. Schema errors can have null positions. A broken JSON structure can prevent the parser from identifying later errors.

## Tests

Use a clean development shell with the virtual environment activated. Install all three locks for the test suite. The web server and ZIP builder use both the runtime and AWS SDK locks.

```bash
python -m pip install --require-hashes -r requirements.lock -r requirements-ci.lock -r requirements-lambda.lock
python -m pip check
ruff check .
python -m pytest -q -rs tests
```

| If you changed… | Start with… |
|---|---|
| Salesforce fields or financial handling | [Field resolution](tests/test_field_resolution.py), [financial contract](tests/test_financial_contract.py), [KFS pass-through](tests/test_kfs_passthrough.py) |
| Templates, layout or pagination | [Document geometry](tests/test_document_geometry.py), [KFS cycle layout](tests/test_kfs_cycle_layout.py), [document privacy](tests/test_document_privacy.py) |
| Routes, audit or filenames | [CloudWatch](tests/test_cloudwatch_audit.py), [contract](tests/test_contract.py), [service](tests/test_service.py), [response policy](tests/test_response_policy.py) |
| Hosting or health | [Lambda handler](tests/test_lambda_handler.py), [listener recovery](tests/test_listener_recovery.py), [refresh cadence](tests/test_refresh_cadence.py) |

For a local source run without the handler and warm-runtime tests, run the regular suite and the opt-in scenarios separately.

```bash
python -m pytest -q tests --ignore=tests/test_lambda_handler.py --ignore=tests/health_stress -k 'not test_warm_refresh'
python -m pytest -q tests/source_*.py
```

The opt-in tests check [field selection](tests/source_rules.py), [paired PDF and Base64 output](tests/source_matrix.py), [error responses](tests/source_errors.py) and [repayment pagination](tests/source_pagination.py). [Single-field changes](tests/source_mutations.py) exercise request parsing and field preparation. Those checks allow controlled client errors. Run them with `-s` to see counts by request format.

[The test fixtures](tests/conftest.py) create temporary approval receipts and isolated audit storage. Those receipts apply only to tests. The full Linux process matrix runs separately in a disposable checkout as a regular user with Go and private mount namespace support.

```bash
python -B scripts/health_stress.py --output /tmp/pdf-health-evidence
```

The 0.5-second test profile allows 2 seconds to detect a dependency failure and 0.5 seconds to recover. The runner also reports previous cached states during transitions and exits nonzero if the stricter immediate check fails. Read both the pytest outcome and `results.md`. These bounds apply only to that test profile.

When changing dependencies, edit [requirements.in](requirements.in), [requirements-lambda.in](requirements-lambda.in) or [requirements-ci.in](requirements-ci.in) and regenerate the Linux locks using their header commands. Run the [CI checks](.github/workflows/service.yml) before release.

### Exercise the AWS Lambda runtime locally

On Linux x86_64 with Python 3.12, `uv`, Bubblewrap (`bwrap`) and unprivileged user namespaces, run these commands from the Python repository root.

```bash
uv venv --python 3.12 dist/.lambda-local/sam-env
uv pip install --python dist/.lambda-local/sam-env/bin/python aws-sam-cli==1.175.0
python3.12 scripts/build_lambda.py
dist/.lambda-local/sam-env/bin/python -B scripts/local_lambda.py
```

On a system with only a uv-managed interpreter, use `dist/.lambda-local/sam-env/bin/python` in place of `python3.12`. After setup, rerun only the last command to test the same ZIP. Rebuild when the app, dependencies or resources change. Use `--zip PATH` to select a trusted local build. The verifier also loads Python modules from the selected ZIP on the host.

The first run downloads the [AWS Python 3.12 image](https://docs.aws.amazon.com/lambda/latest/dg/python-image.html) from public ECR. The [image helper](scripts/lambda_image.py) verifies the pinned manifest and layers in the ignored `dist/.lambda-local/` cache. Each worker starts the image's own entry point, Python runtime and [Lambda Runtime Interface Emulator](https://github.com/aws/aws-lambda-runtime-interface-emulator) in a private Linux namespace with read-only code, isolated networking and disposable storage. SAM supplies the REST and HTTP API event shapes. No Docker daemon or AWS account is needed. The test uses generated credentials, synthetic fixtures and local SQLite in development mode. The release ZIP is unchanged.

The [local suite](scripts/local_lambda.py) saves one PDF per supported edition under the printed output directory, along with `results.json`, redacted `traces.json` and `review.csv`. The CSV pairs each sample with its package paths and SHA-256 digests. The decision columns are for review tracking only. Both PDF and Base64 responses are checked. It also exercises concurrent workers, audit failure and recovery, malformed and oversized requests, a damaged template, a forced timeout and production rejection of local storage. Local timings include emulator overhead. Test actual gateway authorization, fleet limits, CloudWatch, storage permissions and delivery in an isolated AWS stage.

For offline smoke, load and stress testing of the CloudWatch path, run the following command after building the ZIP. The [sandbox](scripts/cloudwatch_sandbox.py) runs the packaged SDK with synthetic credentials. A read-only test mount intercepts its signed HTTP requests inside each disconnected emulator. The suite verifies HMACs and PDF digests and simulates denial, timeout and rejection within HTTP 200. The measured times include local emulator overhead and exclude real network latency.

```bash
dist/.lambda-local/sam-env/bin/python -B scripts/cloudwatch_sandbox.py --report dist/cloudwatch-sandbox.json
```

For manual synthetic requests through a local HTTP adapter, run the following command.

```bash
dist/.lambda-local/sam-env/bin/python -B scripts/local_lambda.py --serve
```

Use `http://127.0.0.1:8090` as the Postman base URL. The terminal shows the path of a private temporary file containing the session's `X-API-Key`. Use the same routes and fixtures as the [API contract](#api-contract). Stop with Ctrl+C to discard the temporary key and local audit store. This adapter serves one request at a time. The concurrency suite runs separate workers. Never use real borrower records or production credentials here.

## Deployment

**Linux server or container.** Start with `python server.py`. Gunicorn manages Uvicorn workers and replaces exited workers. [Dockerfile](Dockerfile) packages this target, installs the runtime and AWS SDK locks and starts as a non-root user. Supply production settings at runtime. Configure the CloudWatch destination and check each required edition in `/ready` before routing traffic.

### Test on Render with Postman

Use **synthetic data only** on this test service. Its PDF audit trail is disabled. Production requires auditing.

1. Import the [Render Postman collection](tests/postman/TW-Render.postman_collection.json). Check that the host is `python-server-saleforce.onrender.com` before entering your key.
2. Set the local value of the collection variable `PDF_API_KEY` to the test service's key. Keep the shared value blank.
3. Run **Health** and **Readiness and audit status**. Both should return HTTP 200. Check that `/ready` shows the expected `release`, `auditEnabled: false` and four ready document types.
4. Send the four Hindi examples. All four return PDF bytes. Both agreements include the `X-Signature-Coordinates-Base64` response header. To receive the PDF and coordinates as JSON, change the agreement URL to `/generate-pdf-base64`.

To reproduce this setup, configure the Render Docker service with `APP_ENV=development`, `PDF_AUDIT_ENABLED=0` and a private `PDF_API_KEY`. Set the Docker command to `env -u HEALTH_PORT python server.py` and the health check path to `/health`. This keeps the health and PDF routes on the same public port. The separate listener on port 8001 serves only `/health`.

### AWS Lambda

Template approval files are optional by default. Start with the [release checks and incident runbook](LAMBDA_RELEASE.md). Use a private S3 deployment bucket for the ZIP. The deployment package includes the locked AWS SDK.

Run `python scripts/build_lambda.py` from the service root with Python 3.12 and `uv` installed. The [builder](scripts/build_lambda.py) verifies dependency hashes and writes `dist/TW-PDF-Lambda-py312-x86_64.zip`. It includes the application, Linux wheels, templates, mappings and fonts. Local secrets, tests, generated documents and server launchers stay outside the ZIP.

1. Upload the ZIP to a Python 3.12 **x86_64** function. Set the [handler](lambda_handler.py) to `lambda_handler.handler`.
2. Set `APP_ENV=production`, `PDF_AUDIT_ENABLED=1`, `PDF_SERVICE_RELEASE`, `PDF_API_KEY`, `PDF_AUDIT_KEY_ID` and an independent `PDF_AUDIT_HMAC_KEY`. Use at least 32 random bytes per key. Configure the [CloudWatch audit stream](LAMBDA_RELEASE.md#2-choose-the-audit-store) or explicitly select the S3 journal. Keep credentials outside the archive.
3. Connect `GET /health`, `GET /ready`, `POST /generate-pdf` and `POST /generate-pdf-base64` to this function using Lambda proxy integration. Both HTTP API payload 2.0 and REST API proxy events are supported. For REST API, configure [binary media types](https://docs.aws.amazon.com/apigateway/latest/developerguide/lambda-proxy-binary-media.html) for `application/pdf`. Use `Accept: application/pdf` on the PDF route and `Accept: application/json` on the Base64 route.
4. Deploy the API stage. Verify `/health`, then call `/ready` and both POST routes with `X-API-Key`. Check PDF downloads for all four document types and `pdfBase64` for KFS and application JSON. For each agreement, send the same payload to both routes. Verify the signing headers are identical and decode to the JSON body's `coordinates`. Check that the selected audit store has a matching signed record for each generated document.

The first PDF invocation loads only the requested edition. Warm invocations reuse verified template bytes and copy the field map for each request. Health and readiness probes check the complete registry when due. The [Lambda runtime](api/lambda_runtime.py) checks remaining time before processing, before rendering, before recording success and after the write. It returns HTTP 504 for insufficient budget. The handler checks the budget before importing the PDF stack. It reserves three seconds on a cold worker and one second on a warm worker, with longer reserves before remote writes. Early admission failures log `lambda_admission_timeout` before any document processing or durable write. Probes recheck the audit store after a failed write and after confirmed delivery resumes. An operation already running can still reach the AWS timeout. Set the function and gateway deadlines using measured cold-start and rendering times.
