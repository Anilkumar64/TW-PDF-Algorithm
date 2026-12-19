# TW-PDF-Lambda release and incident runbook

**Hold customer traffic until the release owner signs the evidence below.** This is a procedure. It does not provision AWS, establish regulatory approval or attest to a live deployment.

## 1. Prepare the release

- Document owners and bilingual QA review every PDF, field map and final sample. All four document families support ten regional languages. Counting the two application variants separately gives 50 editions. Standard and Top-Up T&C must reject English with HTTP 422 and `UNSUPPORTED_LANGUAGE` on both generation routes. Confirm this scope with Salesforce.
- Coordinate the [agreement response change](README.md#agreement-response-for-esign) with every caller before rollout. For both T&C families, verify that the gateway preserves the same `X-Signature-Coordinates-Base64` header on both routes. The `/generate-pdf` body must start with `%PDF-`. The `/generate-pdf-base64` body must contain `base64Data` and a `coordinates` array equal to the decoded header. Check that each signing target lands in its right-hand lender cell. Confirm that KFS and application clients still receive their existing formats.
- Lambda accepts a valid template and matching field map without a separate approval file by default. Leave `REQUIRE_TEMPLATE_APPROVAL` unset or set it to `0`. The service still checks PDF readability, the field map schema and the PDF digest. Supplied receipts must be current, match both files and pass production reviewer checks. To opt in to mandatory receipts, use `REQUIRE_TEMPLATE_APPROVAL=1` and supply a sibling `*_approval.json` for every `*_fields.json` with `reviewer`, `template_sha256`, `mapping_sha256` and timezone-aware `expires_at`. In that mode missing receipts block issuance and readiness.
- Product and finance must sign the complete per-edition list of required fields, optional nulls, missing fields, tax treatment, totals, consent sources and financial fixtures. Both annexure routes reject missing borrower identity or sanctioned amount. This is a minimum safeguard. Independently verify upstream calculations and any fields without printable destinations.
- For Salesforce TW KFS, review the [recovery rules](README.md#salesforce-tw-kfs-recovery-rules) with the caller. Check that the gateway preserves `X-KFS-Warnings` on both routes and that the same codes reach the signed audit event. Review the English continuation headings in each regional edition and agree how Salesforce handles incomplete schedules, missing sanctioned amounts and selection of a template with matching static terms. Test a deliberately inconsistent instalment and verify that both routes print the supplied value.
- Remove an existing `MAX_KFS_ROWS=120` override or set `MAX_KFS_ROWS=360` to use the new capacity. Exercise a 360-row request with representative disclosures in staging. Check the input and PDF byte limits and measure cold and warm latency through the gateway. Allow time for validation, the audit write and response transfer. Low remaining time can return HTTP 504 before rendering or between pages.
- Rotate credentials previously shared outside the secret manager. Store API and signing keys separately. Prove the old API credential fails and historical audit signatures can still be verified with the correct key ID. Review API Gateway authorization, record-level entitlement, rate limits, role permissions and direct invocation restrictions. Use a separate trusted integration boundary per caller. One shared API key cannot establish multi-org ownership.
- Build from a reviewed commit in a clean Python 3.12 Linux environment. Install the three locks, run the suite with disposable storage, then use these commands in the service root.

```bash
python scripts/build_lambda.py --output dist/candidate.zip
sha256sum dist/candidate.zip
python -BIS scripts/verify_lambda.py dist/candidate.zip --report dist/summary.json
```

The [local emulator suite](README.md#exercise-the-aws-lambda-runtime-locally) produces `review.csv` for document owners. For each row, compare the filled sample and blank template to the mapping and synthetic request. Check both identities, consent, monetary values, null handling, regional text, page breaks, marks and attachment placement. Record the reviewer, decision, ticket and expiry. Resolve discrepancies and attach independent finance examples before issuing any receipt. A completed CSV is never loaded as approval. Rebuild and repeat after any resource or receipt change.

The check runs both routes for every edition, 40 incomplete agreements and four English T&C requests in an isolated development profile with disposable storage. It validates signed traces, resulting documents, selected names, footer placement and file digests. Both manual and automatic CI runs report missing receipts as inventory. Use the optional verifier flag `--require-approvals` only when requiring receipts at runtime. Retain the build record, matrix, dependency report, SBOM and release hash. Obtain separate native library, font and distribution-rights review. Sign the approved artifact and compare the digest against the published Lambda version before switching aliases.

## 2. Choose the audit store

Keep `APP_ENV=production`, `PDF_AUDIT_ENABLED=1`, `REQUIRE_TEMPLATE_APPROVAL=0`, a unique `PDF_SERVICE_RELEASE`, `PDF_AUDIT_KEY_ID`, and independent `PDF_API_KEY` and `PDF_AUDIT_HMAC_KEY` values of at least 32 random bytes each. The API key must be printable ASCII. Use CloudWatch for operational events. Signed audit records must reach the selected store before the service releases a PDF.

### CloudWatch Logs (default)

1. In the function's region, deploy [infra/cloudwatch-audit.yaml](infra/cloudwatch-audit.yaml) as a CloudFormation stack with the existing Lambda execution role **name**, a new dedicated group name per environment and a data-owner-approved retention period in days. Acknowledge the IAM policy change. The stack retains its group and stream on deletion. Retention still expires old events. For a pre-existing group, provision the equivalent stream, retention and role permissions separately.
2. Use these settings with the required API and signing keys above. For custom names use the stack outputs. Lambda supplies its region and execution-role credentials. Leave `PDF_AUDIT_DB` unset. Remove any obsolete database connection variables from the deployed function, aliases and secret injection before rollout. Preserve historical records under their existing retention policy.

```dotenv
APP_ENV=production
REQUIRE_TEMPLATE_APPROVAL=0
PDF_AUDIT_ENABLED=1
PDF_AUDIT_BACKEND=cloudwatch
PDF_AUDIT_LOG_GROUP=/tw-pdf/audit
PDF_AUDIT_LOG_STREAM=issuance
PDF_AUDIT_KEY_ID=v1
```

3. Keep the usual Lambda operational log permissions separate. The stack grants [DescribeLogStreams](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_DescribeLogStreams.html) on the dedicated group and [PutLogEvents](https://docs.aws.amazon.com/AmazonCloudWatchLogs/latest/APIReference/API_PutLogEvents.html) on its exact stream. Review other role grants for broader access. Reserve log reading, deletion, retention and key administration for separate authorized roles. Check VPC connectivity to the regional Logs API if applicable.
4. Call protected readiness and send a synthetic generation request. Compare the response trace with the [Logs Insights query](README.md#trace-a-signed-issuance-in-cloudwatch) and the operational completion event. Recompute HMAC-SHA256 using the key identified by `audit_key_id` over [canonical JSON](services/audit.py) after removing only `event_hmac`. Compare `pdf_sha256` against the decoded PDF bytes. Verify error traces too. A successful read of the stream alone cannot establish write permissions.
5. In staging, deny a write. Expect HTTP 500 `AUDIT_WRITE_FAILED`, no document and unhealthy probes on that worker. Restore access, send a synthetic canary directly to the affected version and confirm a signed write and healthy probes. A failed worker stays unhealthy until a successful write. If traffic routing prevents that recovery, recycle the affected execution environments and verify the canary again. Workers have independent health state. Alert on audit failures, unexpected gaps, Lambda errors and throttles across the fleet.

The writer sends one signed event per handled generation attempt. It checks the AWS acknowledgement for rejected events even on HTTP 200. SDK retries are disabled. Lambda can resend the identical event once on explicit throttling or a connection failure before delivery. It waits 100 ms and requires more than 3.5 seconds remaining on both clocks before and after the wait. Access denial, rejected events and ambiguous acknowledgements receive no application retry. A read timeout can leave an event in the stream even if no document reached the caller. Reconcile before retrying. Salesforce must handle duplicate issuance. CloudWatch retention and per-event HMACs cannot prove completeness or provide immutable retention. Obtain explicit records-management approval for this store before customer use.

**Optional S3 journal.** Use only after storage, cost, retention, legal hold and data residency approval. The deployment ZIP belongs in a separate bucket. This backend uses [S3 Object Lock in compliance mode](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html). A protected version cannot be deleted or have its retention shortened during the lock period. Use an independently approved test bucket and period for staging. Expiry of the lock does not remove the data. Establish lifecycle rules, hold procedures and a KMS key retention plan.

| Lambda setting | Value |
|---|---|
| `PDF_AUDIT_BACKEND` | `s3`. Leave `PDF_AUDIT_DB` unset |
| `PDF_AUDIT_CALLER` | Stable, unique organization identifier configured by the operator. Use letters, digits, underscores or hyphens. Preserve it across deployments and signing-key rotation |
| `PDF_AUDIT_BUCKET` | Dedicated private, versioned, Object Lock bucket without dots, in the function region |
| `PDF_AUDIT_BUCKET_OWNER` | Twelve-digit AWS account ID of the bucket owner |
| `PDF_AUDIT_KMS_KEY_ARN` | Full customer-managed key ARN in the same account and region in the AWS commercial partition |
| `PDF_AUDIT_RETENTION_DAYS` | Explicit business-approved count matching the bucket's COMPLIANCE default in days |

Allow the execution role to read the lock configuration, create conditional encrypted objects and set retention only in its scope. Restrict KMS use to the journal. Forbid deletes, delete markers, replacement writes, retention changes and bypass paths. Separate reconciliation and key administration roles. Test explicit denial as well as success. Readiness checks the bucket policy configuration for Object Lock and remembers the last failed write in that instance. Only an actual signed write proves the current write path. Run a controlled canary through the same backend.

Salesforce must generate a random UUID v4 **once per logical issuance** and persist it as `Idempotency-Key` across retries on either POST route. Store the customer-visible result against that same ID. The Python service signs a start record before rendering. A [conditional PutObject](https://docs.aws.amazon.com/AmazonS3/latest/API/API_PutObject.html) allows one success per caller and UUID while the issued object remains current. A second request can render internally, but receives 409 and no document if a commitment already exists or conflicts. This includes changed payloads, language and variant. A new UUID can issue again. Prevent that upstream.

## 3. Qualify an isolated AWS stage

1. Publish a numbered x86_64 Python 3.12 version using `lambda_handler.handler`. Set the API stage to an alias. Verify `GET /health`, protected `GET /ready` and both protected PDF POSTs. Check gateway rejection, binary transport, Base64 decoding and absence of sensitive log fields.
2. Send the 100 synthetic positives, 40 metadata-only requests, four English T&C requests and representative maximum-size photos, signatures, schedules and addresses. Check actual rendered cells, attachment hashes, audit signatures, expected 401/409/413/422/500/503/504 outcomes and recovery. Exercise lost responses and concurrent duplicates from separate instances. Confirm at most one final Salesforce attachment and reconcile every attempted issuance.
3. Agree a peak and burst mix. Estimate concurrency using peak requests per second multiplied by measured high-percentile service seconds, then test headroom. Limit the fleet against audit capacity and gateway limits. A Python lock covers one execution environment. Test cold start, warm traffic, overload, store outage and hard termination. Keep application checkpoints, Lambda, gateway and caller deadlines ordered with measured margin.
4. Record approved detection and recovery targets, probe cadence and independent outside-in checks. The earlier 10-second detection and 5-second recovery objectives are provisional. Lambda checks dependencies on demand. Verify failing and recovering alarms in the actual stage.
5. Page the named on-call owner for audit failure, unconfirmed delivery, wrong-language output or integrity concerns. Alarm on gateway errors, handled HTTP 5xx, Lambda errors, timeouts, throttles, high duration and missed canaries. Verify notifications and acknowledge a drill. Store on-call contacts, escalation times, change ticket, backups, recovery objectives and rollback version outside this repository.

## 4. Recover and reconcile

| Signal | Immediate action | Reopen only after |
|---|---|---|
| Incorrect document or borrower | Stop affected traffic. Preserve trace IDs, signed records, hashes and restricted evidence. Call the document owner and incident lead. | Impacted recipients are identified and correction or notification is authorized. Reviewed canaries pass. |
| `AUDIT_WRITE_FAILED`, timeout, connection loss or `ISSUANCE_CONFLICT` | Stop automatic reissuance. Correlate gateway ID, invocation ID, trace and the original business key. Check storage permissions, KMS, retention and downstream attachments. | The outcome is reconciled, the store accepts a signed canary and authorized retry instructions are recorded. |
| Key exposure | Restrict traffic and revoke the affected credential. Preserve verification keys under controlled access. | Revoked credentials fail, replacement works and access is reviewed. |
| Elevated errors or failed readiness | Pause rollout. Route the alias back to the last approved version only if its credentials, audit contract and retry protection remain compatible. Otherwise keep traffic paused. | Both response types, readiness and reconciliation pass again. |

For the S3 backend, the issuance ID is SHA-256 of the UTF-8 caller, slash and canonical lowercase UUID. Under `tw-pdf/<caller>/`, look for `attempts/<trace>.json`, `issued/<issuance-id>.json` and `errors/<trace>.json`. Verify each signature by removing `event_hmac` and recomputing HMAC-SHA256 on sorted compact UTF-8 JSON with the historical key. Verify the signed raw-body HMAC and compare the final file SHA-256 with the signed digest. A committed generation is separate from receipt at Salesforce. Treat missing acknowledgements or missing terminal events as unresolved. Never invent a fresh key to work around a conflict.

Use the `pdf_request_completed` CloudWatch log event for handled requests. Match `trace_id`, `gateway_id`, `invocation_id`, `release`, `http_status`, `error_code` and `commit_confirmed`. An early HTTP 504 with `lambda_admission_timeout` means this invocation stopped before opening the request or starting a journal operation. A later `audit_write_failed` may mark a request with no confirmed terminal event. A Lambda hard stop can prevent a completion event. Check gateway and platform logs separately. Keep payloads, documents, tokens, raw request IDs and credentials out of incident tickets.
