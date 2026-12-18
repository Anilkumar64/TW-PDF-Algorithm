"""Run synthetic Gateway events against an extracted ZIP using only its dependencies."""

import argparse
import csv
from base64 import b64decode
from contextlib import closing
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
REGIONAL = "hindi assamese bengali gujarati kannada malayalam marathi odia tamil telugu".split()
CASES = (
    ("TW_APPLICATION_FORM", "application-full", True, "Asha Devi Rao"),
    ("TW_APPLICATION_FORM", "application-full", False, "Asha Devi Rao"),
    ("TW_KFS", "kfs", False, "Ravi Rao"),
    ("TW_TERMS", "terms", False, "Asha Rao"),
    ("TW_TOP_UP", "topup-english-charges", False, "Asha Rao"),
)


def check(condition, message):
    """Raise a value-free error, even when Python assertions are disabled."""
    if not condition:
        raise RuntimeError(message)


def gateway(path, data=None, language=None, *, rest=False, auth=True):
    """Build an HTTP API v2 or REST v1 proxy event, with a disposable credential."""
    method = "GET" if data is None else "POST"
    event = dict(
        headers={"content-type": "application/json"},
        isBase64Encoded=False,
        body=json.dumps(data) if data is not None else None,
    )
    if auth:
        event["headers"]["x-api-key"] = os.environ["PDF_API_KEY"]
    if rest:
        event.update(
            resource=path,
            path=path,
            httpMethod=method,
            requestContext={"stage": "test", "identity": {"sourceIp": "127.0.0.1"}},
            queryStringParameters={"language": language} if language else None,
        )
    else:
        event.update(
            version="2.0",
            rawPath=path,
            rawQueryString=f"language={language}" if language else "",
            requestContext={
                "stage": "$default",
                "http": {"method": method, "path": path, "sourceIp": "127.0.0.1"},
            },
        )
    return event


def audit_record(db, response, seen):
    """Verify a single independent signature for each unique trace and HTTP outcome."""
    trace = response["headers"]["x-trace-id"]
    rows = db.execute(
        "select event from pdf_audit where trace_id=?", (trace,)
    ).fetchall()
    check(trace not in seen and len(rows) == 1, "Missing or duplicate audit trace")
    seen.add(trace)
    record = json.loads(rows[0][0])
    mac = record.pop("event_hmac")
    raw = json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    secret = os.environ["PDF_AUDIT_HMAC_KEY"].encode()
    check(
        hmac.compare_digest(mac, hmac.digest(secret, raw, "sha256").hex()),
        "Audit signature mismatch",
    )
    check(
        record["trace_id"] == trace and record["http_status"] == response["statusCode"],
        "Audit correlation mismatch",
    )
    return record


def verify_pdf(pdf, response, audit, spec, manager, binary, name):
    """Reopen the serialized bytes and compare selected fields, provenance and format."""
    kind, language, single = spec
    headers = response["headers"]
    agreement = kind in ("TW_TOP_UP", "TW_TERMS")
    check(response["isBase64Encoded"] == binary, "Gateway binary flag mismatch")
    obj = None if binary else json.loads(response["body"])
    header = "x-signature-coordinates-base64"
    check((header in headers) == agreement, "Unexpected signing header state")
    if agreement:
        areas = json.loads(b64decode(headers[header], validate=True).decode("utf-8"))
    if binary:
        encoded = response["body"]
    elif agreement:
        check(set(obj) == {"base64Data", "coordinates"}, "Unexpected agreement envelope")
        encoded = obj["base64Data"]
        check(areas == obj["coordinates"], "Signing header and JSON coordinates differ")
    else:
        encoded = obj["pdfBase64"]
    data = b64decode(encoded, validate=True)
    check(
        headers["content-type"].startswith(
            "application/pdf" if binary else "application/json"
        ),
        "Content type mismatch",
    )
    check(
        audit["outcome"] == "SUCCESS"
        and audit["form_type"] == kind
        and audit["language"] == language,
        "Wrong document",
    )
    check(
        audit["pdf_sha256"] == headers["x-pdf-sha256"] == sha256(data).hexdigest(),
        "PDF digest mismatch",
    )
    master, mapping, approval = manager.paths(*spec)
    for label, path in (("template", master), ("mapping", mapping)):
        check(
            audit[label + "_sha256"]
            == headers["x-" + label + "-sha256"]
            == sha256(path.read_bytes()).hexdigest(),
            "Edition mismatch",
        )
    check(
        audit["approval_sha256"]
        == (sha256(approval.read_bytes()).hexdigest() if approval.exists() else None),
        "Receipt mismatch",
    )
    with pdf.open(stream=data, filetype="pdf") as doc:
        check(
            data.startswith(b"%PDF-")
            and not doc.is_repaired
            and not doc.needs_pass
            and len(doc) > 0,
            "Unreadable PDF",
        )
        check(
            audit["page_count"] == len(doc)
            and audit["size_bytes"] == len(data) <= 1048576,
            "Wrong size",
        )
        if agreement:
            check(isinstance(areas, list) and len(areas) == 2, "Expected two eSign areas")
            for area in areas:
                check(
                    set(area) == {"pageNumber", "llx", "lly", "urx", "ury"}
                    and all(type(v) is int for v in area.values())
                    and 1 <= area["pageNumber"] <= len(doc),
                    "Invalid eSign coordinates",
                )
                page = doc[area["pageNumber"] - 1]
                rect = pdf.Rect(area["llx"], area["lly"], area["urx"], area["ury"])
                box = rect * page.transformation_matrix
                check(
                    page.rect.contains(box) and not box.is_empty
                    and page.search_for("Authorised Signatory/ies")
                    and min(page.get_pixmap(clip=box).samples) == 255,
                    "Invalid eSign target",
                )
            check(areas[0]["pageNumber"] < areas[1]["pageNumber"], "Wrong eSign order")
        elif obj is not None:
            check(
                obj["pageCount"] == len(doc)
                and obj["sizeBytes"] == len(data)
                and obj["language"] == language,
                "Base64 metadata mismatch",
            )
        text = " ".join(" ".join(p.get_text() for p in doc).split())
        check(name in text, "Missing fixture borrower")
        if kind == "TW_APPLICATION_FORM":
            check(("Kiran Sen" in text) == (not single), "Wrong co-applicant")
        elif kind in ("TW_TOP_UP", "TW_TERMS"):
            for page in doc:
                check(
                    name in " ".join(page.get_text(clip=(24, 786, 190, 837)).split()),
                    "Missing consent footer",
                )
        return len(doc), data


