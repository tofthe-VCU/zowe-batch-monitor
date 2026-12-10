"""Run Zowe CLI commands and interpret job-related command responses.

The helpers here keep subprocess handling and Zowe response parsing out of the
job orchestration code. They support both JSON output (requested by the CLI
with ``--rfj``) and common plain-text responses.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Optional, Sequence


ZOWE_COMMAND_TIMEOUT_SECONDS = 120


def run_zowe(
    args: Sequence[str],
    timeout: float = ZOWE_COMMAND_TIMEOUT_SECONDS,
) -> str:
    """Execute a Zowe CLI subcommand and return trimmed standard output.

    The executable name is prepended to ``args``. Missing executables, failed
    commands, and timeouts are converted into descriptive ``RuntimeError``
    messages so callers do not need to inspect subprocess internals.
    """
    command = ["zowe.cmd", *args]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Could not find the Zowe CLI executable. Install it and ensure "
            "'zowe' is on PATH."
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(
            f"Zowe command failed ({' '.join(command)}): {detail}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Zowe command timed out after {timeout:g} seconds: {' '.join(command)}"
        ) from exc
    return result.stdout.strip()


def parse_json(output: str) -> Optional[object]:
    """Parse Zowe output as JSON, returning ``None`` for plain text.

    Zowe commands may return human-readable output instead of JSON; returning
    ``None`` lets the field extraction helpers fall back to text parsing.
    """
    try:
        return json.loads(output)
    except (TypeError, ValueError):
        return None


def extract_field(output: str, field_name: str) -> Optional[str]:
    """Find a non-empty string field in a nested Zowe JSON response.

    Dictionary keys are compared case-insensitively while nested dictionaries
    and lists are traversed. Non-string values are ignored.
    """
    payload = parse_json(output)
    if payload is not None:
        pending = [payload]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if (
                        isinstance(key, str)
                        and key.lower() == field_name.lower()
                        and isinstance(value, str)
                        and value
                    ):
                        return value.strip()
                    pending.append(value)
            elif isinstance(item, list):
                pending.extend(item)
    return None


def extract_job_id(output: str) -> str:
    """Extract a job ID from JSON or plain text, or raise if it is missing."""
    job_id = extract_field(output, "jobid")
    if job_id:
        return job_id
    match = re.search(r"\bJOB[A-Z0-9]+\b", output, re.IGNORECASE)
    if match:
        return match.group(0)
    raise RuntimeError("Could not find a job ID in the submit response.")


def extract_status(output: str) -> str:
    """Extract a job status and normalize it to uppercase.

    JSON is preferred, with a ``status: VALUE`` or ``status=VALUE`` text
    pattern as a fallback.
    """
    status = extract_field(output, "status")
    if status:
        return status.upper()
    match = re.search(
        r"\bstatus\b\s*[:=]\s*([A-Z][A-Z0-9_-]*)",
        output,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).upper()
    raise RuntimeError("Could not find a job status in the status response.")


def extract_retcode(output: str) -> str:
    """Extract the completion code, using ``UNKNOWN`` if Zowe omits it."""
    retcode = extract_field(output, "retcode")
    return retcode if retcode else "UNKNOWN"
