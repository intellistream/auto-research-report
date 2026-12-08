"""Portable checks for the original scheduler job behind an INITIAL recovery."""

import re
from pathlib import Path


def validate_scheduled_analysis_job(
    job,
    *,
    day,
    attempt_dir,
    collection_path,
    selection_path,
    selection_sha256,
):
    """Check job.json or attempt metadata without inventing fields absent in old jobs."""
    error = "Analysis recovery scheduled job binding differs"

    def path(value):
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError(error)
        return Path(value).resolve()

    if not isinstance(job, dict) or not isinstance(job.get("job_id"), str):
        raise ValueError(error)
    if not job["job_id"].strip():
        raise ValueError(error)
    command = job.get("command")
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(arg, str) or not arg.strip() or "\x00" in arg for arg in command)
        or command.count("run") != 1
        or command.index("run") == 0
    ):
        raise ValueError(error)
    attempt = Path(attempt_dir).resolve()
    if ("day" in job and job["day"] != str(day)) or ("phase" in job and job["phase"] != "generate"):
        raise ValueError(error)
    for field, expected in (("attempt_dir", attempt), ("output_root", attempt / "generate")):
        if field in job and path(job[field]) != expected:
            raise ValueError(error)
    if (
        path(job.get("paper_selection_checkpoint")) != Path(selection_path).resolve()
        or not isinstance(job.get("paper_selection_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", job["paper_selection_sha256"])
        or job["paper_selection_sha256"] != selection_sha256
    ):
        raise ValueError(error)
    for flag, expected, is_path in (
        ("--date", str(day), False),
        ("--output", attempt / "generate", True),
        ("--collection", Path(collection_path).resolve(), True),
        ("--paper-selection-checkpoint", job["paper_selection_checkpoint"], False),
        ("--paper-selection-sha256", selection_sha256, False),
    ):
        # Accept only one separate flag/value pair, including no extra --flag=value.
        indices = [i for i, arg in enumerate(command) if arg == flag or arg.startswith(flag + "=")]
        if len(indices) != 1:
            raise ValueError(error)
        index = indices[0]
        if command[index] != flag or index <= command.index("run") or index + 1 >= len(command):
            raise ValueError(error)
        value = command[index + 1]
        if (path(value) if is_path else value) != expected:
            raise ValueError(error)
