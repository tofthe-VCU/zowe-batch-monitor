"""Resolve command-line job targets to local files or z/OS datasets.

This module contains the naming rules and filesystem checks used by the job
runner. It has no Zowe dependencies, so target validation can be reused or
tested independently of job submission.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, Tuple, Union


TargetType = Literal["dataset", "file"]
ResolvedTarget = Union[str, Path]
DEFAULT_LOCAL_JCL_DIRS = (Path("test_jobs"),)

# Matches sequential datasets and partitioned dataset members.
# Examples: HLQ.QUAL2.QUAL3 and HLQ.PDS(MEMBER)
ZOS_DATASET_PATTERN = re.compile(
    r"[A-Z@#$][A-Z0-9@#$]{0,7}"
    r"(?:\.[A-Z@#$][A-Z0-9@#$]{0,7})*"
    r"(?:\([A-Z@#$][A-Z0-9@#$]{0,7}\))?",
    re.IGNORECASE,
)


def is_valid_zos_dataset(name: str) -> bool:
    """Return whether ``name`` follows the supported z/OS dataset naming rules.

    Every qualifier and optional PDS member must be 1-8 characters and begin
    with a letter, ``@``, ``#``, or ``$``. A dataset's qualified base name may
    not exceed 44 characters.
    """
    base_name = name.split("(", 1)[0]
    if not base_name or len(base_name) > 44:
        return False
    return ZOS_DATASET_PATTERN.fullmatch(name) is not None


def resolve_job_target(job_target: str) -> Tuple[TargetType, ResolvedTarget]:
    """Resolve a CLI target to either a local JCL path or dataset name.

    The ``file:`` and ``dsn:`` prefixes explicitly select a target type.
    Without a prefix, an existing local file takes precedence, followed by a
    lookup in ``DEFAULT_LOCAL_JCL_DIRS`` for a bare filename. A missing value
    that looks like a path is reported as a missing file; other values are
    accepted only if they are valid dataset names.

    Raises:
        ValueError: The target is empty, or is neither a file nor valid dataset.
        FileNotFoundError: An explicitly requested or path-like file is absent.
    """
    raw = job_target.strip()
    if not raw:
        raise ValueError("Job target cannot be empty.")

    if raw.startswith("dsn:"):
        dataset = raw[4:].strip()
        if not is_valid_zos_dataset(dataset):
            raise ValueError(f"Invalid z/OS dataset name: '{dataset}'")
        return "dataset", dataset

    if raw.startswith("file:"):
        file_str = raw[5:].strip()
        target_path = Path(file_str).expanduser()
        if not target_path.is_file():
            raise FileNotFoundError(f"Local JCL file not found: {target_path}")
        return "file", target_path

    target_path = Path(raw).expanduser()
    if target_path.is_file():
        return "file", target_path
    if target_path.exists():
        raise FileNotFoundError(f"Local JCL target is not a file: {target_path}")

    if target_path.parent in (Path("."), Path("")):
        for fallback_dir in DEFAULT_LOCAL_JCL_DIRS:
            candidate = fallback_dir / target_path.name
            if candidate.is_file():
                return "file", candidate

    looks_like_local_path = (
        "\\" in raw
        or "/" in raw
        or raw.startswith(".")
        or raw.lower().endswith(".jcl")
    )
    if looks_like_local_path:
        searched_directories = (Path("."), *DEFAULT_LOCAL_JCL_DIRS)
        searched = ", ".join(str(directory) for directory in searched_directories)
        raise FileNotFoundError(
            f"Local JCL file not found: '{raw}' (searched in: {searched}). "
            "Use 'dsn:<DATASET>' if you intended a mainframe dataset."
        )

    if is_valid_zos_dataset(raw):
        return "dataset", raw

    raise ValueError(
        f"Target '{raw}' was not found as a local file and is not a valid "
        "z/OS dataset name."
    )
