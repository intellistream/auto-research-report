"""Configurable pilot retention and global capacity; personal limits belong to auth."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ResearchConfig:
    report_retention_seconds: int = 90 * 86400
    study_retention_seconds: int = 180 * 86400
    max_active_jobs: int = 10
    maintenance_interval_seconds: int = 300
    audit_retention_seconds: int = 90 * 86400
    deletion_journal: Path | str | None = None

    def __post_init__(self):
        for value in (
            self.report_retention_seconds,
            self.study_retention_seconds,
            self.max_active_jobs,
            self.maintenance_interval_seconds,
            self.audit_retention_seconds,
        ):
            if type(value) is not int or value < 1:
                raise ValueError("Invalid research policy")
