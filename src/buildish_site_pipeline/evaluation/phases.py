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

"""Ordered evaluation phases that populate reusable validation artifacts."""

from __future__ import annotations

from pathlib import Path

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.planning.types import PlanningEvaluation
from buildish_site_pipeline.cli.errors import StageIntegrityError
from buildish_site_pipeline.models.enums import DiagnosticSeverity
from buildish_site_pipeline.staging.destination_claims import (
    DestinationClaim,
    collect_destination_claims,
    validate_destination_claims,
)

from . import diagnostic_codes
from .collector import DiagnosticCollector
from .inputs import validate_inputs
from .limits import validate_limits
from .localization import validate_localization
from .page_scan import validate_page_scan
from .providers import validate_providers
from .publication import validate_publication
from .reference_index import validate_references
from .release_notes import validate_release_notes
from .routes import validate_routes
from .staged_links import validate_staged_links
from .types import EvaluationArtifacts, EvaluationMemo


def collect_evaluation_artifacts(
    *,
    planning: PlanningEvaluation,
    collector: DiagnosticCollector,
    build_cache: BuildCache | None = None,
    memo: EvaluationMemo | None = None,
) -> EvaluationArtifacts:
    """Run the reusable validation phases and return their derived artifacts.

    The caller remains responsible for build-plan availability checks and final
    result assembly. This helper only runs the ordered read-only validation
    phases that contribute diagnostics and reusable inventories.
    """

    claims: tuple[DestinationClaim, ...] | None
    try:
        claims = collect_destination_claims(
            planning.site, planning.selected_versions.contexts,
            tuple(Path(item.expected_local_path) for item in planning.snapshot_inputs),
            memo=memo.claims if memo is not None else None,
        )
        if memo is not None:
            memo.claims.validate(claims)
        else:
            validate_destination_claims(claims)
    except StageIntegrityError as exc:
        claims = None
        collector.add(severity=DiagnosticSeverity.ERROR, code=diagnostic_codes.PUBLICATION_OUTPUT_COLLISION, message=str(exc))
    publication_index = validate_publication(planning, collector)
    validate_references(
        planning=planning,
        publication_targets=publication_index.targets,
        collector=collector,
    )
    route_inventory = validate_routes(planning, publication_index, collector)
    release_notes = validate_release_notes(planning, collector)
    page_inventory = validate_page_scan(
        planning, collector, release_notes=release_notes, build_cache=build_cache, memo=memo
    )
    if page_inventory.complete:
        validate_localization(
            planning=planning,
            page_scan=page_inventory,
            collector=collector,
        )
        validate_staged_links(
            planning=planning,
            page_inventory=page_inventory,
            collector=collector,
            memo=memo,
        )
    validate_providers(planning, collector)
    validate_inputs(planning, collector)
    validate_limits(
        planning=planning,
        route_inventory=route_inventory,
        page_inventory=page_inventory,
        collector=collector,
    )
    return EvaluationArtifacts(
        publication_index=publication_index,
        route_inventory=route_inventory,
        page_inventory=page_inventory,
        release_notes=release_notes,
        destination_claims=claims,
    )
