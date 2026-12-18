"""Test a trusted release ZIP against offline CloudWatch responses inside AWS Lambda RIE."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import hmac
import json
from math import ceil
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from zipfile import ZipFile

from build_lambda import DEFAULT_ZIP, ROOT
from lambda_image import Worker, DIGEST, unpack
from local_lambda import (
    environment,
    expect_completion,
    proxy,
    sam_events,
    verify_completions,
)
from verify_lambda import CASES, FIXTURES, REGIONAL, check, gateway, verify_pdf


def request(templates, index):
    """Cycle both routes over all 50 editions every 100 calls."""
    kind, fixture, single, name = CASES[index % len(CASES)]
    language = REGIONAL[index // len(CASES) % len(REGIONAL)]
    rest = index // (len(CASES) * len(REGIONAL)) % 2 == 0
    payload = json.loads((FIXTURES / (fixture + ".json")).read_bytes())
    if kind == "TW_APPLICATION_FORM":
        payload["requestMetadata"]["hasCoApplicant"] = not single
    annex = kind in {"TW_TOP_UP", "TW_TERMS"}
    if annex:
        payload["metadata"]["PreferredLanguage"] = language
    path = "/generate-pdf" if rest else "/generate-pdf-base64"
    event = gateway(path, payload, None if annex else language, rest=rest)
    return proxy(templates, event), ((kind, language, single), rest, name)


def timed_send(worker, event):
    start = monotonic()
    response = worker.send(event)
    return response, round((monotonic() - start) * 1000, 2)


def signed_record(worker, response, event, config):
    """Independently verify the event on the wire and its exact request bytes."""
    line = (worker.scratch / "accepted").read_text().splitlines()[-1]
    record = json.loads(line)
    key = config["PDF_AUDIT_HMAC_KEY"].encode()
    mac = record.pop("event_hmac")
    encoded = json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    check(
        hmac.compare_digest(mac, hmac.digest(key, encoded, "sha256").hex()),
        "Bad audit signature",
    )
    check(record["trace_id"] == response["headers"]["x-trace-id"], "Wrong trace")
    check(record["release"] == config["PDF_SERVICE_RELEASE"], "Wrong release")
    check(record["http_status"] == response["statusCode"], "Wrong audit status")
    check(
        record["invocation_id"]
        and record["gateway_id"]
        == (
            event["requestContext"].get("extendedRequestId")
            or event["requestContext"]["requestId"]
        ),
        "Missing invocation or gateway correlation",
    )
    if "payload_hmac" in record:
        check(
            record["payload_hmac"]
            == hmac.digest(key, event["body"].encode(), "sha256").hex(),
            "Wrong payload",
        )
    return record


def run(archive, work, report):
    """A read-only test mount replaces SDK HTTP delivery only inside the isolated workers."""
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    report.update(
        sha256=digest,
        image=DIGEST,
        mode="offline Lambda RIE, simulated CloudWatch Logs HTTP transport",
    )
    root, bundle = work / "root", work / "bundle"
    with ZipFile(archive) as source:
        source.extractall(bundle)
    sys.path.insert(0, str(bundle))
    import pymupdf
    from services.template_manager import TemplateManager

    manager = TemplateManager(bundle)
    report["sam"], templates = sam_events(work)
    config = environment(unpack(root), digest)
    del config["PDF_AUDIT_DB"]
    config.update(
        PYTHONPATH="/opt:/var/task",
        AWS_ACCESS_KEY_ID="LOCALFIXTURE",
        AWS_SECRET_ACCESS_KEY="synthetic",
        PDF_AUDIT_BACKEND="cloudwatch",
        PDF_AUDIT_LOG_GROUP="/tw-pdf/sandbox/audit",
        PDF_AUDIT_LOG_STREAM="issuance",
    )
    os.environ["PDF_API_KEY"] = config["PDF_API_KEY"]
    mounts = [(ROOT / "tests/cloudwatch_transport.py", "/opt/sitecustomize.py")]
    expected, failed, verified = {}, set(), set()
    report["samples"] = []
    report["stages"] = {}

    with ExitStack() as stack:
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=5))
        workers = [
            stack.enter_context(
                closing(Worker(root, bundle, work / str(i), config, mounts=mounts))
            )
            for i in range(5)
        ]
        report["runtime"] = workers[0].info
        for stage, count, concurrency, pause in [
            ("smoke", 10, 1, 0),
            ("load", 100, 2, 0.1),
            ("stress", 200, 5, 0),
        ]:
            start = monotonic()
            timings = []
            for i in range(0, count, concurrency):
                jobs = []
                for j, worker in enumerate(workers[:concurrency]):
                    index = i + j if stage != "smoke" else (i % 5) + (i // 5) * 50
                    event, spec = request(templates, index)
                    jobs.append(
                        (worker, event, spec, pool.submit(timed_send, worker, event))
                    )
                # PyMuPDF verification runs serially outside the independent Lambda processes.
                for worker, event, (spec, rest, name), future in jobs:
                    response, ms = future.result(timeout=60)
                    check(
                        response.get("statusCode") == 200, f"{stage} generation failed"
                    )
                    expect_completion(expected, event, response)
                    audit = signed_record(worker, response, event, config)
                    check("payload_hmac" in audit, "Missing payload fingerprint")
                    verified.add(audit["trace_id"])
                    pages, _ = verify_pdf(
                        pymupdf, response, audit, spec, manager, rest, name
                    )
                    timings.append(ms)
                    report["samples"].append(
                        dict(
                            stage=stage,
                            trace=audit["trace_id"],
                            document=spec[0],
                            language=spec[1],
                            applicant_only=spec[2],
                            route=event.get("path") or event["rawPath"],
                            ms=ms,
                            pages=pages,
                            size=audit["size_bytes"],
                            sha256=audit["pdf_sha256"],
                        )
                    )
                if pause:
                    sleep(pause)
                if (i + concurrency) % 50 == 0:
                    print(stage, i + concurrency, flush=True)
            elapsed = monotonic() - start
            timings.sort()
            report["stages"][stage] = dict(
                workers=concurrency,
                verified=len(timings),
                elapsed_s=round(elapsed, 2),
                verified_per_second=round(count / elapsed, 2),
                pause_after_batch_s=pause,
                p50_ms=timings[ceil(count * 0.5) - 1],
                p95_ms=timings[ceil(count * 0.95) - 1],
                max_ms=timings[-1],
            )
            print(stage, report["stages"][stage], flush=True)

        worker = workers[0]
        flag = worker.scratch / "fault"

        def status(event, want):
            result = worker.send(event)
            check(result.get("statusCode") == want, f"Expected HTTP {want}")
            expect_completion(expected, event, result)
            return result

        report["faults"] = []
        for fault in ("denied", "rejected", "timeout"):
            flag.write_text(fault)
            event, _ = request(templates, 2)
            response = status(event, 500)
            failed.add(response["headers"]["x-trace-id"])
            check(
                not response["isBase64Encoded"]
                and json.loads(response["body"])["errorCode"] == "AUDIT_WRITE_FAILED"
                and "pdfBase64" not in response["body"]
                and "base64Data" not in response["body"],
                "PDF released during audit failure",
            )
            status(proxy(templates, gateway("/ready")), 503)
            flag.unlink()
            event, (spec, rest, name) = request(templates, 52)
            response = status(event, 200)
            audit = signed_record(worker, response, event, config)
            verified.add(audit["trace_id"])
            verify_pdf(pymupdf, response, audit, spec, manager, rest, name)
            status(proxy(templates, gateway("/ready")), 200)
            report["faults"].append(
                dict(fault=fault, withheld=500, readiness=503, recovered=200)
            )
        for code, auth in [(401, False), (422, True)]:
            event = proxy(templates, gateway("/generate-pdf", {}, "hindi", auth=auth))
            record = signed_record(worker, status(event, code), event, config)
            check(record["outcome"] == "ERROR", "Expected signed rejection")
            verified.add(record["trace_id"])

    entries, attempts, accepted = [], [], []
    for worker in workers:
        scratch = worker.scratch
        raw = scratch.with_suffix(".log").read_text()
        messages = (scratch / "accepted").read_text()
        for marker in [
            config["PDF_API_KEY"],
            config["PDF_AUDIT_HMAC_KEY"],
            "Ravi Rao",
            "Asha Devi Rao",
            "Asha Rao",
            "Kiran Sen",
            "synthetic-denial",
        ]:
            check(marker not in raw + messages, "Sensitive marker in logs")
        attempts.extend((scratch / "attempts").read_text().splitlines())
        accepted.extend(json.loads(line)["trace_id"] for line in messages.splitlines())
        for line in raw.splitlines():
            if '{"event": "pdf_request_completed"' in line:
                entries.append(json.loads(line[line.index('{"event":') :]))
    verify_completions(expected, entries)
    check(
        len(attempts) == len(expected) and set(attempts) == expected.keys(),
        "Missing or repeated write",
    )
    check(
        len(accepted) == len(verified)
        and set(accepted) == verified == expected.keys() - failed,
        "Missing, duplicate or unexpected signed event",
    )
    report.update(
        completions=len(entries),
        accepted_verified=len(accepted),
        simulated_failed_writes=len(failed),
        checks_passed=True,
    )
    print(
        "Verified",
        len(accepted),
        "accepted records and",
        len(failed),
        "simulated failures",
        flush=True,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, default=DEFAULT_ZIP)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = {"checks_passed": False}
    try:
        with TemporaryDirectory() as tmp:
            run(args.zip, Path(tmp), report)
    finally:
        args.report.write_text(json.dumps(report, indent=2) + "\n")
