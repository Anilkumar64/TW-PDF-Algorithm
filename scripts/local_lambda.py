"""Run a local Python 3.12 Lambda ZIP under the official runtime without a Docker daemon."""

import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4
from zipfile import ZipFile

from build_lambda import DEFAULT_ZIP
from lambda_image import DIGEST, Worker, unpack
from verify_lambda import check, exercise, gateway

ROOT = Path(__file__).resolve().parents[1]


def sam_events(work):
    """Ask SAM for REST and HTTP API examples with no AWS profiles or telemetry."""
    local_sam = ROOT / "dist" / ".lambda-local" / "sam-env" / "bin" / "sam"
    sam = str(local_sam) if local_sam.is_file() else shutil.which("sam")
    if not sam:
        raise RuntimeError("Install aws-sam-cli or put its venv on PATH")
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(work),
        SAM_CLI_TELEMETRY="0",
        AWS_EC2_METADATA_DISABLED="true",
        AWS_DEFAULT_REGION="ap-south-1",
        SAM_CLI_DISABLE_UPDATE_CHECK="1",
        LANG="C.UTF-8",
    )

    def call(*args):
        return subprocess.check_output(
            [sam, *args], env=env, cwd=work, timeout=60, text=True
        )

    return call("--version").strip(), {
        rest: json.loads(call("local", "generate-event", "apigateway", event))
        for rest, event in [(True, "aws-proxy"), (False, "http-api-proxy")]
    }


def proxy(blueprints, request):
    """Fill a SAM-generated proxy event from the selected route and synthetic request."""
    rest = "httpMethod" in request
    event = deepcopy(blueprints[rest])
    context = event["requestContext"]
    event.update(request)
    event["requestContext"] = context
    context.update(request["requestContext"], requestId=str(uuid4()))
    event["pathParameters"] = None
    event["stageVariables"] = None
    if rest:
        params = request["queryStringParameters"] or {}
        event["multiValueQueryStringParameters"] = request.get(
            "multiValueQueryStringParameters", {k: [v] for k, v in params.items()}
        )
        event["multiValueHeaders"] = {k: [v] for k, v in request["headers"].items()}
        context.update(
            path=request["path"],
            resourcePath=request["path"],
            httpMethod=request["httpMethod"],
            extendedRequestId=uuid4().hex,
        )
    else:
        from urllib.parse import parse_qsl

        event["queryStringParameters"] = dict(parse_qsl(request["rawQueryString"]))
        event["routeKey"] = context["routeKey"] = (
            context["http"]["method"] + " " + event["rawPath"]
        )
        event.pop("cookies", None)
        context.pop("authorizer", None)
        context.pop("authentication", None)
    return event


def environment(image, digest):
    """Make a fresh credential pair and use only the current worker's disposable audit file."""
    return {
        **image,
        "APP_ENV": "development",
        "AWS_REGION": "ap-south-1",
        "AWS_LAMBDA_FUNCTION_NAME": "tw-pdf-local",
        "AWS_LAMBDA_FUNCTION_TIMEOUT": "30",
        "AWS_EC2_METADATA_DISABLED": "true",
        "PDF_API_KEY": secrets.token_hex(32),
        "PDF_AUDIT_ENABLED": "1",
        "PDF_AUDIT_DB": "/tmp/events.db",
        "PDF_AUDIT_HMAC_KEY": secrets.token_hex(32),
        "HEALTH_REFRESH_SECONDS": "5",
        "PDF_SERVICE_RELEASE": digest,
        "REQUIRE_TEMPLATE_APPROVAL": "0",
    }


def expect_completion(expected, event, response):
    """Match each generation response to its own completion log, excluding GET probes."""
    context = event["requestContext"]
    method = event.get("httpMethod") or context["http"]["method"]
    if method != "POST":
        return
    trace = response["headers"]["x-trace-id"]
    check(trace and trace not in expected, "Missing or duplicate response trace")
    status = response["statusCode"]
    expected[trace] = (
        context.get("extendedRequestId") or context["requestId"],
        status,
        None if status == 200 else json.loads(response["body"])["errorCode"],
        status == 200,
    )


