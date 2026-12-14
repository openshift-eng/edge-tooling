"""Data models for payload monitoring."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Optional


def _version_sort_key(version: str) -> tuple[int, int]:
    try:
        major, minor = version.split(".", 1)
        return (int(major), int(minor))
    except ValueError as e:
        raise ValueError(f"Invalid version string {version!r}, expected 'X.Y'") from e


def sort_versions(versions: Iterable[str]) -> list[str]:
    """Sort 'X.Y' OCP version strings numerically, e.g. '5.2' before '5.10'.

    Plain string sort would put '5.10' before '5.2'.
    """
    return sorted(versions, key=_version_sort_key)


class PayloadStatus(Enum):
    ACCEPTED = "Accepted"
    REJECTED = "Rejected"
    PENDING = "Pending"


class JobType(Enum):
    BLOCKING = "blocking"
    INFORMING = "informing"


class JobResult(Enum):
    SUCCESS = "S"
    FAILURE = "F"
    PENDING = "P"
    UNKNOWN = "U"


@dataclass
class Topology:
    name: str
    job_patterns: list[str]
    exclude_patterns: list[str] = field(default_factory=list)
    jira_component: str = ""

    def matches(self, job_name: str) -> bool:
        job_lower = job_name.lower()
        if any(p in job_lower for p in self.exclude_patterns):
            return False
        return any(
            re.search(rf'(?:^|[-_]){re.escape(p)}(?:[-_]|$)', job_lower)
            for p in self.job_patterns
        )


@dataclass
class AttemptAnalysis:
    prow_url: str
    root_cause: str = ""
    failure_type: str = ""


@dataclass
class DeepAnalysis:
    root_cause: str = ""
    failure_type: str = ""
    impact: str = ""
    suspect_prs: list[str] = field(default_factory=list)
    recommendation: str = ""
    same_root_cause: bool = True
    attempt_analyses: list[AttemptAnalysis] = field(default_factory=list)


@dataclass
class FailingTest:
    name: str
    error_message: str = ""
    duration_seconds: float = 0.0


@dataclass
class PreviousAttempt:
    prow_url: str
    result: JobResult
    failing_tests: list[FailingTest] = field(default_factory=list)
    error_summary: str = ""


@dataclass
class JobRun:
    name: str
    prow_url: str
    result: JobResult
    job_type: JobType
    topology: Optional[str] = None
    failing_tests: list[FailingTest] = field(default_factory=list)
    error_summary: str = ""
    deep_analysis: Optional[DeepAnalysis] = None
    retries: int = 0
    previous_attempts: list[PreviousAttempt] = field(default_factory=list)


@dataclass
class Payload:
    tag: str
    stream: str
    version: str
    status: PayloadStatus
    url: str = ""
    jobs: list[JobRun] = field(default_factory=list)
    # False when job results could not be collected; an empty ``jobs`` list
    # then means "unknown", not "no matching edge jobs".
    job_data_available: bool = True

    @property
    def failing_edge_jobs(self) -> list[JobRun]:
        return [j for j in self.jobs if j.result == JobResult.FAILURE]

    @property
    def blocking_edge_failures(self) -> list[JobRun]:
        return [j for j in self.jobs if j.result == JobResult.FAILURE and j.job_type == JobType.BLOCKING]

    @property
    def informing_edge_failures(self) -> list[JobRun]:
        return [j for j in self.jobs if j.result == JobResult.FAILURE and j.job_type == JobType.INFORMING]


@dataclass
class Regression:
    test_name: str
    test_id: str
    component: str
    capability: str
    basis_pass_rate: float
    sample_pass_rate: float
    variant: str = ""
    version: str = ""
    topology: str = ""
    triage_url: str = ""
    jira_bug: str = ""
    current_runs: int = 0
    deep_analysis: Optional[DeepAnalysis] = None
    latest_failure_ms: int = 0

    @property
    def analysis_key(self) -> str:
        """Stable identity independent of whether a payload Prow run exists."""
        return f"{self.version}/{self.test_name}"

    @property
    def relative_change(self) -> Optional[float]:
        """Pass-rate change as a percent of the previous rate, if nonzero."""
        if self.basis_pass_rate <= 0:
            return None
        return (self.sample_pass_rate - self.basis_pass_rate) / self.basis_pass_rate * 100

    @property
    def severe_drop(self) -> bool:
        return self.relative_change is not None and self.relative_change < -50

    @property
    def low_pass_rate(self) -> bool:
        return self.sample_pass_rate < 50

    @property
    def needs_attention(self) -> bool:
        return self.current_runs >= 3 and (self.severe_drop or self.low_pass_rate)


@dataclass
class ComponentRegression:
    component: str
    test_name: str
    test_suite: str
    test_id: str
    capability: str
    version: str
    variants: dict = field(default_factory=dict)
    status: int = 0
    comparison: str = ""  # Which topology is compared against HA (e.g., "SNO", "TNF")
    sample_success: int = 0
    sample_failure: int = 0
    sample_pass_rate: float = 0.0
    base_success: int = 0
    base_failure: int = 0
    base_pass_rate: float = 0.0
    fisher_exact: float = 0.0
    last_failure: str = ""
    detail_url: str = ""
    explanation: str = ""


@dataclass
class SuggestedBug:
    title: str
    description: str
    job_name: str
    topology: str
    versions: list[str] = field(default_factory=list)
    failing_tests: list[str] = field(default_factory=list)
    create_url: str = ""
    prow_url: str = ""
    full_description: str = ""
    # Explicit producing targets, including every target of a merged draft.
    analysis_keys: list[str] = field(default_factory=list)


@dataclass
class StreamReport:
    stream: str
    version: str
    payloads: list[Payload] = field(default_factory=list)
    regressions: list[Regression] = field(default_factory=list)

    @property
    def latest_payload(self) -> Optional[Payload]:
        return self.payloads[0] if self.payloads else None

    @property
    def unavailable_payloads(self) -> list[Payload]:
        return [p for p in self.payloads if not p.job_data_available]

    @property
    def total_edge_failures(self) -> int:
        return sum(len(p.failing_edge_jobs) for p in self.payloads)

    @property
    def total_blocking_edge_failures(self) -> int:
        return sum(len(p.blocking_edge_failures) for p in self.payloads)

    @property
    def total_informing_edge_failures(self) -> int:
        return sum(len(p.informing_edge_failures) for p in self.payloads)


@dataclass
class EscalationRisk:
    job_name: str
    topology: str
    version: str
    consecutive_failures: int
    prow_url: str = ""
    triage_url: str = ""
    failing_runs: list[dict] = field(default_factory=list)


@dataclass
class MonitorReport:
    generated_at: str = ""
    streams: list[StreamReport] = field(default_factory=list)
    suggested_bugs: list[SuggestedBug] = field(default_factory=list)
    component_regressions: list[ComponentRegression] = field(default_factory=list)
    skip_prow: bool = False
    skip_sippy: bool = False
    skip_timing: bool = False
    timing_report: Optional[TimingReport] = None
    escalation_risks: list[EscalationRisk] = field(default_factory=list)
    cross_topology: dict[str, list[str]] = field(default_factory=dict)
    data_errors: list[str] = field(default_factory=list)
    failure_counts: dict[str, int] = field(default_factory=dict)
    recurring_threshold: int = 2
    persistent_threshold: int = 3
    payloads_per_stream: int = 5


@dataclass
class TimingRun:
    job_name: str
    topology: str
    release: str
    start_time: str
    duration_seconds: int
    result: str  # "S" or "F"
    run_type: str  # "install" or "upgrade"
    variant: dict = field(default_factory=dict)
    step_durations: dict[str, float] = field(default_factory=dict)

    @property
    def is_success(self) -> bool:
        return self.result == "S"



@dataclass
class TimingReport:
    last_updated: str = ""
    runs: dict[str, TimingRun] = field(default_factory=dict)
    phase_durations: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def successful_runs(self) -> list[TimingRun]:
        return [r for r in self.runs.values() if r.is_success]
