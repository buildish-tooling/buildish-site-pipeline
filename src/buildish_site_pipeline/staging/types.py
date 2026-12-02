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

"""Internal staging runtime types shared with planning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.models import ProviderSnapshotDocumentV1
from buildish_site_pipeline.models.emitted.execution import ContextDisposition
from buildish_site_pipeline.models.enums import PlanningTarget
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    PipelineDiagnosticEntry,
    StageManifestV1,
    StageCommand,
)

from buildish_site_pipeline.planning.types import (
    ResolvedLocalInput,
    ResolvedSiteConfig,
    ResolvedArtifactDesignations,
    SelectedVersionContext,
)
from buildish_site_pipeline.staging.worker_protocol import (
    StagedPageContributionWire,
    UnitContributionManifestWire,
)

if TYPE_CHECKING:
    from buildish_site_pipeline.staging.destination_claims import DestinationClaim
    from buildish_site_pipeline.staging.incremental_metadata import RetainedStageIncrementalState


@dataclass(frozen=True, slots=True)
class EffectiveBuildPlan:
    """Immutable validated plan handed to later staging layers."""

    target: PlanningTarget
    workspace_root: Path
    site: ResolvedSiteConfig
    selected_versions: tuple[SelectedVersionContext, ...]
    planned_inputs: tuple[ResolvedLocalInput, ...]
    watch_roots: tuple[Path, ...]
    desired_versions: tuple[SelectedVersionContext, ...] = ()
    snapshot_paths: tuple[Path, ...] = ()
    release_designations: tuple[ResolvedArtifactDesignations, ...] = ()
    context_dispositions: tuple[ContextDisposition, ...] = ()
    # Plan-time validated release-notes text by source path; workers never re-read the files.
    release_notes_texts: Mapping[Path, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OperatorPolicy:
    """Operator-controlled runtime policy for staging execution."""

    pool_size: int = 1

    def normalized_pool_size(self) -> int:
        """Return a safe worker count for the first-wave serial coordinator."""

        return max(1, self.pool_size)


@dataclass(frozen=True, slots=True)
class StageDestination:
    """Publication target and private assembly options for one stage build."""

    stage_root: Path
    assembly_root: Path | None = None
    allow_replace_existing: bool = False


@dataclass(frozen=True, slots=True)
class NormalizedUnitManifest:
    """A unit's normalized page contributions and the inputs they depend on.

    Normalizing a retained unit again yields the same result while the
    inputs are equal, so a later build can reuse it.
    """

    inputs: tuple[object, ...]
    manifest: UnitContributionManifestWire


@dataclass(slots=True)
class BuildMemo:
    """What a build derived that a later build seeded from its stage can reuse.

    A build fills in its own memo while it runs. A later build reads it only
    when seeded from the stage that build published.
    """

    normalized_units: dict[str, NormalizedUnitManifest] = field(default_factory=dict)
    # Inputs of each finalized page's front matter besides its contribution.
    component_front_matter: Mapping[str, object] = field(default_factory=dict)
    translations: Mapping[tuple[str, str | None, str], object] = field(default_factory=dict)
    # Each unit's serialized content index entries, with the manifest they
    # were serialized from.
    content_index_texts: dict[str, tuple[object, str]] = field(default_factory=dict)
    # The incremental metadata the build wrote to its stage.
    incremental_state: RetainedStageIncrementalState | None = None
    # Where each unit's serialized record is in the stage's unit
    # contributions file, as the build wrote it.
    unit_contributions_text: RememberedUnitContributionsText | None = None
    # How each component unit's pages in the stage were staged, by unit id
    # and stage-relative path.
    staged_pages: dict[str, dict[str, RememberedStagedPage]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StagedPageInputs:
    """What a component unit staged one page from, besides its staging context.

    ``file_status`` is the source file's device, inode, size, and
    modification and change times, read before the page was staged.
    """

    source_path: str
    relative_path: str
    file_status: tuple[int, int, int, int, int]
    # The unit's staging context arguments for the page's source tree.
    context: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class RememberedStagedPage:
    """A page as a build staged it, and its normalized contribution."""

    inputs: StagedPageInputs
    contribution: StagedPageContributionWire


@dataclass(slots=True)
class StagedPageReuse:
    """Pages of one component unit run in this process that may be reused.

    A page staged from a source with the same inputs as ``previous`` holds
    is linked from ``seed_stage_root``, where the build that staged it left
    it finalized, instead of being staged again. ``staged`` receives the
    inputs of every page the run staged or linked whose source status had
    settled, and ``linked`` the pages it linked; both are keyed by
    stage-relative path.
    """

    stage_root: Path
    seed_stage_root: Path | None = None
    previous: Mapping[str, RememberedStagedPage] = field(default_factory=dict)
    staged: dict[str, StagedPageInputs] = field(default_factory=dict)
    linked: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class RememberedUnitContributionsText:
    """The unit contributions file a build wrote, and each unit's text in it.

    ``file_status`` is the file's device, inode, size and modification time
    right after it was written; stage files are replaced, never written in
    place, so a file with that status still holds the same bytes. Each unit's
    range is in bytes, together with the record it serializes.
    """

    stage_relative_path: str
    file_status: tuple[int, int, int, int]
    ranges: Mapping[str, tuple[object, int, int]]


@dataclass(frozen=True, slots=True)
class BuildRequest:
    """All runtime inputs required to materialize one build/watch stage tree."""

    command: StageCommand
    build_plan: EffectiveBuildPlan
    diagnostics: tuple[PipelineDiagnosticEntry, ...]
    provider_snapshot: ProviderSnapshotDocumentV1
    destination: StageDestination
    operator_policy: OperatorPolicy = field(default_factory=OperatorPolicy)
    included_unit_ids: frozenset[str] | None = None
    seed_stage_root: Path | None = None
    seed_stage_removals: tuple[str, ...] = ()
    retained_unit_manifests: tuple[UnitContributionManifestWire, ...] = ()
    build_cache: BuildCache | None = None
    # The memo of the build that published ``seed_stage_root``.
    previous_memo: BuildMemo | None = None
    # Destination claims evaluation collected and validated for this plan;
    # without them, the build collects and validates its own.
    claims: tuple[DestinationClaim, ...] | None = None
    # Whether component units may link unchanged pages from the seed stage
    # instead of staging them; see ``StagedPageReuse``.
    reuse_staged_pages: bool = False


@dataclass(frozen=True, slots=True)
class WorkRootLayout:
    """Directory layout for a single private staging run."""

    work_root: Path
    next_stage_root: Path
    content_root: Path
    static_root: Path
    data_root: Path
    fragments_root: Path
    units_root: Path


@dataclass(frozen=True, slots=True)
class BuildRunOutcome:
    """Coordinator result returned before optional visible-stage publication."""

    command: StageCommand
    layout: WorkRootLayout
    manifest: StageManifestV1
    worker_count: int
    built_unit_ids: tuple[str, ...]
    memo: BuildMemo = field(default_factory=BuildMemo)
