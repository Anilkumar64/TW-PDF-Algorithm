"""Run the isolated Gunicorn matrix and report measured results."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

SERVICE = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("-k", default="")
    opt = parser.parse_args()
    out = (opt.output or Path(tempfile.mkdtemp(prefix="pdf-health-stress-"))).resolve()
    out.mkdir(parents=True, exist_ok=True)
    probe = out / "probe"
    subprocess.run(
        ["go", "build", "-o", probe, SERVICE / "tests/health_stress/probe.go"],
        check=True,
    )
    env = {
        **os.environ,
        "HEALTH_STRESS_OUTPUT": str(out),
        "STRESS_PROBE_BIN": str(probe),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            "tests/health_stress",
            "-k",
            opt.k,
            "--junitxml",
            str(out / "suite.xml"),
        ],
        cwd=SERVICE,
        env=env,
    )
    strict_failures = 0
    rows = [
        "| Scenario | Result | DOWN / UP ms (max) | p50 / p99 / max ms | Previous UP / DOWN during detection | Invalid or wrong after convergence / probes | Health logs |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for case in ElementTree.parse(out / "suite.xml").iter("testcase"):
        name = case.get("name")
        status = (
            "FAIL"
            if any(case.find(k) is not None for k in ("failure", "error"))
            else "SKIP"
            if case.find("skipped") is not None
            else "PASS"
        )
        m = out / name / "metrics.json"
        m = json.loads(m.read_bytes()) if m.exists() else {}

        previous_up = m.get("cached_up_during_detection", 0)
        previous_down = m.get("cached_down_during_recovery", 0)
        if previous_up or previous_down:
            strict_failures += 1
            if status == "PASS":
                status = "PASS timing / FAIL immediate"

        def edge(down):
            """Select transition timings for the requested failure or recovery direction."""
            values = [ms for reasons, ms in m.get("edges", []) if bool(reasons) == down]
            return str(round(max(values), 1)) if values else "—"

        delays = " / ".join(
            str(round(m.get("flood_" + k, m.get(k, 0)), 2))
            for k in ("p50", "p99", "max")
        )
        rows.append(
            f"| {name} | {status} | {edge(True)} / {edge(False)} | {delays} | {previous_up} / {previous_down} | {m.get('wrong', 0) + m.get('flood_wrong', 0)} / {m.get('probes', 0) + m.get('flood_count', 0)} | {m.get('logs', 0)} |"
        )
    table = "\n".join(rows)
    (out / "results.md").write_text(table + "\n")
    print(table, "\nEvidence:", out, flush=True)
    if strict_failures:
        print(f"Immediate-truth gate failed in {strict_failures} measured scenarios.")
    sys.exit(result.returncode or int(bool(strict_failures)))