def verify_completions(expected, entries):
    """Catch missing, extra, duplicated and mismatched events across all workers."""
    actual = {
        entry["trace_id"]: (
            entry["gateway_id"], entry["http_status"], entry["error_code"], entry["commit_confirmed"]
        )
        for entry in entries
    }
    check(len(actual) == len(entries), "Duplicate completion trace")
    check(
        actual == expected,
        f"Completion mismatch: {len(expected)} expected, {len(actual)} logged, "
        f"{len(expected.keys() - actual.keys())} missing, {len(actual.keys() - expected.keys())} extra",
    )


def matrix(worker, templates, config, bundle, output, report, expected):
    """Test all editions from the actual RIE process. Use the extracted map as a reference."""
    sys.path.insert(0, str(bundle))
    import pymupdf
    from services.template_manager import TemplateManager

    os.environ.update(
        PDF_API_KEY=config["PDF_API_KEY"],
        PDF_AUDIT_HMAC_KEY=config["PDF_AUDIT_HMAC_KEY"],
        PDF_AUDIT_DB=str(worker.scratch / "events.db"),
        REQUIRE_TEMPLATE_APPROVAL="0",
    )
    manager = TemplateManager(bundle)
    manager.preload()

    def invoke(event, _context):
        started = monotonic()
        request = proxy(templates, event)
        result = worker.send(request)
        check("statusCode" in result, "Lambda runtime failed")
        expect_completion(expected, request, result)
        report["requests"].append(
            dict(
                route=event.get("rawPath", event.get("path")),
                status=result["statusCode"],
                gateway="HTTPv2" if "rawPath" in event else "REST",
                ms=round(1000 * (monotonic() - started), 1),
            )
        )
        if len(report["requests"]) % 20 == 0:
            print("Invocations", len(report["requests"]), flush=True)
        return result

    check(
        invoke(gateway("/health", auth=False), None)["statusCode"] == 200, "Unhealthy"
    )
    check(
        invoke(gateway("/ready", auth=False), None)["statusCode"] == 401,
        "Unprotected readiness",
    )
    check(invoke(gateway("/ready"), None)["statusCode"] == 200, "Package unavailable")
    (output / "pdf").mkdir()
    exercise(invoke, manager, report, pymupdf, output / "pdf")
    print(
        len(report["passed"]),
        "PDFs validated,",
        report["signed_traces"],
        "signed audit traces",
        flush=True,
    )


def controls(worker, templates, report, expected):
    """Check auth, bounded input, warm recovery and a blocked audit write on actual HTTP invocations."""
    import sqlite3
    import time
    from verify_lambda import FIXTURES

    payload = json.loads((FIXTURES / "kfs.json").read_bytes())
    good = gateway("/generate-pdf", payload, "hindi", rest=True)
    cases = report["controls"] = {}

    def expect(label, event, status):
        request = proxy(templates, event)
        result = worker.send(request)
        check(result.get("statusCode") == status, f"Unexpected {label} result")
        expect_completion(expected, request, result)
        row = cases[label] = {"status": status}
        if status >= 400:
            check(
                not result["isBase64Encoded"] and "pdfBase64" not in result["body"],
                "Error leaked PDF",
            )
            decoded = json.loads(result["body"])
            row["error"] = decoded.get("errorCode") or decoded.get("reasons")
        return result

    for route in ["/generate-pdf", "/generate-pdf-base64"]:
        event = gateway(route, payload, "hindi", auth=False)
        expect(route + " missing API key", event, 401)
        event["headers"]["x-api-key"] = "incorrect"
        expect(route + " wrong API key", event, 401)
        for fixture in ("kfs", "application-full"):
            body = json.loads((FIXTURES / (fixture + ".json")).read_bytes())
            for rest in (True, False):
                conflict = gateway(route, body, "telugu", rest=rest)
                if rest:
                    conflict["multiValueQueryStringParameters"] = {"language": ["hindi", "telugu"]}
                else:
                    conflict["rawQueryString"] = "language=telugu&language=hindi"
                label = f"{route} {fixture} conflicting languages {'REST' if rest else 'HTTPv2'}"
                expect(label, conflict, 422)
                check(cases[label]["error"] == "UNSUPPORTED_LANGUAGE", "Wrong language error")
    expect("invalid JSON", dict(good, body='{"metadata": '), 422)
    expect("oversize", dict(good, body=" " * (1024**2 + 1)), 413)
    expect("unsupported English KFS", gateway("/generate-pdf", payload, "english"), 422)
    with closing(sqlite3.connect(worker.scratch / "events.db")) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            failure = expect("blocked audit", good, 500)
            check(
                json.loads(failure["body"])["errorCode"] == "AUDIT_WRITE_FAILED",
                "Unexpected audit failure",
            )
            time.sleep(5.1)
            expect("health during audit fault", gateway("/health", auth=False), 503)
        finally:
            db.rollback()
    time.sleep(5.1)
    expect("recovered readiness", gateway("/ready"), 200)
    expect("recovered generation", good, 200)


