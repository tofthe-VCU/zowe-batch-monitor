"""Command-line entry point for submitting and reporting on z/OS JCL jobs.

Target validation lives in :mod:`target_validation`, and Zowe CLI operations
and response parsing live in :mod:`zowe_client`. This module coordinates the
job lifecycle, concurrent batch execution, and report generation.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional, TypedDict

from target_validation import resolve_job_target
from zowe_client import (
    ZOWE_COMMAND_TIMEOUT_SECONDS,
    extract_job_id,
    extract_retcode,
    extract_status,
    run_zowe,
)


class JobResult(TypedDict):
    """Fields recorded for each requested job in the pipeline report."""

    job_target: str
    job_id: str
    status: str
    retcode: str


TERMINAL_STATUSES = {"OUTPUT", "COMPLETED"}
POLL_INTERVAL_SECONDS = 5
DEFAULT_JOB_TIMEOUT_SECONDS = 3600
DEFAULT_MAX_WORKERS = 4


def positive_int(value: str) -> int:
    """Convert an argparse value to an integer greater than zero.

    Invalid text and values below one are reported as user-friendly command
    line errors rather than uncaught conversion or range errors.
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def positive_float(value: str) -> float:
    """Convert an argparse value to a finite, positive number of seconds.

    Text, zero, negative values, infinity, and NaN are rejected with an
    argparse validation error.
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return parsed


def process_job(
    job_target: str,
    job_timeout_seconds: float,
) -> JobResult:
    """Run the complete lifecycle for one submitted job.

    This function resolves the target, submits it locally or as a dataset,
    polls until a terminal status or timeout, downloads JES spool output,
    writes ``completion_status.txt``, and returns a dictionary used by the
    aggregate pipeline report.
    """
    target_type, resolved_target = resolve_job_target(job_target)

    if target_type == "dataset":
        print(f"-> Submitting mainframe dataset: {resolved_target}")
        submit_output = run_zowe(
            ["jobs", "submit", "data-set", str(resolved_target), "--rfj"]
        )
    else:
        print(f"-> Submitting local file: {resolved_target}")
        submit_output = run_zowe(
            ["jobs", "submit", "local-file", str(resolved_target), "--rfj"]
        )

    job_id = extract_job_id(submit_output)
    print(f"[{job_id}] Submitted successfully.")

    deadline = time.monotonic() + job_timeout_seconds
    status = "UNKNOWN"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Job {job_id} for {job_target} did not complete within "
                f"{job_timeout_seconds:g} seconds (last status: {status})."
            )
        status_output = run_zowe(
            ["jobs", "view", "job-status-by-jobid", job_id, "--rfj"],
            timeout=min(ZOWE_COMMAND_TIMEOUT_SECONDS, remaining),
        )
        status = extract_status(status_output)
        if status in TERMINAL_STATUSES:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Job {job_id} for {job_target} did not complete within "
                f"{job_timeout_seconds:g} seconds (last status: {status})."
            )
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))

    # Get final return code
    retcode = extract_retcode(status_output)
    print(
        f"[{job_id}] Status: {status} | "
        f"Completion Code: {retcode} - Downloading spool..."
    )

    # Download spool directly into the "output" directory
    run_zowe(["jobs", "download", "output", job_id, "-d", "output"])
    print(f"[{job_id}] Spool downloaded successfully into output/{job_id}")

    # Generate individual job status file inside the downloaded spool folder
    job_dir = Path("output") / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    status_file = job_dir / "completion_status.txt"

    success_flag = (
        "SUCCESS"
        if status in TERMINAL_STATUSES and retcode == "CC 0000"
        else "ATTENTION/FAILED"
    )
    with open(status_file, "w", encoding="utf-8") as f:
        f.write("========================================\n")
        f.write(f"JOB TARGET:  {resolved_target}\n")
        f.write(f"JOB ID:      {job_id}\n")
        f.write(f"STATUS:      {status}\n")
        f.write(f"RETURN CODE: {retcode} ({success_flag})\n")
        f.write("========================================\n")

    return {
        "job_target": str(resolved_target),
        "job_id": job_id,
        "status": status,
        "retcode": retcode,
    }


def main() -> int:
    """Configure the command-line interface and run the requested job batch.

    Arguments are parsed, the output directory is prepared, and worker threads
    are started with a capped concurrency level. Results are collected in
    original input order, written to ``pipeline_report.txt``, and converted
    into a process exit code of one for any failure or unsuccessful return
    code.
    """
    parser = argparse.ArgumentParser(
        description="Submit multiple JCL files or datasets concurrently."
    )
    parser.add_argument(
        "jobs",
        nargs="+",
        help=(
            "Local JCL files (checked in current dir and ./test_jobs) or mainframe "
            "datasets. Use 'file:' or 'dsn:' to force a target type."
        ),
    )
    parser.add_argument(
        "--max-workers",
        type=positive_int,
        default=DEFAULT_MAX_WORKERS,
        help=f"Maximum jobs to run concurrently (default: {DEFAULT_MAX_WORKERS})",
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=DEFAULT_JOB_TIMEOUT_SECONDS,
        help=(
            "Maximum seconds to wait for each submitted job to finish "
            f"(default: {DEFAULT_JOB_TIMEOUT_SECONDS})"
        ),
    )
    args = parser.parse_args()

    print(f"Starting pipeline for {len(args.jobs)} job(s)...")

    # Prepare the shared output directory used for every downloaded spool.
    output_dir = Path("output")
    output_dir.mkdir(parents=True, exist_ok=True)

    results: list[Optional[JobResult]] = [None] * len(args.jobs)
    max_workers = min(args.max_workers, len(args.jobs))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(process_job, job, args.timeout): (index, job)
            for index, job in enumerate(args.jobs)
        }

        for future in as_completed(futures):
            index, job_target = futures[future]
            try:
                results[index] = future.result()
            except (
                RuntimeError,
                TimeoutError,
                ValueError,
                FileNotFoundError,
                OSError,
            ) as exc:
                print(f"Job {job_target} failed: {exc}", file=sys.stderr)
                results[index] = {
                    "job_target": str(job_target),
                    "job_id": "N/A",
                    "status": "FAILED",
                    "retcode": str(exc),
                }

    # Generate the Master Pipeline Report inside the "output" directory
    report_file = output_dir / "pipeline_report.txt"
    with open(report_file, "w", encoding="utf-8") as f:
        f.write("========================================\n")
        f.write("      CI/CD PIPELINE EXECUTION REPORT   \n")
        f.write("========================================\n\n")
        for res in results:
            if res is None:
                continue
            success_flag = (
                "SUCCESS"
                if res["status"] in TERMINAL_STATUSES and res["retcode"] == "CC 0000"
                else "ATTENTION/FAILED"
            )
            f.write(f"Target:      {res['job_target']}\n")
            f.write(f"Job ID:      {res['job_id']}\n")
            f.write(f"Status:      {res['status']}\n")
            f.write(f"Return Code: {res['retcode']} ({success_flag})\n")
            f.write("-" * 40 + "\n")

    print(f"\nPipeline complete. Execution summary saved to {report_file.resolve()}")
    return int(
        any(
            res is not None
            and (
                res["status"] not in TERMINAL_STATUSES
                or res["retcode"] != "CC 0000"
            )
            for res in results
        )
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
