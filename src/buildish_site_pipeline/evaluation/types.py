# Copyright 2026 The Buildish Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Internal runtime types for contextual evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Self

from buildish_site_pipeline.models.enums import (
    CheckFailureThreshold,
    DiagnosticSeverity,
    RunStatus,
)
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    CheckSummary,
    PipelineDiagnosticEntry,
)

from buildish_site_pipeline.planning.types import (
    PlanningEvaluation,
    ReleaseNotesTarget,
    SelectedVersionContext,
)
from buildish_site_pipeline.staging.destination_claims import ClaimsMemo, DestinationClaim
from buildish_site_pipeline.staging.types import EffectiveBuildPlan

if TYPE_CHECKING:
    from .page_scan_record import PageScanRecord


class EvaluationMode(StrEnum):
    """Shared evaluation mode for check/build/watch flows."""

    CHECK = "check"
    BUILD = "build"
    WATCH = "watch"


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    """Immutable request for one contextual evaluation run."""

    mode: EvaluationMode
    fail_on_severity: CheckFailureThreshold = CheckFailureThreshold.ERROR


@dataclass(frozen=True, slots=True)
class DiagnosticCounts:
    """Precomputed diagnostic counts for summaries and gates."""

    error_count: int
    warning_count: int
    info_count: int


@dataclass(frozen=True, slots=True)
class BlockingCondition:
    """One operator-readable reason why staging may not proceed."""

    code: str
    message: str
    component_slug: str | None = None
    artifact_key: str | None = None
    target_id: str | None = None


@dataclass(frozen=True, slots=True)
class PublishedTarget:
    """Normalized public route target used for route validation."""

    component_slug: str
    target_id: str
    origin_key: str
    path: str


@dataclass(frozen=True, slots=True)
class PublicationIndex:
    """Derived publication targets for evaluation."""

    targets: tuple[PublishedTarget, ...]


@dataclass(frozen=True, slots=True)
class RouteInventory:
    """Derived route and redirect inventory counts for safety checks."""

    route_count: int
    redirect_count: int


@dataclass(frozen=True, slots=True)
class ExtractedLinkReference:
    """One authored link occurrence extracted from a page body for later checks."""

    href: str
    occurrence_index: int
    source_line: int | None
    source_column: int | None
    approximate_line_column: bool | None


@dataclass(frozen=True, slots=True)
class InventoryPage:
    """One discovered authored page plus the routing facts later checks reuse."""

    input_id: str
    component_slug: str | None
    artifact_key: str | None
    relative_path: str
    routed_relative_path: str
    source_path: Path
    base_public_path: str
    translation_key: str | None
    extracted_links: tuple[ExtractedLinkReference, ...]


@dataclass(frozen=True, slots=True)
class PageInventory:
    """Shared page inventory, marked incomplete when discovery hit its budget."""

    pages: tuple[InventoryPage, ...]
    complete: bool = True


ScannedPage = InventoryPage
PageScanResult = PageInventory


@dataclass(frozen=True, slots=True)
class ValidatedReleaseNotes:
    """One accepted release-notes file read once at plan time."""

    context: SelectedVersionContext
    target: ReleaseNotesTarget
    text: str


@dataclass(frozen=True, slots=True)
class ReleaseNotesInventory:
    """Release-notes files that passed plan-time validation."""

    items: tuple[ValidatedReleaseNotes, ...] = ()


@dataclass(frozen=True, slots=True)
class RememberedPageScan:
    """A page's scan record and the file status it was read with.

    ``page`` is the inventory page built from the record for the page root
    context ``context``.
    """

    file_status: tuple[int, ...]
    cache_key: str | None
    record: PageScanRecord
    context: object = None
    page: InventoryPage | None = None


@dataclass(slots=True)
class EvaluationMemo:
    """What one evaluation derived that a later one in the same process can reuse.

    Every entry stays valid for the inputs it is keyed by, so a memo can be
    shared across evaluations, including failed ones.
    """

    # Scan records by page path.
    page_scans: dict[str, RememberedPageScan] = field(default_factory=dict)
    link_checks: RememberedLinkChecks | None = None
    claims: ClaimsMemo = field(default_factory=ClaimsMemo)


