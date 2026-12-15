"""Run from the Gunicorn host on Linux. Only aggregate metrics are printed."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import io
import json
import os
from pathlib import Path
import time
from http.client import HTTPConnection
import re

from PIL import Image

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures"


def bodies():
    """Build application and KFS requests from local test fixtures."""
    application = json.loads((FIXTURES / "application-full.json").read_bytes())
    application["requestMetadata"]["hasCoApplicant"] = True
    photo = io.BytesIO()
    Image.effect_noise((360, 480), 32).convert("RGB").save(photo, "JPEG", quality=80)
    for person in (application["applicant"], application["coApplicant"]["applicant"]):
        person["photo"].update(
            data=base64.b64encode(photo.getvalue()).decode(),
            contentType="image/jpeg",
            fileName="synthetic.jpg",
        )
    kfs = json.loads((FIXTURES / "kfs.json").read_bytes())
    schedule = kfs["repaymentSchedule"]
    rows = []
    for i in range(120):
        month = 11 + i
        rows.append(
            dict(
                installmentNumber=i + 1,
                dueDate=date(2026 + month // 12, month % 12 + 1, 4).isoformat(),
                openingPrincipal=120000 - 1000 * i,
                principalAmount=1000,
                interestAmount=10,
                installmentAmount=1010,
            )
        )
    schedule.update(
        totalInstallments=120,
        totalPrincipal=120000,
        totalInterest=1200,
        totalRepayment=121200,
        installments=rows,
    )
    kfs["applicationDetails"].update(
        initialRequestedLoanAmount=120000,
        requiredLoanAmount=120000,
        approvedLoanAmount=120000,
        requiredLoanTenureMonths=120,
    )
    kfs["loanDetails"].update(
        loanAmount=120000,
        loanTenureMonths=120,
        netDisbursementAmount=120000,
        totalInterest=1200,
        totalRepaymentAmount=121200,
    )
    kfs["feeAndCharges"].update(totalAmountPayable=121200, netDisbursementAmount=120000)
    return [json.dumps(body).encode() for body in (application, kfs)]


def local_port(url):
    """Accept only a loopback HTTP origin. No DNS, proxy or redirect handling."""
    match = re.fullmatch(
        r"http://(?:127[.]0[.]0[.]1|localhost)(?::([0-9]{1,5}))?/?", url
    )
    if not match or not 1 <= (port := int(match[1] or 80)) <= 65535:
        raise argparse.ArgumentTypeError(
            "Use http://127.0.0.1:PORT or http://localhost:PORT"
        )
    return port


def send_pdf(port, payload):
    """Submit a loopback request and classify its PDF response or service error."""
    connection = HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        connection.request(
            "POST",
            "/generate-pdf?language=hindi",
            body=payload,
            headers={
                "X-API-Key": os.environ["PDF_API_KEY"],
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        if response.status == 200:
            return "OK" if response.read().startswith(b"%PDF-") else "INVALID_RESPONSE"
        if response.status >= 400:
            try:
                error = json.loads(response.read(65536))
            except (ValueError, UnicodeError):
                error = None
            if isinstance(error, dict) and isinstance(error.get("errorCode"), str):
                return error["errorCode"]
        return f"HTTP_{response.status}"
    finally:
        connection.close()


def main():
    """Run the requested local workload and summarize the results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url", dest="port", type=local_port, default="http://127.0.0.1:8000"
    )
    parser.add_argument("--master-pid", type=int, required=True)
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--clients", type=int, default=2)
    args = parser.parse_args()
    if args.requests < 2 or args.clients < 1:
        parser.error("Use at least two requests and one client.")
    children = Path(f"/proc/{args.master_pid}/task/{args.master_pid}/children")
    if not children.read_text().split():
        parser.error("Gunicorn master has no local workers.")
    data = bodies()

    def send(index):
        """Alternate between the two document types by request index."""
        return send_pdf(args.port, data[index % 2])

    peaks = {}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.clients) as pool:
        jobs = [pool.submit(send, i) for i in range(args.requests)]
        while not all(job.done() for job in jobs):
            for pid in children.read_text().split():
                try:
                    rss = (
                        int(Path(f"/proc/{pid}/statm").read_text().split()[1])
                        * os.sysconf("SC_PAGE_SIZE")
                        / 2**20
                    )
                    peaks[pid] = max(peaks.get(pid, 0), round(rss, 1))
                except FileNotFoundError:
                    pass
            time.sleep(0.05)
    elapsed = time.monotonic() - started
    results = Counter(job.result() for job in jobs)
    print(
        json.dumps(
            dict(
                results=results,
                requests_per_second=round(args.requests / elapsed, 2),
                pdfs_per_second=round(results["OK"] / elapsed, 2),
                peak_worker_rss_mib=peaks,
            )
        )
    )
    if set(results) - {"OK", "SERVICE_BUSY"} or not results["OK"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