def isolation(root, bundle, work, config, templates, report, expected):
    """Force a short deadline, enforce real receipts and race four independent Lambda sandboxes."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from verify_lambda import FIXTURES, CASES, verify_pdf, audit_record
    import pymupdf
    from services.template_manager import TemplateManager

    sample = proxy(
        templates,
        gateway(
            "/generate-pdf", json.loads((FIXTURES / "kfs.json").read_bytes()), "hindi"
        ),
    )
    with closing(
        Worker(
            root,
            bundle,
            work / "deadline",
            dict(config, AWS_LAMBDA_FUNCTION_TIMEOUT="1"),
        )
    ) as worker:
        result = worker.send(sample)
    timed_out = "Reset initiated: Timeout" in (work / "deadline.log").read_text()
    handled = result.get("statusCode") == 504 and "GENERATION_TIMEOUT" in result.get(
        "body", ""
    )
    check(
        handled and not timed_out and "pdfBase64" not in result["body"],
        "Short deadline did not withhold PDF",
    )
    report["deadline"] = {
        "seconds": 1,
        "emulator_timeout": timed_out,
        "application_504": handled,
    }
    manager = TemplateManager(bundle)
    receipt = manager.paths("TW_KFS", "hindi", False)[2]
    with closing(
        Worker(
            root, bundle, work / "approval", dict(config, REQUIRE_TEMPLATE_APPROVAL="1")
        )
    ) as worker:
        result = worker.send(sample)
        expect_completion(expected, sample, result)
        status = result["statusCode"]
        report["approval_mode"] = status
        check(
            status == (200 if receipt.exists() else 409),
            "Approval enforcement mismatch",
        )
    with closing(
        Worker(root, bundle, work / "production", dict(config, APP_ENV="production"))
    ) as worker:
        result = worker.send(sample)
    check(
        result.get("runtime_error") == "RuntimeError"
        and "CONFIG_INVALID" in (work / "production.log").read_text(),
        "Production must refuse disposable storage",
    )
    report["production_sqlite"] = "startup rejected"
    master = manager.paths("TW_KFS", "hindi", False)[0]
    damaged = work / "damaged.pdf"
    damaged.write_bytes(b"unreadable test copy")
    with closing(
        Worker(
            root,
            bundle,
            work / "damaged",
            config,
            mounts=[(damaged, "/var/task/" + master.relative_to(bundle).as_posix())],
        )
    ) as worker:
        outcome = worker.send(sample)
        check(outcome.get("statusCode") == 409, "Damaged template released")
        expect_completion(expected, sample, outcome)
        report["damaged_template"] = json.loads(outcome["body"])["errorCode"]
    report["concurrent"] = []
    seen = set()
    with ExitStack() as stack, ThreadPoolExecutor(4) as pool:
        workers = [
            stack.enter_context(
                closing(Worker(root, bundle, work / f"parallel-{n}", config))
            )
            for n in range(4)
        ]
        for turn in range(4):
            jobs = []
            for index, worker in enumerate(workers):
                case = (turn + index) % 4
                kind, fixture, single, name = CASES[
                    [0, 1 if turn % 2 == 0 else 2, 3, 4][case]
                ]
                body = json.loads((FIXTURES / (fixture + ".json")).read_bytes())
                language = ["telugu", "hindi", "bengali", "malayalam"][index]
                annex = kind in {"TW_TERMS", "TW_TOP_UP"}
                if annex:
                    body["metadata"]["PreferredLanguage"] = language
                if kind == "TW_APPLICATION_FORM":
                    body["requestMetadata"]["hasCoApplicant"] = not single
                rest = turn % 2 == 0
                event = proxy(
                    templates,
                    gateway(
                        "/generate-pdf" if rest else "/generate-pdf-base64",
                        body,
                        None if annex else language,
                        rest=rest,
                    ),
                )
                jobs.append((worker, (kind, language, single), name, event))
            started = monotonic()
            futures = [pool.submit(w.send, event) for w, _, _, event in jobs]
            responses = [job.result(timeout=60) for job in futures]
            elapsed = round((monotonic() - started) * 1000, 1)
            for (worker, spec, name, event), r in zip(jobs, responses):
                check(r.get("statusCode") == 200, "Parallel invocation failed")
                expect_completion(expected, event, r)
                with closing(sqlite3.connect(worker.scratch / "events.db")) as db:
                    audit = audit_record(db, r, seen)
                verify_pdf(pymupdf, r, audit, spec, manager, rest, name)
            report["concurrent"].append(
                dict(round=turn + 1, requests=4, elapsed_ms=elapsed)
            )
    check(len(seen) == 16, "Missing parallel traces")
    print("16 parallel requests verified across four workers", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, default=DEFAULT_ZIP)
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Run the optional Postman gateway instead of the suite",
    )
    parser.add_argument(
        "--port", type=int, default=8090, help="Loopback port for --serve"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT.parent
        / "output"
        / "lambda-local"
        / datetime.now().strftime("%Y%m%d-%H%M%S"),
    )
    args = parser.parse_args()
    check(
        sys.version_info[:2] == (3, 12)
        and sys.platform == "linux"
        and os.uname().machine == "x86_64",
        "Requires Python 3.12 on Linux x86_64",
    )
    check(shutil.which("bwrap"), "Requires bubblewrap")
    output = args.output.resolve()
    if not args.serve:
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
    digest = hashlib.sha256(args.zip.read_bytes()).hexdigest()
    report = dict(
        timeout_seconds=30,
        health_interval_seconds=5,
        sha256=digest,
        image="public.ecr.aws/lambda/python@sha256:" + DIGEST,
        mode="local synthetic RIE",
        passed=[],
        rejections=0,
        pending_approvals=[],
        requests=[],
    )
    if not args.serve:
        print("Results", output, flush=True)
    try:
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            report["sam"], templates = sam_events(work)
            root = work / "root"
            bundle = work / "bundle"
            with ZipFile(args.zip) as source:
                source.extractall(bundle)
            config = environment(unpack(root), digest)
            expected = {}
            with closing(Worker(root, bundle, work / "matrix", config)) as worker:
                report["runtime"] = worker.info
                if args.serve:
                    from lambda_postman import serve

                    serve(
                        worker,
                        lambda e: proxy(templates, e),
                        config["PDF_API_KEY"],
                        args.port,
                    )
                    return
                matrix(worker, templates, config, bundle, output, report, expected)
                controls(worker, templates, report, expected)
            isolation(root, bundle, work, config, templates, report, expected)
            entries = []
            for log in sorted(work.glob("*.log")):
                raw = log.read_text()
                for item in (
                    config["PDF_API_KEY"],
                    config["PDF_AUDIT_HMAC_KEY"],
                    "Ravi Rao",
                    "Asha Rao",
                    "Asha Devi Rao",
                    "Kiran Sen",
                ):
                    check(item not in raw, "A sensitive test marker was logged")
                for line in raw.splitlines():
                    if '{"event": "pdf_request_completed"' in line:
                        record = json.loads(line[line.index('{"event":') :])
                        check(
                            record.get("invocation_id") and record.get("gateway_id"),
                            "Missing invocation correlation",
                        )
                        entries.append(
                            {
                                key: record[key]
                                for key in (
                                    "trace_id",
                                    "invocation_id",
                                    "gateway_id",
                                    "http_status",
                                    "commit_confirmed",
                                    "error_code",
                                )
                            }
                        )
            report["expected_completion_events"] = len(expected)
            report["completion_events"] = len(entries)
            verify_completions(expected, entries)
            (output / "traces.json").write_text(json.dumps(entries, indent=2) + "\n")
            report["checks_passed"] = True
    finally:
        if not args.serve:
            (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