@dataclass(slots=True)
class RememberedLinkChecks:
    """Page routes and missing-link findings from the last link check."""

    known_paths: frozenset[str]
    settings: tuple[object, ...]
    mode: object
    # By page input id and relative path.
    pages: dict[tuple[str, str], RememberedPageLinks] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RememberedPageLinks:
    """One page's route and resolution base, computed from its routed path and
    base in one link check mode, and its links' findings for the known routes
    and settings of that check."""

    routed_relative_path: str
    base_public_path: str
    page_path: str
    base_path: str
    links: tuple[ExtractedLinkReference, ...]
    # Each finding's deduplication key and diagnostic fields.
    findings: tuple[tuple[tuple[str, int, str, str], dict[str, object]], ...]


@dataclass(frozen=True, slots=True)
class EvaluationArtifacts:
    """Derived contextual indexes that later phases may reuse."""

    publication_index: PublicationIndex
    route_inventory: RouteInventory
    page_inventory: PageInventory
    release_notes: ReleaseNotesInventory = ReleaseNotesInventory()
    # Validated destination claims; ``None`` when collecting or validating failed.
    destination_claims: tuple[DestinationClaim, ...] | None = None


@dataclass(frozen=True, slots=True)
class StageGateDecision:
    """Explicit answer to whether staging may proceed."""

    allowed: bool
    blocking_conditions: tuple[BlockingCondition, ...]


@dataclass(frozen=True, slots=True)
class StageReadinessResult:
    """Explicit evaluation-to-staging handoff once diagnostics are finalized."""

    gate: StageGateDecision
    build_plan: EffectiveBuildPlan | None

    def __post_init__(self) -> None:
        """Reject contradictory states where gating and plan availability disagree."""

        if self.gate.allowed != (self.build_plan is not None):
            raise ValueError(
                "Stage-gate allowance must agree with build-plan availability"
            )
        if self.gate.allowed and self.gate.blocking_conditions:
            raise ValueError("Allowed stage gates may not carry blocking conditions")

    @classmethod
    def blocked(cls, *, blocking_conditions: tuple[BlockingCondition, ...]) -> Self:
        """Build a blocked handoff with no staging candidate."""

        return cls(
            gate=StageGateDecision(
                allowed=False,
                blocking_conditions=blocking_conditions,
            ),
            build_plan=None,
        )

    @classmethod
    def available(cls, *, build_plan: EffectiveBuildPlan) -> Self:
        """Build a ready handoff with one staging candidate."""

        return cls(
            gate=StageGateDecision(allowed=True, blocking_conditions=()),
            build_plan=build_plan,
        )

    @classmethod
    def from_diagnostics(
        cls,
        *,
        diagnostics: tuple[PipelineDiagnosticEntry, ...],
        build_plan_candidate: EffectiveBuildPlan | None,
    ) -> Self:
        """Normalize finalized diagnostics into one stage handoff contract."""

        blocking_conditions = tuple(
            BlockingCondition(
                code=diagnostic.code,
                message=diagnostic.message,
                component_slug=diagnostic.component_slug,
                artifact_key=diagnostic.artifact_key,
                target_id=diagnostic.target_id,
            )
            for diagnostic in diagnostics
            if diagnostic.severity is DiagnosticSeverity.ERROR
        )
        if build_plan_candidate is None or blocking_conditions:
            return cls.blocked(blocking_conditions=blocking_conditions)
        return cls.available(build_plan=build_plan_candidate)


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Whole contextual evaluation result."""

    request: EvaluationRequest
    planning: PlanningEvaluation
    diagnostics: tuple[PipelineDiagnosticEntry, ...]
    counts: DiagnosticCounts
    run_status: RunStatus
    stage_gate: StageGateDecision
    build_plan: EffectiveBuildPlan | None
    artifacts: EvaluationArtifacts
    check_summary: CheckSummary