def run(bundle, report):
    """Use the development audit database for synthetic evidence only. Never mint approvals."""
    os.environ.clear()
    os.environ.update(
        APP_ENV="development",
        PDF_API_KEY=secrets.token_hex(32),
        PDF_AUDIT_ENABLED="1",
        PDF_AUDIT_HMAC_KEY=secrets.token_hex(32),
        PDF_AUDIT_DB=str(bundle.parent / "events.db"),
        PDF_SERVICE_RELEASE=report["sha256"],
    )
    sys.path.insert(0, str(bundle))
    import lambda_handler
    from main import app
    import pymupdf
    from botocore.session import get_session

    check(
        "IfNoneMatch"
        in get_session()
        .get_service_model("s3")
        .operation_model("PutObject")
        .input_shape.members,
        "Incompatible packaged SDK",
    )
    invoke = lambda_handler.handler
    check(
        invoke(gateway("/health", auth=False), None)["statusCode"] == 200,
        "Unhealthy package",
    )
    check(
        invoke(gateway("/ready", auth=False), None)["statusCode"] == 401,
        "Unprotected readiness",
    )
    check(invoke(gateway("/ready"), None)["statusCode"] == 200, "Package unavailable")
    manager = app.state.templates
    exercise(invoke, manager, report, pymupdf)


