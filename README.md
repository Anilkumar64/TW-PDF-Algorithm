# Two-wheeler PDF service

Salesforce sends a loan application, Key Facts Statement (KFS), standard T&C annexure or Top-Up annexure as JSON. This Python service selects a regional PDF template, places the supplied values, verifies the result and returns the document in the same HTTP request. In production, the service commits a signed audit event before releasing the PDF.

**Two choices control the output.** The JSON identifies the document and applicants. The URL selects PDF bytes or Base64 JSON. Both annexures select their language in metadata.

[Run locally](#run-locally) · [API contract](#api-contract) · [Trace a request](#trace-a-request) · [Change a field](#change-a-field) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting) · [Tests](#tests) · [Deployment](#deployment)

## Run locally

Use Linux, Python 3.12, Bash and curl 7.76 or newer. Run every command from the directory containing [server.py](server.py). In the full integration checkout, enter `python/` first. If you cloned the Python repository by itself, start at its root.

### 1. Install the runtime

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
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
| `POST /generate-pdf?language=hindi` | `X-API-Key` | PDF bytes with `Content-Type: application/pdf` and an attachment filename. |
| `POST /generate-pdf-base64?language=hindi` | `X-API-Key` | JSON containing the same kind of PDF encoded as Base64. |

For Salesforce or Postman, send `Content-Type: application/json` and the service key in `X-API-Key`. Use **Body → raw → JSON** in Postman and paste a complete fixture. Save a successful binary response to a file. For the JSON route, decode `pdfBase64` once.

### Choose a document

| Output | Salesforce selector | Complete request body |
|---|---|---|
| Standard T&C | `metadata.documentType = "TWO_WHEELER_LOAN__ANNEXURE"` | [Standard T&C example](tests/fixtures/terms.json) |
| Top-Up T&C | `metadata.documentType = "TWO_WHEELER_TOPUP_LOAN_Annexure"` | [Top-Up example](tests/fixtures/topup-english-charges.json) |
| KFS | `metadata.documentType = "TWO_WHEELER_LOAN_KFS"` | [kfs.json](tests/fixtures/kfs.json) |
| Applicant only | `requestMetadata.formType = "DIGITAL_APPLICATION_FORM"` and `requestMetadata.hasCoApplicant = false` | [tw-digital-application.json](tests/fixtures/tw-digital-application.json) |
| Applicant and one co-applicant | Same form type, `requestMetadata.hasCoApplicant = true` and populated `coApplicant` | [application-full.json](tests/fixtures/application-full.json) uses automatic selection |

**Send an explicit JSON boolean for new application requests.** With `true`, supply the co-applicant details and name under `coApplicant.applicant`. With `false`, the service ignores the co-applicant section. If the flag is absent, the router checks the mapped co-applicant values. This is why the joint example works without a flag. A top-level `hasCoApplicant`, `null` or the string `"false"` is invalid in a Salesforce application.

### Send a standard T&C annexure

POST the [standard request](tests/fixtures/terms.json) to `/generate-pdf` or `/generate-pdf-base64` with `X-API-Key` and `Content-Type: application/json`. Use the double underscore in `TWO_WHEELER_LOAN__ANNEXURE`. Set `metadata.PreferredLanguage` to English or one of the ten regional languages and `metadata.currency` to `INR`. Check `documentTypes.TW_TERMS.availability` on `/ready`.

For each mapped leaf, an explicit JSON null prints `NA`. Omitted fields retain the template, including existing placeholders, unless an alternate source is provided. An absent or null parent has no supplied child fields. Set individual child values to null to print `NA`. Loan tenure supplies the monthly EPI count. Use the net-of-GST fee fields. Arbitration and jurisdiction are independent city choices. Eight cells have no source and keep the original template.

Every standard T&C page prints the consent details next to their labels. The footer reads `customerAcceptance.customerName` and `customerAcceptance.consentIpAddress`. If either key is omitted, the corresponding fallback is `borrowerDetails.name` or `customerAcceptance.ipAddress`. Only a valid `customerAcceptance.consentDateTime` adds “Available From Customer” and the date in IST (`DD-MM-YYYY HH:MM:SS`). An e-sign timestamp alone can fill the body timestamp but never confirms OTP consent.

Optional extensions need confirmation from the document owner before rollout.

- `customerAcceptance.borrowerSignatureBase64` and `coBorrowerSignatureBase64` take raw Base64 PNG or JPEG images. A name or consent flag alone never produces a signature. The service places supplied images without verifying the signer's identity.
- `collaborativeLendingDetails` accepts `originatingREWithFundingProportion`, `partnerREWithFundingProportion` and `blendedInterestRate`.
- Bengali, English, Gujarati, Marathi and Odia support `feeAndCharges.additionalFeeRow` with `serialNumber`, `label`, `lenderFrequency`, `lenderAmountExcludingGST`, `thirdPartyFrequency` and `thirdPartyAmountExcludingGST`.
- The other six editions support `feeAndCharges.additionalContingentCharge1` and `additionalContingentCharge2` with `serialNumber`, `label` and `disclosure`. Supplying the wrong extra row layout returns HTTP 422.

### Send a Top-Up annexure

POST to `/generate-pdf` or `/generate-pdf-base64` without a language query parameter. Set `metadata.PreferredLanguage` to English or any of the ten regional languages below. The server accepts `preferredLanguage` as an alias, trims whitespace and ignores case in the value. Missing, unsupported or conflicting languages return HTTP 422. Use `metadata.currency = "INR"`. The Salesforce document type selects the annexure even when `documentName` is “Key Facts Statement”.

```bash
curl --fail-with-body --silent --show-error \
  -H "X-API-Key: $PDF_API_KEY" -H 'Content-Type: application/json' \
  --data-binary @tests/fixtures/topup-english-charges.json \
  "$BASE/generate-pdf" -o "$OUT/topup.pdf"
```

Check `documentTypes.TW_TOP_UP.availability` on `/ready`. Top-Up uses 44 body placements including the two city marks. Missing body values print as `NA`. Execution place, vehicle registration and post-disbursal charges have no source in the supplied contract. The optional `feeAndCharges.otherCharges` and `otherPenalCharges` fields supply the two additional disclosure rows. Confirm these extensions and the additional processing fee placement with the document owner before release. The lender fee uses `additionalProcessingFee.amountExcludingGST`. A nonzero gross amount alone cannot supply this cell.

The `consent_footer` mapping repeats on every Top-Up page. It uses `customerAcceptance.customerName`, falling back to `borrowerDetails.applicantName` when the customer name key is omitted. The IP comes from `customerAcceptance.ipAddress`. A valid `customerAcceptance.consentDateTimeIST` adds “Available From Customer” and prints the time in IST as `DD-MM-YYYY HH:MM:SS`. An e-sign timestamp alone only fills the separate body timestamp. Omitted footer values stay blank when no fallback exists. Explicit nulls print as `NA`.

### Choose a language

The current templates cover **Assamese, Bengali, Gujarati, Hindi, Kannada, Malayalam, Marathi, Odia, Tamil and Telugu**. Use lowercase names such as `?language=odia`. KFS accepts only these ten. The application model recognizes English, but this checkout has no English application template.

For KFS and Digital Application requests, the adapter also reads top-level `language`, the envelope's `language` and, for KFS, `metadata.PreferredLanguage`. All supplied non-null choices must agree after trimming and lowercasing. Omit unused language keys. Check `documentTypes.TW_KFS.availability` in `/ready` for KFS. Under `TW_APPLICATION_FORM`, use `availability` for joint forms and `applicantOnlyAvailability` for individual forms.

For KFS and Digital Application forms, the API also accepts a flat internal request with `formType`, `language` and `data` in the body. The query-language adapter applies to Salesforce envelopes. Keep the two formats separate.

### Read the result

- Both successful routes include `X-Trace-Id`, `X-Template-SHA256` and `X-Mapping-SHA256`. Save the trace ID to investigate an individual attempt. The hashes identify the PDF master and field map used.
- The JSON route returns `status`, `requestId`, `language`, `fileName`, `mimeType`, `pageCount`, `processingMs`, `sizeBytes`, `unmappedFields` and `pdfBase64`. Size refers to decoded bytes. Unmapped fields concern normalized keys, so an empty list cannot prove every raw Salesforce field was printed.
- Filenames use a safe application case ID when available, then the record ID or request ID. KFS uses the record ID or request ID. Examples include `TW-621001_Application_Joint_Hindi.pdf` and `TEST-KFS-1_KFS_Telugu.pdf`. Use the returned filename instead of rebuilding it from the request ID.
- An optional `X-Request-Id` header accepts 1–100 letters, digits, dots, underscores or hyphens. It supplies audit correlation. Each attempt gets its own trace ID, and repeating a request can generate another document.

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
3. **Wrong schedule or disclosure** — Trace `repaymentSchedule.installments` through the KFS adapter, [shared product settings](core/kfs_product.py) and table generator. Preserve supplied financial values and row order. Conflicting aliases and disclosures incompatible with the printed document can be rejected. The renderer does not underwrite the loan.
4. **Changed master or mapping** — Validate the pair and review the rendered result. A changed master needs a matching `template_sha256` in its map. An approval receipt binds both hashes to a reviewer and a timezone-aware expiry. Obtain fresh review when either file changes.
5. **Verify** — Run the relevant tests below, generate a PDF for the affected edition, compare it with the input and inspect the page visually. Automated checks cannot establish the correctness of regional wording.

The TATA two-wheeler journey keeps PDFs in [templates/TATA-TW-Journey/](templates/TATA-TW-Journey/) and matching field maps, fonts and product rules in [config/TATA-TW-Journey/](config/TATA-TW-Journey/). [core/tw_paths.py](core/tw_paths.py) defines the shared paths. The `TW-Top-Up T&C` folder has a template and a mapping for each of 11 languages. The `TW-Terms&Conditions` folder has 11 separate standard editions with 55 placements each.

For example, the Telugu KFS pair is [the blank PDF](templates/TATA-TW-Journey/TW-Key_Factor_Statement/TW_Key_Facts_Statement_telugu.pdf) and [its field map](config/TATA-TW-Journey/TW-Key_Factor_Statement/TW_Key_Facts_Statement_telugu_fields.json). Application files live under `TW_Digital_Application_Form/` in separate `with Applicant` and `with Co-Applicant` subfolders. [TemplateManager.paths](services/template_manager.py) defines the exact filenames.

## Configuration

[.env.example](.env.example) lists the settings without secrets. The standalone launcher loads `.env` unless disabled. Exported variables take precedence. Keep local credentials in an ignored, owner-only file. Supply deployment secrets through the hosting environment. Use a fresh shell after the quickstart so its development overrides cannot carry over.

### Startup and audit

| Setting | Meaning |
|---|---|
| `APP_ENV` | Defaults to `production`. Use `development` only for local work. |
| `PDF_API_KEY` | Shared API key. Use printable ASCII with no surrounding whitespace. |
| `PDF_AUDIT_ENABLED` | Must be `1` in production. Defaults to `0` in development. |
| `PDF_AUDIT_HMAC_KEY`, `PDF_AUDIT_KEY_ID` | Production signing key must be at least 32 bytes and different from the API key. The key ID defaults to `v1`. |
| `PDF_AUDIT_DB_URL` or `PDF_AUDIT_DB` | Choose a PostgreSQL URL or writable SQLite file path. Production requires a database. PostgreSQL takes precedence if both are set. |
| `PDF_AUDIT_RETENTION_DAYS` | Defaults to 90. Initialization removes older records. Point tests only at disposable databases. |
| `REQUIRE_TEMPLATE_APPROVAL` | Defaults to `0`. Set to `1` to require matching `*_approval.json` receipts. Present receipts are checked even when optional. |
| `PDF_SERVICE_RELEASE` | Release identifier in health and audit data. Falls back to `RENDER_GIT_COMMIT`, then the application version. |

The `pdf_audit` table stores a trace ID, timestamp and signed event. An event can include the document type, application variant, language, resource hashes, timings, output size, page count and result. Check one attempt using its `X-Trace-Id` in PostgreSQL.

```sql
SELECT "timestamp", event::jsonb->>'outcome' AS outcome,
       event::jsonb->>'form_type' AS document,
       event::jsonb->>'language' AS language,
       event::jsonb->>'error_code' AS error_code
FROM pdf_audit
WHERE trace_id = 'replace-with-trace-id';
```

An audit failure withholds the PDF. If a commit succeeds but its acknowledgement is lost, the database can contain a success record while the caller receives an error. Check the caller's result alongside the trace before retrying. Health changes are emitted as structured `health_state` logs separately from generation events.

### Runtime limits

| Setting | Default | Effect |
|---|---:|---|
| `HOST`, `PORT` | `0.0.0.0`, `8000` | Standalone bind address. The example environment uses loopback. |
| `WEB_CONCURRENCY` | 1 | Gunicorn workers. Each worker admits one PDF generation at a time. |
| `MAX_REQUESTS`, `MAX_REQUESTS_JITTER` | 500, 50 | Worker recycling threshold and random spread. |
| `GENERATION_TIMEOUT_SECONDS` | 30 | Generation watchdog deadline. If exceeded, the worker exits and the connection may close without a JSON error. |
| `GRACEFUL_SHUTDOWN_SECONDS` | 45 | Gunicorn drain window. |
| `MAX_REQUEST_BYTES`, `MAX_PDF_BYTES` | 1,048,576 each | Limits the input body and decoded PDF independently. Base64 JSON requires more space on the wire. |
| `MAX_DATA_KEYS`, `MAX_KFS_ROWS` | 500, 120 | Normalized field count and maximum repayment rows. |
| `HEALTH_REFRESH_SECONDS` | 5 | Per-worker dependency polling interval, from 0.1 to 60 seconds. |
| `HEALTH_PORT` | Unset | Optional Linux listener for aggregate `/health`. Docker uses 8001. |
| `PDF_AUDIT_PROBE_TIMEOUT_MS` | 350 | Client deadline for the PostgreSQL health probe. |

### What health means

The main port reports a worker's cached dependency status. [Health](services/health.py) combines resource availability, audit checks, freshness and lifecycle signals. [The optional listener](services/health_listener.py) aggregates worker heartbeats under [Gunicorn supervision](services/health_supervisor.py). A snapshot can expire after three refresh intervals. Use the application port for authenticated `/ready`.

An UP response cannot reserve a generation slot. A busy worker can reject a POST while health remains UP. Conversely, a dependency outage can produce DOWN while the process is still responding. Account for polling delay when monitoring transitions.

## Troubleshooting

For a failed generation, capture the HTTP status, `errorCode`, `requestId` and `traceId`. The trace matches `X-Trace-Id`. Avoid sharing credentials, full borrower payloads or document bodies in tickets.

| Symptom | First check |
|---|---|
| Worker fails to boot | Read the first `CONFIG_INVALID` log. Check the environment, independent keys and audit settings before changing ports. |
| 401 `AUTHENTICATION_FAILED` | Confirm the caller sends the correct `X-API-Key` for this environment. |
| 409 `MAPPING_NOT_VERIFIED` | Inspect the exact variant in `/ready`. Compare the master, map, receipt hashes and expiry. |
| 413 `REQUEST_TOO_LARGE` | Check request bytes, photo size and normalized field limits. |
| 422 `UNSUPPORTED_LANGUAGE` | Check for a missing language, conflicting choices or an unsupported edition. |
| 422 `INVALID_REQUEST` | Read all entries in `errorDetails`. Confirm JSON types, nesting and the document selector. |
| 422 `FIELD_OVERFLOW` | Inspect the reported field, page and language against the corresponding mapping. |
| 503 `SERVICE_BUSY` | Respect `Retry-After` and use bounded retries. |
| 503 on a health route | Read `reasons`. Inspect template availability, audit connectivity and the age of worker heartbeats. |
| 500 `AUDIT_WRITE_FAILED` | Check database reachability, write permissions, space and contention. Reconcile the trace before retrying. |
| 500 `PDF_VALIDATION_FAILED` | Reproduce with synthetic input and the same template and mapping hashes. Check output size and layout. |

For HTTP 422, `message` carries the first diagnostic. `errors` contains readable messages and `errorDetails` contains structured entries. JSON line and column numbers and PDF pages start at **1**. Schedule row indexes start at **0**. Schema errors can have null positions. A broken JSON structure can prevent the parser from identifying later errors.

## Tests

Use a clean development shell with the virtual environment activated. Install both locks for the test suite. The production runtime needs only the runtime lock.

```bash
python -m pip install --require-hashes -r requirements.lock -r requirements-ci.lock
python -m pip check
ruff check .
python -m pytest -q -rs tests
```

| If you changed… | Start with… |
|---|---|
| Salesforce fields or financial handling | [Field resolution](tests/test_field_resolution.py), [financial contract](tests/test_financial_contract.py), [KFS pass-through](tests/test_kfs_passthrough.py) |
| Templates, layout or pagination | [Document geometry](tests/test_document_geometry.py), [KFS cycle layout](tests/test_kfs_cycle_layout.py), [document privacy](tests/test_document_privacy.py) |
| Routes, audit or filenames | [Contract](tests/test_contract.py), [service](tests/test_service.py), [response policy](tests/test_response_policy.py) |
| Hosting or health | [Lambda handler](tests/test_lambda_handler.py), [listener recovery](tests/test_listener_recovery.py), [refresh cadence](tests/test_refresh_cadence.py) |

[The test fixtures](tests/conftest.py) create temporary approval receipts and isolated audit storage. Those receipts apply only to tests. Set `TEST_POSTGRES_URL` to a **disposable database** for the PostgreSQL case. The full Linux process matrix runs separately in a disposable checkout as a regular user with Go, PostgreSQL server tools and private mount namespace support.

```bash
python -B scripts/health_stress.py --output /tmp/pdf-health-evidence
```

The 0.5-second test profile allows 2 seconds to detect a dependency failure and 0.5 seconds to recover. The runner also reports previous cached states during transitions and exits nonzero if the stricter immediate check fails. Read both the pytest outcome and `results.md`. These bounds apply only to that test profile.

When changing dependencies, edit [requirements.in](requirements.in) or [requirements-ci.in](requirements-ci.in) and regenerate the Linux locks using their header commands. Run the [CI checks](.github/workflows/service.yml) before release.

## Deployment

**Linux server or container.** Start with `python server.py`. Gunicorn manages Uvicorn workers and replaces exited workers. [Dockerfile](Dockerfile) packages this target, installs the runtime lock and starts as a non-root user. Supply production settings at runtime. Mount durable writable storage if using SQLite. Qualify database contention at the intended concurrency and check each required edition in `/ready` before routing traffic.

**AWS Lambda.** The [Lambda entry point](lambda_handler.py) is `lambda_handler.handler`. Package the Python modules, compatible Linux dependencies, templates, configuration and fonts together. Forward the four routes through API Gateway HTTP API proxy events in payload format 2.0. Mangum adapts each event to the same FastAPI routes, caches initialization across warm invocations and refreshes health on invocation when due. Use durable external audit storage and check the end-to-end deadline and binary response handling. The Gunicorn Dockerfile is a separate deployment target. Local adapter tests do not verify a hosted AWS deployment.