def exercise(invoke, manager, report, pymupdf, pdf_dir=None):
    """Use the same checks for direct adapter calls and isolated AWS runtime invocations."""
    from services.resource_monitor import is_test_receipt

    editions = {
        (kind, language, single)
        for kind, _, single, _ in CASES
        for language in REGIONAL
    }
    check(set(manager.versions) == editions, "Unexpected template inventory")
    routes = [(True, "/generate-pdf"), (False, "/generate-pdf-base64")]
    report["english_rejections"] = []
    seen = set()
    review = []
    with closing(sqlite3.connect(os.environ["PDF_AUDIT_DB"])) as db:
        for kind, fixture, single, name in CASES:
            annexure = kind in ("TW_TERMS", "TW_TOP_UP")
            if annexure:
                body = json.loads((FIXTURES / (fixture + ".json")).read_bytes())
                body["metadata"]["PreferredLanguage"] = "English"
                for rest, route in routes:
                    response = invoke(gateway(route, body, rest=rest), None)
                    check(
                        response["statusCode"] == 422
                        and not response.get("isBase64Encoded")
                        and json.loads(response["body"])["errorCode"] == "UNSUPPORTED_LANGUAGE"
                        and {"pdfBase64", "base64Data", "coordinates"}.isdisjoint(json.loads(response["body"])),
                        f"Incorrect English rejection for {kind} on {route}",
                    )
                    check(
                        audit_record(db, response, seen)["outcome"] == "ERROR",
                        "Incorrect language rejection record",
                    )
                    report["english_rejections"].append(dict(
                        document=kind, route=route, http_status=response["statusCode"],
                        error_code=json.loads(response["body"])["errorCode"],
                    ))
            for language in REGIONAL:
                spec = kind, language, single
                body = json.loads((FIXTURES / (fixture + ".json")).read_bytes())
                if annexure:
                    body["metadata"]["PreferredLanguage"] = language
                if kind == "TW_APPLICATION_FORM":
                    body["requestMetadata"]["hasCoApplicant"] = not single
                master, mapping, approval = manager.paths(*spec)
                if (
                    not approval.exists()
                    or is_test_receipt(json.loads(approval.read_bytes()))
                ):
                    report["pending_approvals"].append(approval.name)
                for rest, route in routes:
                    event = gateway(
                        route, body, None if annexure else language, rest=rest
                    )
                    response = invoke(event, None)
                    check(
                        response["statusCode"] == 200,
                        f"Generation failed for {spec} on {route}",
                    )
                    audit = audit_record(db, response, seen)
                    check(
                        audit["payload_hmac"]
                        == hmac.digest(
                            os.environ["PDF_AUDIT_HMAC_KEY"].encode(),
                            event["body"].encode(),
                            "sha256",
                        ).hex(),
                        "Input mismatch",
                    )
                    pages, data = verify_pdf(
                        pymupdf, response, audit, spec, manager, route == "/generate-pdf", name
                    )
                    if pdf_dir and rest:
                        variant = (
                            "_single"
                            if single
                            else "_joint"
                            if kind == "TW_APPLICATION_FORM"
                            else ""
                        )
                        name_on_disk = f"{kind}{variant}_{language}.pdf"
                        (pdf_dir / name_on_disk).write_bytes(data)
                        review.append(dict(
                            document=kind, variant=variant.lstrip("_"), language=language,
                            status="PENDING" if approval.name in report["pending_approvals"] else "RECEIPT_PRESENT",
                            sample="pdf/" + name_on_disk, pages=pages,
                            sample_sha256=audit["pdf_sha256"],
                            template=str(master.relative_to(manager.root)),
                            template_sha256=audit["template_sha256"],
                            mapping=str(mapping.relative_to(manager.root)),
                            mapping_sha256=audit["mapping_sha256"],
                            receipt_path=str(approval.relative_to(manager.root)),
                            reviewer="", decision="", ticket="", expires_at="",
                        ))
                    report["passed"].append(
                        dict(
                            document=kind,
                            language=language,
                            applicant_only=single,
                            route=route,
                            pages=pages,
                        )
                    )
                    if annexure:
                        invalid = invoke(
                            gateway(route, {"metadata": body["metadata"]}, rest=rest),
                            None,
                        )
                        check(
                            invalid["statusCode"] == 422
                            and {"pdfBase64", "base64Data", "coordinates"}.isdisjoint(json.loads(invalid["body"])),
                            "Incomplete agreement issued",
                        )
                        check(
                            audit_record(db, invalid, seen)["outcome"] == "ERROR",
                            "Incorrect rejection record",
                        )
                        report["rejections"] += 1
    check(
        len(report["passed"]) == len(editions) * len(routes)
        and report["rejections"] == 2 * len(REGIONAL) * len(routes)
        and len(report["english_rejections"]) == 2 * len(routes),
        "Incomplete matrix",
    )
    report["signed_traces"] = len(seen)
    if pdf_dir:
        check(len(review) == len({r["receipt_path"] for r in review}) == len(editions),
              "Incomplete template review inventory")
        with (pdf_dir.parent / "review.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(review[0]))
            writer.writeheader()
            writer.writerows(review)


def main():
    """Run the isolated matrix, optionally failing the release gate on missing approvals."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--require-approvals", action="store_true")
    args = parser.parse_args()
    check(
        sys.flags.isolated and sys.flags.no_site and sys.version_info[:2] == (3, 12),
        "Run with Python 3.12 -I -S",
    )
    report = dict(
        sha256=sha256(args.zip.read_bytes()).hexdigest(),
        mode="local synthetic",
        passed=[],
        rejections=0,
        pending_approvals=[],
    )
    try:
        with TemporaryDirectory() as temp:
            bundle = Path(temp) / "bundle"
            with ZipFile(args.zip) as archive:
                check(archive.testzip() is None, "Corrupt Lambda archive")
                check(
                    len(archive.namelist()) == len(set(archive.namelist())),
                    "Duplicate ZIP member",
                )
                for item in archive.infolist():
                    path = Path(item.filename)
                    check(
                        not path.is_absolute()
                        and ".." not in path.parts
                        and not path.name.startswith(".env")
                        and path.parts[0] not in {"tests", "output", ".git", "dist"},
                        "Unexpected file in Lambda ZIP",
                    )
                archive.extractall(bundle)
                report["inventory"] = [
                    {
                        "file": name,
                        "sha256": sha256((bundle / name).read_bytes()).hexdigest(),
                    }
                    for name in sorted(archive.namelist())
                    if name.endswith((".pdf", ".ttf", ".py", ".so"))
                    or ".so." in name
                    or name.startswith("config/")
                    or "LICENSE" in name.upper()
                ]
            run(bundle, report)
    finally:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    print(
        f"{len(report['passed'])} PDFs, {report['rejections']} incomplete requests rejected, "
        f"{len(report['english_rejections'])} English requests rejected, "
        f"{len(report['pending_approvals'])} approvals pending"
    )
    if args.require_approvals:
        check(
            not report["pending_approvals"],
            "Release blocked by missing or test-only receipts",
        )


if __name__ == "__main__":
    main()
